# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.labels_migration import LABELS_CF_NAME, LabelsMigration
from tests.helpers.rails_writes import answer, unguarded

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyIssue:
    def __init__(self, labels: list[str] | None) -> None:
        class F:
            def __init__(self, labels: list[str] | None) -> None:
                self.labels = labels

        self.fields = F(labels)


class DummyJira:
    def batch_get_issues(self, keys):
        return {"J1": DummyIssue(["x", "y", "x"]), "J2": DummyIssue([])}


class DummyOp:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.cf_values_set: list[dict] = []

    def get_custom_field_by_name(self, name: str):
        assert name == LABELS_CF_NAME
        raise Exception("not found")

    def execute_query(self, script: str):
        self.scripts.append(script)
        if "cf.id" in script:
            return 77
        return True

    def bulk_set_wp_custom_field_values(self, values: list[dict]):
        self.cf_values_set.extend(unguarded(values))
        return answer(values)

    def ensure_wp_custom_field_id(self, name: str, field_format: str = "text") -> int:
        return 77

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
                    "J1": {"openproject_id": 2001},
                    "J2": {"openproject_id": 2002},
                },
            }

        def get_mapping(self, name: str):
            return self._m.get(name, {})

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_labels_migration_sets_cf_text():
    mig = LabelsMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", DummyOp()))
    ex = mig._extract()
    mp = mig._map(ex)
    ld = mig._load(mp)
    assert ld.success is True
    assert ld.updated >= 1
