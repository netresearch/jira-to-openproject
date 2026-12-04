# Copyright (c) 2024-2026 Netresearch DTT GmbH
# SPDX-License-Identifier: MIT

"""Regression tests for defects found while clearing ty findings in src/.

Each test builds the collaborator with ``create_autospec`` so a call to a method the real
class does not have fails, which plain ``MagicMock`` doubles hid.
"""

from unittest.mock import MagicMock, create_autospec

from src.infrastructure.jira.jira_client import JiraClient
from src.infrastructure.openproject.rails_console_client import RailsConsoleClient
from src.utils.enhanced_user_association_migrator import EnhancedUserAssociationMigrator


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
    rails_client.execute.return_value = "Author preservation completed:"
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
    rails_client.execute.return_value = "Author preservation completed:"
    migrator.op_client = MagicMock(rails_client=rails_client)
    migrator._queue_rails_author_operation("TEST-1", 7, {"username": "j.doe"})
    migrator._queue_rails_author_operation("TEST-2", 8, {"username": "m.roe"})

    result = migrator.execute_rails_author_operations({"wp": {"jira_key": "TEST-1", "openproject_id": 42}})

    assert result["processed"] == 1
    assert [operation["jira_key"] for operation in migrator._rails_operations_cache] == ["TEST-2"]
