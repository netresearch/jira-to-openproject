# Copyright (c) 2024-2026 Netresearch DTT GmbH
# SPDX-License-Identifier: MIT

"""Regression tests for defects found while fixing ty type-checker findings in src/utils."""

import subprocess
import sys
from pathlib import Path

import pytest

from src.utils.batch_processor import ThreadSafeBatchProcessor, create_default_batch_processor
from src.utils.error_recovery import retry_on_failure
from src.utils.rate_limiter import RateLimiter
from src.utils.retry_manager import retry

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_batch_processor_with_rate_limiter_processes_items() -> None:
    """A rate limiter must throttle batches, not make every attempt fail."""
    limiter = RateLimiter()
    processor = ThreadSafeBatchProcessor(batch_size=2, rate_limiter=limiter, retry_attempts=0)

    result = processor.process_sequential([1, 2, 3], lambda batch: [item * 10 for item in batch])

    assert result["errors"] == []
    assert sorted(result["data"]) == [10, 20, 30]


def test_create_default_batch_processor_builds_rate_limiter() -> None:
    """The default factory must construct its RateLimiter with the real constructor."""
    processor = create_default_batch_processor(batch_size=10, max_workers=2, enable_rate_limiting=True)

    assert isinstance(processor.rate_limiter, RateLimiter)


def test_utils_package_exposes_error_recovery_lazily() -> None:
    """``from src.utils import error_recovery`` must work in a fresh interpreter."""
    completed = subprocess.run(
        [sys.executable, "-c", "from src.utils import error_recovery; print(error_recovery.__name__)"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "src.utils.error_recovery"


def test_retry_without_attempts_raises_runtime_error() -> None:
    """With max_attempts=0 nothing runs; the wrapper must not ``raise None``."""

    @retry(max_attempts=0)
    def operation() -> int:
        return 1

    with pytest.raises(RuntimeError, match="made no attempt"):
        operation()


def test_retry_on_failure_without_attempts_raises_runtime_error() -> None:
    """max_attempts=0 used to end in a bare raise of None, which is a TypeError."""

    @retry_on_failure(max_attempts=0)
    def never_called() -> int:
        return 1

    with pytest.raises(RuntimeError, match="max_attempts >= 1"):
        never_called()


def test_retry_on_failure_reraises_the_last_exception() -> None:
    calls: list[int] = []

    @retry_on_failure(max_attempts=2, base_delay=0, exceptions=(ValueError,))
    def always_fails() -> int:
        calls.append(1)
        raise ValueError(str(len(calls)))

    with pytest.raises(ValueError, match="2"):
        always_fails()
    assert len(calls) == 2
