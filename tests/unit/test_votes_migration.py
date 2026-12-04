# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.votes_migration import VOTES_CF_NAME, VotesMigration
from tests.helpers.rails_writes import answer, unguarded

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyVotes:
    def __init__(self, votes: int | None) -> None:
        self.votes = votes


class DummyFields:
    def __init__(self, votes: int | None) -> None:
        self.votes = DummyVotes(votes) if votes is not None else None


class DummyIssue:
    def __init__(self, key: str, votes: int | None) -> None:
        self.key = key
        self.fields = DummyFields(votes)


class DummyJira:
    def __init__(self) -> None:
        self.issues = {
            "PRJ-1": DummyIssue("PRJ-1", 5),
            "PRJ-2": DummyIssue("PRJ-2", None),
        }

    def batch_get_issues(self, keys):
        return {k: self.issues.get(k) for k in keys}


class DummyOp:
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.cf_values_set: list[dict] = []

    def get_custom_field_by_name(self, name: str):
        assert name == VOTES_CF_NAME
        raise Exception("not found")

    def execute_query(self, script: str):
        self.queries.append(script)
        if "cf.id" in script:
            return 702
        return True

    def bulk_set_wp_custom_field_values(self, values: list[dict]):
        self.cf_values_set.extend(unguarded(values))
        self.guards = [value.get("_j2o_guard") for value in values]
        return answer(values)

    def ensure_wp_custom_field_id(self, name: str, field_format: str = "text") -> int:
        return 702

    def enable_custom_field_for_projects(
        self,
        cf_id: int,
        project_ids: set[int],
        cf_name: str | None = None,
    ) -> None:
        return None


@pytest.fixture(autouse=True)
def _mock_mappings(monkeypatch: pytest.MonkeyPatch):
    import src.config as cfg

    class DummyMappings:
        def __init__(self) -> None:
            self._m = {
                "work_package": {
                    "PRJ-1": {"openproject_id": 10001},
                    "PRJ-2": {"openproject_id": 10002},
                },
            }

        def get_mapping(self, name: str):
            return self._m.get(name, {})

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_votes_migration_sets_cf():
    op = DummyOp()
    mig = VotesMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    ex = mig._extract()
    mp = mig._map(ex)
    ld = mig._load(mp)
    assert ld.success is True
    assert ld.updated == 1
    # Every votes write carries the guard of ADR-013.
    assert op.guards == [{"attr": "customField702", "expect": None, "overwrite": False}]
