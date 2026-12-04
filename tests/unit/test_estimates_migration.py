# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.estimates_migration import EstimatesMigration
from tests.helpers.rails_writes import answer, unguarded

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyTT:
    def __init__(self, originalEstimate=None, remainingEstimate=None):
        self.originalEstimate = originalEstimate
        self.remainingEstimate = remainingEstimate


class DummyFields:
    def __init__(self, timeoriginalestimate=None, timeestimate=None, timetracking=None):
        self.timeoriginalestimate = timeoriginalestimate
        self.timeestimate = timeestimate
        self.timetracking = timetracking


class DummyIssue:
    def __init__(self, key: str, fields: DummyFields) -> None:
        self.key = key
        self.fields = fields


class DummyJira:
    def __init__(self) -> None:
        self.issues = {
            "PRJ-1": DummyIssue("PRJ-1", DummyFields(timeoriginalestimate=7200, timeestimate=3600)),
            "PRJ-2": DummyIssue("PRJ-2", DummyFields(timetracking=DummyTT("1h 30m", "45m"))),
            "PRJ-3": DummyIssue("PRJ-3", DummyFields(timeoriginalestimate=None, timeestimate=None)),
        }

    def batch_get_issues(self, keys):
        return {k: self.issues[k] for k in keys if k in self.issues}


class DummyOp:
    def __init__(self) -> None:
        self.updated_payloads: list[dict] = []

    def batch_update_work_packages(self, updates):
        self.updated_payloads.extend(unguarded(updates))
        return answer(updates)


@pytest.fixture(autouse=True)
def _mock_mappings(monkeypatch: pytest.MonkeyPatch):
    import src.config as cfg

    class DummyMappings:
        def __init__(self) -> None:
            self._m = {
                "work_package": {
                    "PRJ-1": {"openproject_id": 2001},
                    "PRJ-2": {"openproject_id": 2002},
                    "PRJ-3": {"openproject_id": 2003},
                },
            }

        def get_mapping(self, name: str):
            return self._m.get(name, {})

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_estimates_migration_end_to_end():
    mig = EstimatesMigration(
        jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", DummyOp())
    )
    ex = mig._extract()
    mp = mig._map(ex)
    ld = mig._load(mp)
    assert mp.success is True
    assert ld.success is True
    # Should update PRJ-1 and PRJ-2; PRJ-3 has no estimates
    assert ld.updated == 2


def test_estimates_include_numeric_jira_ids_and_partial_updates():
    migration = EstimatesMigration(
        jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", DummyOp())
    )
    mapping = migration.mappings.get_mapping("work_package")
    mapping["801"] = {"jira_key": "PRJ-1", **mapping.pop("PRJ-1")}
    mapped = migration._map(migration._extract())
    assert isinstance(mapped.data, dict)
    assert {"id": 2001, "estimated_hours": 2.0, "remaining_hours": 1.0} in mapped.data["updates"]
    # Rails answers for every guarded row but the last one.
    migration.op_client.batch_update_work_packages = lambda updates: answer(updates[:-1])
    result = migration._load(mapped)
    assert not result.success
    assert result.failed == 1
