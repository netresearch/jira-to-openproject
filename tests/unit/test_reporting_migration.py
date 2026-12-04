# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Unit tests for ReportingMigration component.

Covers happy path (filter → query, dashboard → wiki page), dashboard
without sharePermissions falling back to the reporting wiki project,
extraction-failure propagation, and load-side error counting when OP
returns success=False.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.reporting_migration import ReportingMigration
from src.models import ComponentResult

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyJira:
    def __init__(
        self,
        filters: list[dict] | None = None,
        dashboards: list[dict] | None = None,
        boom_filters: bool = False,
    ) -> None:
        self.base_url: object = self
        self._filters = filters or []
        self._dashboards = dashboards or []
        self._boom_filters = boom_filters

    def get_filters(self):
        if self._boom_filters:
            raise RuntimeError("filters api down")
        return self._filters

    def get_dashboards(self):
        return self._dashboards

    def get_dashboard_details(self, dash_id: int):
        # Production callers pass detail through; default to looking up the
        # matching dashboard from the listing so tests can place metadata
        # (sharePermissions, gadgets, …) on the listing entries directly.
        for d in self._dashboards:
            if d.get("id") == dash_id:
                return d
        return {"id": dash_id}


class DummyOp:
    def __init__(self, *, fail_query: bool = False, fail_wiki: bool = False) -> None:
        self.fail_query = fail_query
        self.fail_wiki = fail_wiki
        self.queries: list[dict] = []
        self.wikis: list[dict] = []
        self.reporting_calls: list[tuple[str, str]] = []

    def ensure_reporting_project(self, identifier: str, name: str):
        self.reporting_calls.append((identifier, name))
        return 555

    def create_or_update_query(self, **payload):
        self.queries.append(payload)
        if self.fail_query:
            return {"success": False, "error": "no"}
        return {"success": True, "id": 700 + len(self.queries)}

    def create_or_update_wiki_page(self, **payload):
        self.wikis.append(payload)
        if self.fail_wiki:
            return {"success": False, "error": "no"}
        return {"success": True, "id": 800 + len(self.wikis)}


def _migration(jira: DummyJira, op: DummyOp) -> ReportingMigration:
    """Build the migration around the Jira and OpenProject test doubles."""
    return ReportingMigration(jira_client=cast("JiraClient", jira), op_client=cast("OpenProjectClient", op))


@pytest.fixture
def _mock_mappings(monkeypatch: pytest.MonkeyPatch):
    import src.config as cfg

    def anonymous(source, kind, identifier, *, verify=True):
        rows = source._filters if kind == "filter" else source._dashboards
        return next((row for row in rows if row["id"] == identifier and not row.get("private")), None)

    monkeypatch.setattr("src.application.components.reporting_migration.public_report", anonymous)

    class DummyMappings:
        def __init__(self) -> None:
            self._m = {"project": {"PROJ": {"openproject_id": 11}}}

        def get_mapping(self, name: str):
            return self._m.get(name, {})

        def set_mapping(self, name: str, value):
            self._m[name] = value

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_reporting_migration_end_to_end_creates_query_and_wiki(_mock_mappings: None) -> None:
    """One filter → one query, one dashboard with PROJ share → one wiki page."""
    filters = [{"id": 10, "name": "My filter", "jql": "project = PROJ", "owner": {"displayName": "Alice"}}]
    dashboards = [
        {
            "id": 20,
            "name": "Ops",
            "sharePermissions": [{"project": {"key": "PROJ"}}],
            "gadgets": [{"title": "Pie chart"}],
        },
    ]
    op = DummyOp()
    mig = _migration(DummyJira(filters=filters, dashboards=dashboards), op)

    extracted = mig._extract()
    mapped = mig._map(extracted)
    result = mig._load(mapped)

    assert extracted.success is True
    assert extracted.total_count == 2
    assert mapped.success is True
    assert mapped.details["filters"] == 1
    assert mapped.details["dashboards"] == 1
    assert result.success is True
    # One saved query, the original JQL page and the dashboard summary.
    assert result.success_count == 3
    assert op.queries[0]["project_id"] == 11
    assert op.queries[0]["options"] == {"include_subprojects": False, "filters": []}
    assert "project = PROJ" in op.wikis[1]["content"]
    # Wiki page got the matched project_id from sharePermissions (11), not the
    # reporting fallback (555).
    assert op.wikis[0]["project_id"] == 11


def test_reporting_migration_dashboard_without_share_uses_reporting_project(
    _mock_mappings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dashboard with no share + ensure_reporting_project succeeds → falls back to reporting project."""
    # Isolate from any developer .env.local that pre-configures
    # reporting_wiki_project / reporting_wiki_project_name in
    # config.openproject_config — those would override the
    # ensure_reporting_project() fallback (555) and break the assertion.
    import src.config as cfg

    monkeypatch.setitem(cfg.openproject_config, "reporting_wiki_project", "")  # ty: ignore[invalid-argument-type]  # ty rejects a TypedDict as setitem's Mapping
    monkeypatch.setitem(cfg.openproject_config, "reporting_wiki_project_name", "")  # ty: ignore[invalid-argument-type]  # ty rejects a TypedDict as setitem's Mapping

    dashboards = [{"id": 30, "name": "Lonely", "sharePermissions": []}]
    op = DummyOp()
    mig = _migration(DummyJira(dashboards=dashboards), op)

    extracted = mig._extract()
    mapped = mig._map(extracted)

    assert mapped.success is True
    assert isinstance(mapped.data, dict)
    # Reporting project ensured at least once.
    assert len(op.reporting_calls) == 1
    # Wiki payload built using fallback reporting project id (555).
    assert mapped.data["wiki_pages"][0]["project_id"] == 555
    assert mapped.details["skipped_dashboards"] == 0


def test_reporting_migration_map_returns_failure_when_extract_failed(
    _mock_mappings: None,
) -> None:
    """A failed extract result short-circuits the map phase."""
    op = DummyOp()
    mig = _migration(DummyJira(), op)

    failed = ComponentResult(success=False, message="upstream went away")
    mapped = mig._map(failed)

    assert mapped.success is False
    assert "extraction failed" in (mapped.message or "").lower()


def test_reporting_migration_load_counts_op_failures(_mock_mappings: None) -> None:
    """When OP returns success=False on query create, _load reflects the failure count."""
    filters = [{"id": 1, "name": "x", "jql": "project=PROJ"}]
    dashboards = [{"id": 2, "name": "d", "sharePermissions": [{"project": {"key": "PROJ"}}]}]
    op = DummyOp(fail_query=True)
    mig = _migration(DummyJira(filters=filters, dashboards=dashboards), op)

    extracted = mig._extract()
    mapped = mig._map(extracted)
    result = mig._load(mapped)

    assert result.success is False
    assert result.failed_count >= 1
    # Wiki page still got created in this scenario.
    assert result.success_count >= 1


def test_restricted_catalog_metadata_never_reaches_openproject(_mock_mappings):
    op = DummyOp()
    jira = DummyJira(
        filters=[{"id": 21, "name": "Restricted filter", "private": True}],
        dashboards=[{"id": 42, "name": "Restricted dashboard", "private": True}],
    )
    result = _migration(jira, op).run()
    assert result.details["skipped_filters"] == [21]
    assert result.details["held_dashboard_ids"] == [42]
    assert op.queries == []
    assert op.wikis == []
    assert op.reporting_calls == []


def test_complex_public_jql_is_preserved_without_creating_an_unfiltered_query(_mock_mappings):
    op = DummyOp()
    source = DummyJira(filters=[{"id": 28, "jql": "project = PROJ AND status = Done"}])
    result = _migration(source, op).run()
    assert result.success
    assert op.queries == []
    assert "project = PROJ AND status = Done" in op.wikis[0]["content"]


@pytest.mark.parametrize(
    ("status", "actor", "response_id", "expected"),
    [
        (200, "anonymous", "28", True),
        (403, "anonymous", "28", False),
        (200, "agent", "28", False),
        (200, "anonymous", "81", False),
    ],
)
def test_public_read_requires_anonymous_identity_and_matching_id(monkeypatch, status, actor, response_id, expected):
    from unittest.mock import MagicMock

    from src.infrastructure.jira.jira_public_reporting import public_report

    session = MagicMock()
    session.__enter__.return_value = session
    response = session.get.return_value
    response.status_code = status
    response.is_redirect = False
    response.headers = {"Content-Type": "application/json", "X-AUSERNAME": actor}
    response.json.return_value = {"id": response_id, "jql": "project = TEST"}
    monkeypatch.setattr("src.infrastructure.jira.jira_public_reporting.requests.Session", lambda: session)
    record = public_report("https://jira.example.invalid/base", "filter", "28")
    assert session.trust_env is False
    session.get.assert_called_once_with(
        "https://jira.example.invalid/base/rest/api/2/filter/28", timeout=20, allow_redirects=False
    )
    assert (record is not None) is expected


def _jira_response(status: int, body: dict, actor: str = "anonymous"):
    import json

    import requests

    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers.update({"Content-Type": "application/json;charset=UTF-8", "X-AUSERNAME": actor})
    return response


class _AnonymousSession:
    def __init__(self, responses: dict[str, object]) -> None:
        self.responses = responses

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def get(self, url, timeout, allow_redirects):
        return self.responses[url.rsplit("/", 1)[-1]]


# This Jira answers an anonymous read of a filter it does not share with 400.
LIVE_400 = {"errorMessages": ["The selected filter is not available to you"], "errors": {}}


def test_anonymous_400_holds_the_filter_back_and_the_component_continues(monkeypatch):
    import src.config as cfg

    responses = {
        "19520": _jira_response(400, LIVE_400),
        "28": _jira_response(200, {"id": "28", "name": "Public", "jql": "project = PROJ"}),
    }
    monkeypatch.setattr(
        "src.infrastructure.jira.jira_public_reporting.requests.Session", lambda: _AnonymousSession(responses)
    )
    monkeypatch.setattr(cfg, "mappings", type("M", (), {"get_mapping": lambda self, name: {}})(), raising=False)
    jira = DummyJira(filters=[{"id": 19520, "name": "Team only"}, {"id": 28, "name": "Public"}])
    jira.base_url = "https://jira.example.invalid"
    op = DummyOp()
    result = _migration(jira, op).run()
    assert result.success
    assert result.details["skipped_filters"] == [19520]
    assert [page["title"] for page in op.wikis] == ["Jira Filter 28"]


def test_anonymous_server_error_is_not_read_as_not_public(monkeypatch):
    import requests

    from src.infrastructure.jira.jira_public_reporting import public_report

    responses = {"28": _jira_response(500, {"errorMessages": ["Internal error"]})}
    monkeypatch.setattr(
        "src.infrastructure.jira.jira_public_reporting.requests.Session", lambda: _AnonymousSession(responses)
    )
    with pytest.raises(requests.HTTPError):
        public_report("https://jira.example.invalid", "filter", "28")
