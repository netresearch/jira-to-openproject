# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.native_tags_migration import NativeTagsMigration

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyFields:
    def __init__(self, labels):
        self.labels = labels


class DummyIssue:
    def __init__(self, key: str, labels):
        self.key = key
        self.fields = DummyFields(labels)


class DummyJira:
    def __init__(self) -> None:
        self.issues = {
            "PRJ-1": DummyIssue("PRJ-1", ["alpha", "beta", "alpha"]),
            "PRJ-2": DummyIssue("PRJ-2", []),
        }

    def batch_get_issues(self, keys):
        return {k: self.issues.get(k) for k in keys}


class DummyOp:
    def __init__(self) -> None:
        self.payload = None

    def execute_script_with_data(self, script_content: str, data: object):
        self.payload = list(data) if isinstance(data, list) else []
        # The runner's envelope around the script's JSON (openproject_rails_runner_service).
        return {"status": "success", "data": {"updated": len(self.payload), "failed": 0}}


@pytest.fixture(autouse=True)
def _mock_mappings(monkeypatch: pytest.MonkeyPatch):
    import src.config as cfg

    class DummyMappings:
        def __init__(self) -> None:
            self._m = {"work_package": {"PRJ-1": {"openproject_id": 901}, "PRJ-2": {"openproject_id": 902}}}

        def get_mapping(self, name: str):
            return self._m.get(name, {})

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_native_tags_assigns_tags_to_work_packages():
    mig = NativeTagsMigration(
        jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", DummyOp())
    )
    ex = mig._extract()
    mp = mig._map(ex)
    ld = mig._load(mp)
    assert ld.success is True
    assert ld.updated == 1
