# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Enhanced unit tests for OpenProjectClient based on Zen TestGen expert analysis.
These tests focus on the most critical and fragile areas of the class:
- Complex logic for parsing unstructured console output
- Brittle heuristics for modifying queries
- Multi-layered client interaction for data retrieval
- Correctness of error propagation.

Based on Zen's identification of high-risk components in the OpenProject client architecture.
"""

import json
import sys
import types
from pathlib import Path
from typing import Never
from unittest.mock import MagicMock, patch

import pytest

if "jira" not in sys.modules:
    jira_module = types.ModuleType("jira")

    class _DummyJIRA:  # pragma: no cover - simple stand-in
        def __init__(self, *args, **kwargs):
            pass

    class _DummyIssue:  # pragma: no cover - simple stand-in
        pass

    jira_module.JIRA = _DummyJIRA  # ty: ignore[missing-attribute]  # fake module injected into sys.modules
    jira_module.Issue = _DummyIssue  # ty: ignore[missing-attribute]  # fake module injected into sys.modules
    exceptions_module = types.ModuleType("jira.exceptions")

    class _DummyJIRAError(Exception):
        pass

    exceptions_module.JIRAError = _DummyJIRAError  # ty: ignore[missing-attribute]  # fake module injected into sys.modules
    jira_module.exceptions = exceptions_module  # ty: ignore[missing-attribute]  # fake module injected into sys.modules
    sys.modules["jira"] = jira_module
    sys.modules["jira.exceptions"] = exceptions_module

from src.infrastructure.openproject.openproject_client import (
    FileTransferError,
    JsonParseError,
    OpenProjectClient,
    QueryExecutionError,
)
from src.infrastructure.openproject.rails_console_client import RubyError


@pytest.fixture
def mock_config():
    """Fixture to mock the config module for OpenProjectClient."""
    with patch("src.infrastructure.openproject.openproject_client.config") as mock_conf:
        mock_conf.openproject_config = {
            "container": "test_container",
            "server": "test_host",
            "user": "test_user",
            "tmux_session_name": "test_session",
        }
        # Mock the logger to prevent console output during tests
        mock_conf.logger = MagicMock()
        yield mock_conf


@pytest.fixture
def mock_clients(tmp_path):
    """Fixture to create mock clients for dependency injection."""
    ssh_client = MagicMock()
    # Configure ssh_client.execute_command to return a valid (stdout, stderr, returncode) tuple by default
    # Return valid JSON to prevent retry loops (code checks: if returncode == 0 and stdout)
    ssh_client.execute_command.return_value = ("[]", "", 0)

    docker = MagicMock()
    stages = iter(f"j2o-stage.{n:010d}" for n in range(100))

    def execute(command, **kwargs):
        if "mktemp -d" in command:
            return str(tmp_path / next(stages)), "", 0
        return "", "", 0

    docker.execute_command.side_effect = execute
    return {
        "ssh_client": ssh_client,
        "docker_client": docker,
        "rails_client": MagicMock(),
    }


@pytest.fixture
def op_client(mock_config, mock_clients):
    """Fixture to create an OpenProjectClient instance with mocked dependencies."""
    client = OpenProjectClient(
        ssh_client=mock_clients["ssh_client"],
        docker_client=mock_clients["docker_client"],
        rails_client=mock_clients["rails_client"],
    )
    # Reset mocks for each test to ensure isolation
    for c in mock_clients.values():
        c.reset_mock()
    return client


class TestOpenProjectClientInitialization:
    """Tests for the initialization of OpenProjectClient."""

    def test_init_with_dependency_injection(self, op_client, mock_clients) -> None:
        """Verify client uses injected dependencies.
        This is critical for ensuring testability and flexible architecture.
        """
        # Assert
        assert op_client.ssh_client is mock_clients["ssh_client"]
        assert op_client.docker_client is mock_clients["docker_client"]
        assert op_client.rails_client is mock_clients["rails_client"]

    @patch("src.infrastructure.openproject.openproject_client.SSHClient")
    @patch("src.infrastructure.openproject.openproject_client.DockerClient")
    @patch("src.infrastructure.openproject.openproject_client.RailsConsoleClient")
    def test_init_creates_clients_if_not_provided(
        self,
        MockRailsClient,
        MockDockerClient,
        MockSSHClient,
        mock_config,
    ) -> None:
        """Verify client creates its own dependencies if they are not injected.
        This tests the default production path.
        """
        # Act
        client = OpenProjectClient()

        # Assert
        MockSSHClient.assert_called_once()
        MockDockerClient.assert_called_once()
        MockRailsClient.assert_called_once()
        # With patched constructors, identity with their return values is the robust assertion
        assert client.ssh_client is MockSSHClient.return_value
        assert client.docker_client is MockDockerClient.return_value
        assert client.rails_client is MockRailsClient.return_value

    def test_init_raises_value_error_if_config_missing(self, mock_config) -> None:
        """Verify that initialization fails if critical configuration is missing.
        This prevents runtime errors deep within the application.
        """
        # Arrange
        mock_config.openproject_config = {"server": "test_host"}  # Missing container

        # Act & Assert
        with pytest.raises(ValueError, match="Container name is required"):
            OpenProjectClient()

        # Arrange
        mock_config.openproject_config = {
            "container": "test_container",
        }  # Missing server

        # Act & Assert
        with pytest.raises(ValueError, match="SSH host is required"):
            OpenProjectClient()


class TestParseRailsOutput:
    """Tests for the _parse_rails_output method.
    This is the most critical and fragile part of the client, responsible for
    interpreting raw console output. Failures here are catastrophic.
    """

    @pytest.mark.parametrize(
        ("raw_output", "expected_result"),
        [
            # Happy paths for various data types
            ('=> [{"id": 1, "name": "Test"}]', [{"id": 1, "name": "Test"}]),
            ('[{"id": 1}]', [{"id": 1}]),
            ('{"id": 1, "name": "Test"}', {"id": 1, "name": "Test"}),
            ("=> 123", 123),
            ("123", 123),
            ("=> true", True),
            ("true", True),
            ("=> false", False),
            ("false", False),
            ('=> "hello world"', "hello world"),
            ('"hello world"', "hello world"),
            ("=> nil", None),
            ("nil", None),
            ("", None),
            ("   ", None),
            # Noisy output with tmux markers
            (
                'TMUX_CMD_START\n[{"id": 1, "name": "Test"}]\nTMUX_CMD_END',
                [{"id": 1, "name": "Test"}],
            ),
            # Noisy output with Rails prompt
            (
                'open-project(main):001> puts User.all.to_json\n[{"id": 1, "login": "admin"}]\n=> nil',
                [{"id": 1, "login": "admin"}],
            ),
            # Unicode and special characters
            (
                '[{"name": "你好世界"}, {"emoji": "😊"}]',
                [{"name": "你好世界"}, {"emoji": "😊"}],
            ),
        ],
    )
    def test_parse_rails_output_success_cases(
        self,
        op_client,
        raw_output,
        expected_result,
    ) -> None:
        # Act
        result = op_client._parse_rails_output(raw_output)

        # Assert
        assert result == expected_result

    @pytest.mark.parametrize(
        "malformed_output",
        [
            # Malformed JSON
            '[{"id": 1, "name": "Test"},]',  # Trailing comma
            '{"id": 1, "name": "Test"',  # Missing closing brace
            # Ambiguous or unparsable text
            "Some random error message from Rails",
            "Error: undefined method `foo` for nil:NilClass",
        ],
    )
    def test_parse_rails_output_raises_json_parse_error(
        self,
        op_client,
        malformed_output,
    ) -> None:
        """Verify that unparsable or malformed output raises a specific error.
        This ensures that the system doesn't silently fail or return garbage data.
        """
        # Act & Assert
        with pytest.raises(JsonParseError):
            op_client._parse_rails_output(malformed_output)


class TestQueryExecution:
    """Tests for query execution and modification logic."""

    def test_console_error_detection_strict_patterns(self, op_client) -> None:
        """Ensure only EXEC_ERROR lines or severe patterns trigger QueryExecutionError."""
        # Arrange: benign output with TMUX_CMD_END echo
        benign_output = """
open-project(prod)>         # Execute the actual command
--EXEC_START--xyz
open-project(prod)*         begin
open-project(prod)*           result = 1
open-project(prod)*           puts "--EXEC_END--xyz"
open-project(prod)*         rescue => e
open-project(prod)*           puts "--EXEC_ERROR--xyz"
open-project(prod)>         end # --SCRIPT_END--xyz
=> nil
open-project(prod)> puts 'TMUX_CMD_END_123'
TMUX_CMD_END_123
=> nil
"""
        op_client._check_console_output_for_errors(benign_output, context="execute_large_query_to_json_file")

        # Arrange: severe output with SystemStackError and missing end marker
        severe_output = """
open-project(prod)>         # Execute the actual command
open-project(prod)*         begin
/tmp/openproject_script.rb:6:in '<top (required)>': stack level too deep (SystemStackError)
open-project(prod)>
"""
        import pytest as _pytest

        from src.infrastructure.openproject.openproject_client import QueryExecutionError

        with _pytest.raises(QueryExecutionError):
            op_client._check_console_output_for_errors(severe_output, context="execute_large_query_to_json_file")

    def test_get_users_file_based_retrieval_success(
        self,
        op_client,
        mock_clients,
    ) -> None:
        """Test the complex file-based retrieval mechanism for `get_users`.
        This validates the entire chain: Rails command -> SSH command -> JSON parsing.
        """
        # Arrange
        mock_rails_client = mock_clients["rails_client"]
        mock_ssh_client = mock_clients["ssh_client"]

        # Mock the Rails command that writes the file
        mock_rails_client.execute.return_value = "Users data written..."

        # Mock the SSH command that reads the file
        users_json = json.dumps([{"id": 1, "login": "test.user"}])
        mock_ssh_client.execute_command.return_value = (
            users_json,
            "",
            0,
        )  # stdout, stderr, returncode

        # Act
        users = op_client.get_users()

        # Assert
        assert users == [{"id": 1, "login": "test.user"}]
        mock_rails_client.execute.assert_called_once()
        command = mock_ssh_client.execute_command.call_args.args[0]
        assert "j2o-stage." in command
        assert Path(command.split()[-1]).name.startswith("users_")
        mock_ssh_client.execute_command.assert_called_once_with(command, check=False)

        # Verify caching
        mock_rails_client.reset_mock()
        mock_ssh_client.reset_mock()

        cached_users = op_client.get_users()
        assert cached_users == users
        mock_rails_client.execute.assert_not_called()
        mock_ssh_client.execute_command.assert_not_called()

    def test_get_users_file_based_retrieval_ssh_failure(
        self,
        op_client,
        mock_clients,
    ) -> None:
        """Test failure case where reading the file from the container via SSH fails."""
        # Arrange
        mock_clients["rails_client"].execute.return_value = "Users data written..."
        mock_clients["ssh_client"].execute_command.return_value = (
            "",
            "Permission denied",
            1,
        )

        # Act & Assert
        with pytest.raises(
            QueryExecutionError,
            match="SSH command failed with code 1: Permission denied",
        ):
            op_client.get_users()


class TestErrorPropagation:
    """Tests to ensure that errors from underlying clients are correctly
    wrapped and propagated as specific, high-signal exceptions.
    """

    def test_update_record_generic_ruby_error(self, op_client, mock_clients) -> None:
        """Verify a generic RubyError is wrapped in QueryExecutionError."""
        # Arrange
        mock_clients["rails_client"]._send_command_to_tmux.side_effect = RubyError(
            "Some other validation failed",
        )

        # Act & Assert
        with pytest.raises(QueryExecutionError, match="Failed to update User."):
            op_client.update_record("User", 999, {"name": "new name"})

    def test_transfer_file_to_container_failure(self, op_client, mock_clients) -> None:
        """Verify that a generic exception from the Docker client during file transfer
        is wrapped in a FileTransferError.
        """
        # Arrange
        mock_clients["docker_client"].transfer_file_to_container.side_effect = Exception("Docker daemon not running")

        # Act & Assert
        with pytest.raises(
            FileTransferError,
            match="Failed to transfer file to container.",
        ):
            op_client.transfer_file_to_container(
                Path("/tmp/local"),
                Path("/tmp/remote"),
            )


class TestQueryModificationEdgeCases:
    """Additional tests for the brittle query modification logic that can cause data loss.
    These tests expose the dangerous hardcoded .limit(5) behavior.
    """

    def test_static_filename_race_condition(self, op_client, mock_clients) -> None:
        """Test the race condition caused by static temp filenames.
        Multiple concurrent operations could overwrite each other's files.
        """
        # Arrange: Mock concurrent file operations
        mock_clients["rails_client"].execute.return_value = "Data written..."

        # First call writes to /tmp/users.json
        users_json_1 = json.dumps([{"id": 1, "login": "user1"}])
        # Second call (different migration) overwrites /tmp/users.json
        users_json_2 = json.dumps([{"id": 2, "login": "user2"}])

        mock_clients["ssh_client"].execute_command.side_effect = [
            (users_json_1, "", 0),  # First read
            (users_json_2, "", 0),  # Second read (different data!)
        ]

        # Act: Two supposedly independent calls
        users_1 = op_client.get_users()
        # Simulate another migration instance
        op_client._users_cache = None  # Clear cache to force re-read
        users_2 = op_client.get_users()

        first, second = mock_clients["ssh_client"].execute_command.call_args_list
        assert first.args[0] != second.args[0]
        assert users_1 != users_2
        assert users_1 == [{"id": 1, "login": "user1"}]
        assert users_2 == [{"id": 2, "login": "user2"}]


class TestResourceLeakPrevention:
    """Tests for preventing resource leaks during cleanup failures."""

    def test_cleanup_script_files_suppresses_exceptions(
        self,
        op_client,
        mock_clients,
    ) -> None:
        """Test that cleanup failures are properly handled without breaking migration.
        However, verify that failures are logged for monitoring.
        """
        # Arrange: Mock cleanup operations that fail
        mock_clients["ssh_client"].execute_command.side_effect = Exception(
            "Permission denied during cleanup",
        )

        # Act: Cleanup should not raise exception
        op_client._cleanup_script_files(None, Path("/private/test_script.rb"))

        # Assert: Should attempt cleanup despite failures
        mock_clients["ssh_client"].execute_command.assert_called()

    def test_temp_file_accumulation_monitoring(self, op_client, mock_clients) -> None:
        """Test that repeated cleanup failures could lead to temp file accumulation.
        This is a monitoring test to detect potential disk space issues.
        """
        # Arrange: Simulate multiple failed cleanups
        cleanup_attempts = []

        def track_cleanup(*args, **kwargs) -> Never:
            cleanup_attempts.append(args)
            msg = "Cleanup failed"
            raise Exception(msg)

        mock_clients["ssh_client"].execute_command.side_effect = track_cleanup

        # Act: Multiple operations with failed cleanup
        for i in range(10):
            try:
                op_client._cleanup_script_files(None, Path("/private") / f"script_{i}.rb")
            except Exception:
                pass  # Cleanup failures are suppressed

        # Assert: Verify that cleanup was attempted for each file
        assert len(cleanup_attempts) == 10

        # This test documents the potential for temp file accumulation
        # In production, monitoring should alert on repeated cleanup failures


class TestEnsureReportingProject:
    """Smoke tests for ensure_reporting_project to guard against schema regressions."""

    def test_ensure_reporting_project_success_sanitises_identifier(self, op_client):
        captured_script: dict[str, str] = {}

        def fake_execute(script: str, timeout: int | None = None):
            captured_script["script"] = script
            return {
                "success": True,
                "id": 123,
                "created": True,
                "identifier": "j2o-reporting",
            }

        op_client.execute_query_to_json_file = MagicMock(side_effect=fake_execute)

        result = op_client.ensure_reporting_project("J2O Reporting!", "Jira Dashboards")

        assert result == 123
        script = captured_script["script"]
        assert "identifier = 'j2o-reporting'" in script
        assert "workspace_type: 'project'" in script
        assert "enabled_module_names: ['wiki']" in script

    def test_ensure_reporting_project_raises_on_failure(self, op_client):
        op_client.execute_query_to_json_file = MagicMock(
            return_value={"success": False, "error": "workspace type invalid"},
        )
        with pytest.raises(QueryExecutionError, match="workspace type invalid"):
            op_client.ensure_reporting_project("reporting", "Dashboards")

    def test_ensure_reporting_project_unexpected_payload(self, op_client):
        op_client.execute_query_to_json_file = MagicMock(return_value="not-a-dict")
        with pytest.raises(QueryExecutionError, match="Unexpected response"):
            op_client.ensure_reporting_project("reporting", "Dashboards")
