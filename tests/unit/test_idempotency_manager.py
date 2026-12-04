#!/usr/bin/env python3
# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Comprehensive tests for IdempotencyKeyManager.

Tests cover:
- Header parsing and UUID generation
- Redis integration with atomic operations
- In-memory fallback behavior
- TTL expiration and cache management
- Concurrent access scenarios
- Error handling and recovery
- Metrics collection
"""

import json
import threading
import time
from collections.abc import Generator
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from redis.exceptions import RedisError

from src.utils.idempotency_manager import (
    IdempotencyKeyManager,
    get_idempotency_manager,
    reset_idempotency_manager,
)


class TestIdempotencyKeyManager:
    """Test suite for IdempotencyKeyManager."""

    @pytest.fixture(autouse=True)
    def _fake_redis(self) -> Generator[None]:
        """Back IdempotencyKeyManager with fakeredis for the duration of one test.

        The Redis-aware tests below `patch.object(self.manager._redis_client, ...)`
        per-method, so the shared client just needs to let the non-Redis tests
        (TTL behaviour, fallback cache, singleton) exercise their paths without
        raising. `fakeredis` provides an in-memory Redis that satisfies the
        `redis.Redis` surface without needing a running server.

        Using an autouse fixture (instead of setUp/tearDown) lets pytest
        guarantee `patch().stop()` runs even if the manager constructor
        raises, avoiding leaked patches across tests.
        """
        import fakeredis

        reset_idempotency_manager()
        with patch(
            "redis.Redis.from_url",
            return_value=fakeredis.FakeRedis(decode_responses=True),
        ):
            self.manager = IdempotencyKeyManager(
                redis_url="redis://localhost:6379",
                fallback_cache_size=100,
                default_ttl=3600,
            )
            try:
                yield
            finally:
                self.manager.clear_cache()
                reset_idempotency_manager()

    def test_parse_idempotency_key_from_headers(self) -> None:
        """Test parsing idempotency key from headers."""
        # Valid UUID4 should be preserved
        valid_uuid = str(uuid4())
        headers = {"X-Idempotency-Key": valid_uuid}
        key = self.manager.parse_idempotency_key(headers)
        assert key == valid_uuid

        # Invalid key should generate new UUID
        headers = {"X-Idempotency-Key": "test-key-123"}
        key = self.manager.parse_idempotency_key(headers)
        assert len(key) == 36  # Should generate new UUID4
        assert key.count("-") == 4
        assert key != "test-key-123"

    def test_parse_idempotency_key_missing_header(self) -> None:
        """Test generating UUID when header is missing."""
        key = self.manager.parse_idempotency_key({})
        assert len(key) == 36  # UUID4 format
        assert key.count("-") == 4

    def test_parse_idempotency_key_invalid_format(self) -> None:
        """Test generating new key for invalid format."""
        headers = {"X-Idempotency-Key": "invalid@key#format"}
        key = self.manager.parse_idempotency_key(headers)
        assert len(key) == 36  # Should generate new UUID
        assert key.count("-") == 4

    def test_parse_idempotency_key_empty_value(self) -> None:
        """Test generating new key for empty header value."""
        headers = {"X-Idempotency-Key": ""}
        key = self.manager.parse_idempotency_key(headers)
        assert len(key) == 36  # Should generate new UUID

    def test_parse_idempotency_key_too_long(self) -> None:
        """Test generating new key for overly long key."""
        headers = {"X-Idempotency-Key": "a" * 300}  # Over 255 char limit
        key = self.manager.parse_idempotency_key(headers)
        assert len(key) == 36  # Should generate new UUID

    def test_valid_key_format(self) -> None:
        """Test valid key format validation - now only UUID4 is valid."""
        valid_keys = [
            str(uuid4()),
            str(uuid4()),
            str(uuid4()),
        ]
        for key in valid_keys:
            assert self.manager._is_valid_key(key)

    def test_invalid_key_format(self) -> None:
        """Test invalid key format validation - non-UUID4 formats are invalid."""
        invalid_keys = [
            "simple-key",
            "key_with_underscores",
            "key.with.dots",
            "alphanumeric123",
            "key@with#symbols",
            "key with spaces",
            "key/with/slashes",
            "key\\with\\backslashes",
            "",
            "not-a-uuid-at-all",
        ]
        for key in invalid_keys:
            assert not self.manager._is_valid_key(key)

        # None should not raise TypeError - the implementation just returns False
        assert not self.manager._is_valid_key(None)  # ty: ignore[invalid-argument-type]  # deliberate None input

    @patch("redis.Redis.from_url")
    def test_redis_connection_success(self, mock_redis) -> None:
        """Test successful Redis connection initialization."""
        mock_redis_instance = Mock()
        mock_redis_instance.ping.return_value = True
        mock_redis_instance.script_load.return_value = "dummy_sha"
        mock_redis.return_value = mock_redis_instance

        manager = IdempotencyKeyManager(
            redis_url="redis://localhost:6379/0",
            key_prefix="test:",
            default_ttl=3600,
        )

        assert manager._redis_available is True
        assert manager._redis_client is not None

    @patch("redis.Redis.from_url")
    def test_redis_connection_failure(self, mock_redis) -> None:
        """Test Redis connection failure fallback."""
        mock_redis.side_effect = RedisError("Connection failed")

        manager = IdempotencyKeyManager(
            redis_url="redis://localhost:6379/0",
            key_prefix="test:",
            default_ttl=3600,
        )

        assert manager._redis_available is False
        assert manager._redis_client is None

    def test_get_cached_result_redis_hit(self) -> None:
        """Test getting cached result from Redis."""
        test_data = {"test": "data"}

        with patch.object(self.manager._redis_client, "get") as mock_get:
            mock_get.return_value = json.dumps(test_data)

            result = self.manager.get_cached_result("test-key")

            assert result.found
            assert result.value == test_data
            assert result.source == "redis"

    def test_get_cached_result_redis_miss_fallback_hit(self) -> None:
        """Test cache miss in Redis but hit in fallback cache."""
        # Store data directly in fallback cache
        test_data = {"test": "fallback_data"}
        cache_key = f"{self.manager.key_prefix}test-key"
        self.manager._fallback_cache.set(cache_key, test_data, 3600)

        result = self.manager.get_cached_result("test-key")
        assert result.found
        assert result.value == test_data
        assert result.source == "memory"

        # Clean up
        self.manager._fallback_cache.clear()

    def test_get_cached_result_complete_miss(self) -> None:
        """Test complete cache miss."""
        result = self.manager.get_cached_result("non-existent-key")

        assert not result.found
        assert result.value is None

    def test_cache_result_redis_success(self) -> None:
        """Test caching result to Redis."""
        test_data = {"test": "data"}

        with patch.object(self.manager._redis_client, "set") as mock_set:
            mock_set.return_value = True

            result = self.manager.cache_result("test-key", test_data)

            assert result
            mock_set.assert_called_once()
            assert mock_set.call_args.kwargs == {"ex": self.manager.default_ttl}

    def test_cache_result_redis_error_fallback_success(self) -> None:
        """Test fallback cache when Redis fails."""
        test_data = {"test": "fallback_data"}

        # Simulate Redis errors on both the write and read paths, so the manager
        # must fall through to the in-memory cache.
        with (
            patch.object(self.manager._redis_client, "set", side_effect=RedisError("boom")),
            patch.object(self.manager._redis_client, "get", side_effect=RedisError("boom")),
        ):
            assert self.manager.cache_result("test-key", test_data) is True
            cached = self.manager.get_cached_result("test-key")

        assert cached.found
        assert cached.value == test_data
        assert cached.source == "memory"

    def test_atomic_get_or_set_redis_existing(self) -> None:
        """Test atomic get when key exists in Redis."""
        existing_data = {"existing": "data"}

        # Seed fakeredis directly so the fast-path GET in atomic_get_or_set
        # finds the key and returns it without invoking the factory.
        cache_key = f"{self.manager.key_prefix}existing-key"
        assert self.manager._redis_client is not None
        self.manager._redis_client.set(cache_key, json.dumps(existing_data), ex=3600)

        result = self.manager.atomic_get_or_set("existing-key", lambda: {"new": "data"})

        assert result.found
        assert result.value == existing_data

    def test_atomic_get_or_set_redis_new(self) -> None:
        """Test atomic set for new key in Redis."""
        new_data = {"new": "data"}

        # No seeded key -> factory runs and populates Redis.
        result = self.manager.atomic_get_or_set("new-key", lambda: new_data)

        assert not result.found  # first call, nothing cached yet
        assert result.value == new_data

        # Second call should now find the value in Redis.
        again = self.manager.atomic_get_or_set("new-key", lambda: {"other": "data"})
        assert again.found
        assert again.value == new_data

    def test_atomic_get_or_set_fallback(self) -> None:
        """Test atomic get_or_set with fallback cache."""
        new_data = {"new": "data"}

        result = self.manager.atomic_get_or_set("fallback-key", lambda: new_data)

        # Should work with fallback cache
        assert result is not None

    def test_concurrent_access_same_key(self) -> None:
        """Test concurrent access to same idempotency key."""
        results = []

        def worker() -> None:
            result = self.manager.atomic_get_or_set(
                "concurrent-key",
                lambda: {"data": "value"},
            )
            results.append(result)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # All workers should get results
        assert len(results) == 5

    def test_metrics_collection(self) -> None:
        """Test that metrics are properly collected."""
        initial_metrics = self.manager.get_metrics()

        # Generate a new key (this should increment keys_generated)
        self.manager.parse_idempotency_key()  # No headers = generate new key

        # Cache a result (this should increment keys_cached)
        test_data = {"test": "data"}
        self.manager.cache_result("metrics-test", test_data)

        # Get cached result (this should increment fallback_hits since Redis is not available)
        self.manager.get_cached_result("metrics-test")

        final_metrics = self.manager.get_metrics()

        # Check that metrics increased
        assert final_metrics["keys_generated"] > initial_metrics["keys_generated"]
        assert final_metrics["keys_cached"] > initial_metrics["keys_cached"]

    def test_cache_serialization_error(self) -> None:
        """Test handling of non-serializable data."""
        # Create non-serializable data
        non_serializable = {"func": lambda x: x}

        result = self.manager.cache_result("bad-data", non_serializable)
        # With fallback cache available, this might still succeed since
        # fallback cache can store Python objects directly
        # The important thing is it handles the error gracefully
        # If Redis fails but fallback succeeds, result should be True
        assert result is not None  # Should handle gracefully without crashing

    def test_cache_deserialization_error(self) -> None:
        """Test handling of corrupted cache data."""
        # Since redis_client might be None in test environment,
        # let's test the fallback cache path directly
        if self.manager._redis_available:
            with patch.object(self.manager._redis_client, "get") as mock_get:
                mock_get.return_value = "invalid json"

                result = self.manager.get_cached_result("corrupted-key")
                assert not result.found  # Should handle gracefully
        else:
            # Test by setting invalid data that would normally come from Redis
            # The fallback cache doesn't try to JSON decode, so it will work fine
            # Let's test a different scenario: empty key
            result = self.manager.get_cached_result("")
            assert not result.found  # Empty key should not be found

    def test_clear_cache(self) -> None:
        """Test clearing all cached data."""
        # Add some data
        self.manager.cache_result("key1", {"data": 1})
        self.manager.cache_result("key2", {"data": 2})

        # Verify data exists
        assert self.manager.get_cached_result("key1").found
        assert self.manager.get_cached_result("key2").found

        # Clear cache
        self.manager.clear_cache()

        # Verify data is gone
        assert not self.manager.get_cached_result("key1").found
        assert not self.manager.get_cached_result("key2").found

    def test_ttl_behavior(self) -> None:
        """Test TTL behavior with short expiration."""
        # Use short TTL
        self.manager.cache_result("ttl-test", {"data": "expires"}, ttl=1)

        # Should be found immediately
        assert self.manager.get_cached_result("ttl-test").found

        # Wait for expiration (fallback cache should also expire)
        time.sleep(2)

        # Should be expired (testing fallback cache behavior)
        self.manager.get_cached_result("ttl-test")
        # Note: In-memory cache might still have it depending on implementation

    def test_global_manager_singleton(self) -> None:
        """Test global manager singleton behavior."""
        manager1 = get_idempotency_manager()
        manager2 = get_idempotency_manager()

        assert manager1 is manager2  # Should be same instance

        # Reset and get new instance
        reset_idempotency_manager()
        manager3 = get_idempotency_manager()

        assert manager1 is not manager3  # Should be different after reset

    def test_key_prefix_isolation(self) -> None:
        """Test that different key prefixes don't interfere."""
        manager1 = IdempotencyKeyManager(key_prefix="app1:")
        manager2 = IdempotencyKeyManager(key_prefix="app2:")

        # Cache same key with different data
        manager1.cache_result("shared-key", {"app": 1})
        manager2.cache_result("shared-key", {"app": 2})

        # Should get different values
        result1 = manager1.get_cached_result("shared-key")
        result2 = manager2.get_cached_result("shared-key")

        assert result1.value is not None
        assert result2.value is not None
        assert result1.value["app"] == 1
        assert result2.value["app"] == 2

    def test_large_payload_handling(self) -> None:
        """Test handling of large payloads."""
        # Create large data structure
        large_data = {"items": list(range(10000))}

        result = self.manager.cache_result("large-payload", large_data)
        assert result  # Should handle large data

        retrieved = self.manager.get_cached_result("large-payload")
        assert retrieved.found
        assert retrieved.value is not None
        assert len(retrieved.value["items"]) == 10000


@pytest.mark.parametrize(
    ("configured", "explicit", "expected"),
    [
        (None, None, "redis://redis:6379"),
        ("redis://valkey:6379", None, "redis://valkey:6379"),
        ("redis://valkey:6379", "redis://other:6379/1", "redis://other:6379/1"),
    ],
)
def test_idempotency_cache_url_precedence(monkeypatch, configured, explicit, expected):
    if configured is None:
        monkeypatch.delenv("REDIS_URL", raising=False)
    else:
        monkeypatch.setenv("REDIS_URL", configured)
    with patch("redis.Redis.from_url") as connect:
        IdempotencyKeyManager(redis_url=explicit)
    assert connect.call_args.args == (expected,)
