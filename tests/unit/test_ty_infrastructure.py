# Copyright (c) 2024-2026 Netresearch DTT GmbH
# SPDX-License-Identifier: MIT

"""Runtime fixes made while clearing ty findings in ``src/infrastructure``."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.infrastructure.jira.enhanced_jira_client import EnhancedJiraClient
from src.infrastructure.jira.jira_client import JiraConnectionError, jira_session, require_jira
from src.infrastructure.jira.jira_project_service import JiraProjectService
from src.infrastructure.jira.jira_reporting_service import JiraReportingService
from src.infrastructure.jira.jira_worklog_service import JiraWorklogService
from src.infrastructure.openproject.enhanced_openproject_client import EnhancedOpenProjectClient
from src.infrastructure.openproject.openproject_bulk_create_service import OpenProjectBulkCreateService
from src.infrastructure.openproject.openproject_custom_field_service import OpenProjectCustomFieldService
from src.utils.performance_optimizer import BatchProcessor


def test_jira_session_requires_a_connected_client() -> None:
    session = object()
    assert jira_session(MagicMock(_session=session)) is session
    with pytest.raises(JiraConnectionError):
        jira_session(None)
    with pytest.raises(JiraConnectionError):
        jira_session(MagicMock(_session=None))  # what JIRA.close() leaves behind


def test_require_jira_raises_without_client() -> None:
    jira = MagicMock()
    assert require_jira(jira) is jira
    with pytest.raises(JiraConnectionError):
        require_jira(None)


def test_unguarded_service_reads_raise_connection_error_without_client() -> None:
    client = MagicMock(jira=None, base_url="https://jira.invalid")
    with pytest.raises(JiraConnectionError):
        JiraReportingService(client)._fetch_favourites()
    with pytest.raises(JiraConnectionError):
        JiraWorklogService(client)._worklog_pages("PROJ-1")


def test_project_metadata_enhanced_uses_existing_sdk_calls() -> None:
    # tests/conftest.py stubs the jira package, so spec the mock with the jira 3.10 SDK
    # methods involved: ``project_status`` does not exist there.
    jira = MagicMock(spec=["project", "issue_types_for_project", "createmeta_issuetypes"])
    project_raw = {
        "id": "10",
        "key": "PROJ",
        "name": "Project",
        "lead": {"name": "alice"},
        "projectTypeKey": "business",
    }
    jira.project.return_value = SimpleNamespace(id="10", key="PROJ", name="Project", raw=project_raw)
    open_status = {"id": "1", "name": "Open", "statusCategory": {"name": "To Do"}}
    jira.issue_types_for_project.return_value = [
        SimpleNamespace(id=raw["id"], name=raw["name"], raw=raw)
        for raw in (
            {"id": "100", "name": "Bug", "subtask": False, "statuses": [open_status]},
            {"id": "101", "name": "Sub", "subtask": True, "statuses": [open_status]},
        )
    ]
    service = JiraProjectService(MagicMock(jira=jira))

    metadata = service.get_project_metadata_enhanced("PROJ")
    assert isinstance(metadata, dict)

    jira.issue_types_for_project.assert_called_once_with("PROJ")
    assert metadata["project"]["lead"] == "alice"
    assert metadata["project"]["project_type_key"] == "business"
    assert [(it["id"], it["name"], it["subtask"]) for it in metadata["issue_types"]] == [
        ("100", "Bug", False),
        ("101", "Sub", True),
    ]
    assert metadata["statuses"] == [{"id": "1", "name": "Open", "description": "", "category": "To Do"}]


def test_enhanced_jira_get_enhanced_issues_delegates_to_existing_method() -> None:
    client = object.__new__(EnhancedJiraClient)
    issues = [object()]
    client.get_all_issues_for_project = MagicMock(return_value=issues)

    assert client.get_enhanced_issues("PROJ", expand_changelog=False) is issues
    client.get_all_issues_for_project.assert_called_once_with("PROJ", expand_changelog=False)


def test_enhanced_openproject_update_work_package_takes_base_keywords() -> None:
    client = object.__new__(EnhancedOpenProjectClient)
    client.session = MagicMock()
    client.session.patch.return_value.json.return_value = {"id": 5}

    assert client.update_work_package(wp_id=5, updates={"subject": "x"}) == {"id": 5}
    client.session.patch.assert_called_once_with("/api/v3/work_packages/5", json={"subject": "x"})


def test_custom_field_cache_never_holds_a_non_list_answer() -> None:
    client = MagicMock()
    client.execute_large_query_to_json_file.return_value = {"error": "unexpected"}
    service = OpenProjectCustomFieldService(client)

    assert service.get_all() == []
    assert service.get_all() == []  # served from the cache
    assert client.execute_large_query_to_json_file.call_count == 1


def test_batch_create_work_packages_merges_batch_results() -> None:
    client = MagicMock()
    client.performance_optimizer.batch_processor.process_batches.return_value = [
        {"created": 2, "failed": 0, "results": [{"id": 1}, {"id": 2}]},
        {"created": 1, "failed": 1, "results": [{"id": 3}, {"error": "x"}]},
    ]
    service = OpenProjectBulkCreateService(client)

    result = service.batch_create_work_packages([{"subject": "a"}, {"subject": "b"}])

    assert result == {
        "created": 3,
        "failed": 1,
        "results": [{"id": 1}, {"id": 2}, {"id": 3}, {"error": "x"}],
    }


def test_batch_create_work_packages_counts_items_of_a_raising_batch_as_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """BatchProcessor drops a batch that raised; its items must still show up as failed."""
    processor = BatchProcessor(batch_size=1, max_workers=2)
    client = MagicMock()
    client.performance_optimizer.batch_processor = processor
    service = OpenProjectBulkCreateService(client)

    def create_batch(batch: list[dict[str, str]], **_kwargs: object) -> dict[str, object]:
        if batch[0]["subject"] == "b":
            msg = "rails console gone"
            raise RuntimeError(msg)
        return {"created": 1, "failed": 0, "results": [{"subject": batch[0]["subject"]}]}

    monkeypatch.setattr(service, "_create_work_packages_batch", create_batch)
    try:
        result = service.batch_create_work_packages([{"subject": "a"}, {"subject": "b"}, {"subject": "c"}])
    finally:
        processor.shutdown()

    assert result["created"] == 2
    assert result["failed"] == 1
