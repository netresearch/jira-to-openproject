# Copyright (c) 2024-2026 Netresearch DTT GmbH
# SPDX-License-Identifier: MIT

"""Regression tests for defects found while clearing ty findings in src/.

Each test builds the collaborator with ``create_autospec`` so a call to a method the real
class does not have fails, which plain ``MagicMock`` doubles hid.
"""

from types import MappingProxyType
from unittest.mock import MagicMock, create_autospec

import pytest

from src.application.components.tempo_account_migration import TempoAccountMigration
from src.infrastructure.jira.jira_client import JiraClient
from src.infrastructure.openproject.openproject_client import OpenProjectError
from src.infrastructure.openproject.rails_console_client import RailsConsoleClient
from src.utils.enhanced_user_association_migrator import EnhancedUserAssociationMigrator
from src.utils.markdown_converter import MarkdownConverter


def _bare_migrator() -> EnhancedUserAssociationMigrator:
    migrator = EnhancedUserAssociationMigrator.__new__(EnhancedUserAssociationMigrator)
    migrator.logger = MagicMock()
    migrator._rails_operations_cache = []
    return migrator


def test_get_jira_user_info_uses_the_real_jira_client_request_api() -> None:
    """JiraClient has no ``get``; the lookup goes through ``_make_request`` under /rest/api/2."""
    migrator = _bare_migrator()
    jira_client = create_autospec(JiraClient, instance=True)
    jira_client._make_request.return_value = MagicMock(status_code=200, json=lambda: [{"name": "j.doe"}])
    migrator.jira_client = jira_client
    migrator.is_mapping_stale = MagicMock(return_value=False)

    assert migrator._get_jira_user_info("j.doe") == {"name": "j.doe"}
    jira_client._make_request.assert_called_once_with("/rest/api/2/user/search?username=j.doe")


def test_execute_rails_author_operations_uses_rails_console_execute() -> None:
    """RailsConsoleClient has no ``execute_script``; the author script runs through ``execute``."""
    migrator = _bare_migrator()
    rails_client = create_autospec(RailsConsoleClient, instance=True)
    rails_client.execute.return_value = "Author preservation completed:\nJ2O_AUTHOR_FAILED_COUNT=0"
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})

    result = migrator.execute_rails_author_operations({"wp": {"jira_key": "TEST-1", "openproject_id": 42}})

    assert result["processed"] == 1
    assert result["errors"] == []
    script = rails_client.execute.call_args.args[0]
    assert "WorkPackage.find(42)" in script
    assert "wp.author_id = 7" in script


def test_execute_rails_author_operations_keeps_unmapped_operations_queued() -> None:
    """An operation without a mapped work package gets no update, so it is neither counted nor dropped."""
    migrator = _bare_migrator()
    rails_client = create_autospec(RailsConsoleClient, instance=True)
    rails_client.execute.return_value = "Author preservation completed:\nJ2O_AUTHOR_FAILED_COUNT=0"
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})
    migrator._queue_rails_author_operation("TEST-2", 8, {"username": "m.roe"})

    result = migrator.execute_rails_author_operations({"wp": {"jira_key": "TEST-1", "openproject_id": 42}})

    assert result["processed"] == 1
    assert [operation["jira_key"] for operation in migrator._rails_operations_cache] == ["TEST-2"]


def test_execute_rails_author_operations_keeps_failed_updates_queued() -> None:
    """A Ruby update the script rescued is reported and stays queued; the successful one leaves."""
    migrator = _bare_migrator()
    rails_client = create_autospec(RailsConsoleClient, instance=True)
    rails_client.execute.return_value = 'Errors: 1\nJ2O_AUTHOR_FAILED_KEY="TEST-2"\nJ2O_AUTHOR_FAILED_COUNT=1'
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})
    migrator._queue_rails_author_operation("TEST-2", 8, {"username": "m.roe"})
    mapping = {
        "wp1": {"jira_key": "TEST-1", "openproject_id": 42},
        "wp2": {"jira_key": "TEST-2", "openproject_id": 43},
    }

    result = migrator.execute_rails_author_operations(mapping)

    assert result["processed"] == 1
    assert result["errors"] == ["author update failed for TEST-2"]
    assert [operation["jira_key"] for operation in migrator._rails_operations_cache] == ["TEST-2"]


def test_execute_rails_author_operations_without_result_line_keeps_everything_queued() -> None:
    """Output without the result line confirms nothing, so no operation leaves the queue."""
    migrator = _bare_migrator()
    rails_client = create_autospec(RailsConsoleClient, instance=True)
    rails_client.execute.return_value = "Author preservation completed:"
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})

    result = migrator.execute_rails_author_operations({"wp": {"jira_key": "TEST-1", "openproject_id": 42}})

    assert result["processed"] == 0
    assert result["errors"] == ["author script printed no result line"]
    assert [operation["jira_key"] for operation in migrator._rails_operations_cache] == ["TEST-1"]


def test_author_preservation_script_prints_failed_keys() -> None:
    """The generated script prints each failed Jira key, then their count, under the parsed prefixes."""
    migrator = _bare_migrator()
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})

    script = migrator._generate_author_preservation_script({"wp": {"jira_key": "TEST-1", "openproject_id": 42}})

    assert 'errors.each { |error| puts "J2O_AUTHOR_FAILED_KEY=#{error[:jira_key].to_json}" }' in script
    assert 'puts "J2O_AUTHOR_FAILED_COUNT=#{errors.length}"' in script


def test_execute_rails_author_operations_with_a_truncated_report_keeps_everything_queued() -> None:
    """Fewer key lines than the count line states confirm nothing, so no operation leaves the queue."""
    migrator = _bare_migrator()
    rails_client = create_autospec(RailsConsoleClient, instance=True)
    rails_client.execute.return_value = 'J2O_AUTHOR_FAILED_KEY="TEST-2"\nJ2O_AUTHOR_FAILED_COUNT=2'
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})
    migrator._queue_rails_author_operation("TEST-2", 8, {"username": "m.roe"})
    mapping = {
        "wp1": {"jira_key": "TEST-1", "openproject_id": 42},
        "wp2": {"jira_key": "TEST-2", "openproject_id": 43},
    }

    result = migrator.execute_rails_author_operations(mapping)

    assert result["processed"] == 0
    assert [operation["jira_key"] for operation in migrator._rails_operations_cache] == ["TEST-1", "TEST-2"]


def test_markdown_converter_copies_a_read_only_user_mapping() -> None:
    """convert_with_context() updates user_mapping in place, so a read-only mapping must be copied."""
    converter = MarkdownConverter(user_mapping=MappingProxyType({"alice": "alice"}))

    converter.convert_with_context("text", {"user_mapping": {"bob": "bob"}})

    assert converter.user_mapping == {"alice": "alice", "bob": "bob"}


def test_markdown_converter_keeps_the_callers_dict() -> None:
    """A caller's dict stays the same object, so the caller sees context updates."""
    user_mapping = {"alice": "alice"}

    assert MarkdownConverter(user_mapping=user_mapping).user_mapping is user_mapping


def test_create_company_without_key_and_name_raises_openproject_error() -> None:
    """An account with neither key nor name used to crash with AttributeError on None.lower()."""
    migration = TempoAccountMigration(jira_client=MagicMock(), op_client=MagicMock())

    with pytest.raises(OpenProjectError, match="neither a key nor a name"):
        migration.create_company_in_openproject({"id": 5, "key": "", "name": None})
