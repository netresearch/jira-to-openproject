# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.inline_refs_migration import InlineRefsMigration

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyJira:
    pass


class DummyOp:
    def __init__(self) -> None:
        self.last_ids = None

    def execute_script_with_data(self, script_content: str, data: object):
        self.last_ids = [item["id"] for item in data] if isinstance(data, list) else []
        # The runner's envelope around the script's JSON (openproject_rails_runner_service).
        return {"status": "success", "data": {"updated": len(self.last_ids), "failed": 0, "digests": {}}}


@pytest.fixture(autouse=True)
def _mock_mappings(monkeypatch: pytest.MonkeyPatch):
    import src.config as cfg

    class DummyMappings:
        def __init__(self) -> None:
            self._m = {"work_package": {"PRJ-1": {"openproject_id": 801}, "PRJ-2": {"openproject_id": 802}}}

        def get_mapping(self, name: str):
            return self._m.get(name, {})

    monkeypatch.setattr(cfg, "mappings", DummyMappings(), raising=False)


def test_inline_refs_invokes_script_with_wp_ids():
    mig = InlineRefsMigration(
        jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", DummyOp())
    )
    ex = mig._extract()
    mp = mig._map(ex)
    ld = mig._load(mp)
    assert ld.success is True
    assert ld.updated == 2
