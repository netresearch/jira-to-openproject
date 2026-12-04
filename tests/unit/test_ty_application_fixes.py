# Copyright (c) 2024-2026 Netresearch DTT GmbH
# SPDX-License-Identifier: MIT

"""Behaviour pinned by the ty fixes in src/application/components."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src import config
from src.application.components.account_migration import AccountMigration
from src.application.components.base_migration import BaseMigration
from src.application.components.company_migration import CompanyMigration
from src.application.components.issue_type_migration import IssueTypeMigration
from src.application.components.time_entry_migration import TimeEntryMigration
from src.application.components.user_migration import UserMigration
from src.models import ComponentResult, MigrationError

_BASE = "src.application.components.base_migration"


def _unavailable_op_client(*_args: Any, **_kwargs: Any) -> Any:
    msg = "no OpenProject configuration"
    raise RuntimeError(msg)


@pytest.fixture
def no_op_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """BaseMigration() with a Jira client but an OpenProjectClient that cannot be built."""
    monkeypatch.setattr(f"{_BASE}.JiraClient", lambda *a, **k: MagicMock())
    monkeypatch.setattr(f"{_BASE}.ChangeDetector", lambda *a, **k: MagicMock())
    monkeypatch.setattr(f"{_BASE}.OpenProjectClient", _unavailable_op_client)


@pytest.mark.usefixtures("no_op_client")
def test_missing_op_client_raises_a_named_error_on_use() -> None:
    migration = BaseMigration()

    with pytest.raises(RuntimeError, match="BaseMigration has no OpenProject client"):
        _ = migration.op_client


@pytest.mark.usefixtures("no_op_client")
def test_assigned_op_client_is_returned() -> None:
    migration = BaseMigration()
    client = MagicMock()

    migration.op_client = client

    assert migration.op_client is client


def test_op_client_of_an_uninitialised_instance_raises() -> None:
    migration = BaseMigration.__new__(BaseMigration)

    with pytest.raises(RuntimeError, match="no OpenProject client"):
        _ = migration.op_client


@pytest.mark.parametrize("data", [None, {}, []])
def test_data_dict_of_an_empty_payload_is_empty(data: Any) -> None:
    assert BaseMigration._data_dict(ComponentResult(data=data)) == {}


def test_data_dict_returns_the_dict_payload() -> None:
    assert BaseMigration._data_dict(ComponentResult(data={"a": 1})) == {"a": 1}


def test_data_dict_refuses_a_list_payload() -> None:
    with pytest.raises(TypeError, match="Expected a dict payload"):
        BaseMigration._data_dict(ComponentResult(data=[{"a": 1}]))


@pytest.mark.parametrize("data", [None, {}, []])
def test_data_rows_of_an_empty_payload_is_empty(data: Any) -> None:
    assert BaseMigration._data_rows(ComponentResult(data=data)) == []


def test_data_rows_returns_the_list_payload() -> None:
    assert BaseMigration._data_rows(ComponentResult(data=[{"a": 1}])) == [{"a": 1}]


def test_data_rows_refuses_a_dict_payload() -> None:
    with pytest.raises(TypeError, match="Expected a list payload"):
        BaseMigration._data_rows(ComponentResult(data={"a": 1}))


def test_restored_issue_type_ids_are_keyed_by_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """Consumers look up str(type.id); integer keys missed until the next reload from JSON."""
    saved: dict[str, Any] = {}
    mappings = MagicMock()
    mappings.set_mapping.side_effect = lambda name, data: saved.__setitem__(name, dict(data))
    monkeypatch.setattr(config, "mappings", mappings, raising=False)
    migration = IssueTypeMigration.__new__(IssueTypeMigration)
    migration.logger = MagicMock()
    op_client = MagicMock()
    op_client.restore_entity_mappings_from_provenance.return_value = {
        "10001": {"jira_name": "Bug", "openproject_id": 7},
    }
    migration.op_client = op_client

    migration.restore_mapping_from_openproject()

    assert saved["issue_type_id"] == {"10001": 7}


def _account_migration(query_result: object) -> AccountMigration:
    op_client = MagicMock()
    op_client.execute_json_query.return_value = query_result
    migration = AccountMigration(MagicMock(), op_client)
    migration.tempo_accounts = [{"id": "1", "name": "Account"}]
    return migration


def test_custom_field_id_is_read_from_the_json_query_result() -> None:
    migration = _account_migration(17)

    with patch.object(migration, "associate_field_with_work_package_types") as associate:
        assert migration.create_custom_field_via_rails() == 17

    associate.assert_called_once_with(17)


def test_query_result_without_an_id_is_a_migration_error() -> None:
    migration = _account_migration({"error": "Name has already been taken"})

    with pytest.raises(MigrationError, match="Failed to create custom field"):
        migration.create_custom_field_via_rails()


def test_malformed_existing_project_check_stops_the_company_bulk_migration() -> None:
    migration = CompanyMigration.__new__(CompanyMigration)
    migration.logger = MagicMock()
    migration.tempo_companies = {"1": {"id": "1"}}
    migration.op_projects = [{"id": 1}]
    migration.company_mapping = {"1": {"matched_by": "none"}}
    op_client = MagicMock()
    op_client.execute_json_query.return_value = ["acme"]
    migration.op_client = op_client

    with (
        patch.object(migration, "_cached_companies", return_value={"1": {"id": "1"}}),
        patch.object(migration, "_company_project_data", return_value={"identifier": "acme"}),
        pytest.raises(MigrationError, match="Unexpected response when checking existing company projects: list"),
    ):
        migration.migrate_companies_bulk()


def test_a_non_dict_rails_user_lookup_is_no_existing_user() -> None:
    migration = UserMigration.__new__(UserMigration)
    op_client = MagicMock()
    op_client.get_user.return_value = None
    op_client.execute_json_query.return_value = "nil"
    migration.op_client = op_client

    assert migration._existing_user_for_mapping({"jira_name": "jdoe"}) is None


def test_time_entry_preflight_without_openproject_client_reports_failure() -> None:
    """The preflight reads the stored client, so a missing one is a failed result, not a RuntimeError."""
    migration = TimeEntryMigration.__new__(TimeEntryMigration)
    migration.op_client = None

    result = migration._run_time_entries()

    assert result.success is False
    assert result.details == {"status": "failed", "reason": "rails_client_missing"}
