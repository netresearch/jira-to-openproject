# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.watcher_migration import WatcherMigration

if TYPE_CHECKING:
    from src.infrastructure.jira.jira_client import JiraClient
    from src.infrastructure.openproject.openproject_client import OpenProjectClient


class DummyOpClient:
    def __init__(self) -> None:
        self.added: list[tuple[int, int]] = []
        self.bulk_watchers: list[dict] = []

    def add_watcher(self, wp_id: int, user_id: int) -> bool:
        self.added.append((wp_id, user_id))
        return True

    def bulk_add_watchers(self, watchers: list[dict]):
        self.bulk_watchers.extend(watchers)
        # Track what was added for assertions. Production calls this with
        # {"work_package_id": ..., "user_id": ...} dicts.
        for w in watchers:
            self.added.append((w["work_package_id"], w["user_id"]))
        return {"created": len(watchers), "skipped": 0, "failed": 0}


@pytest.fixture(autouse=True)
def _map_store(monkeypatch: pytest.MonkeyPatch):
    class DummyMappings:
        def __init__(self) -> None:
            self._maps: dict[str, dict[str, object]] = {
                "work_package": {"J1": {"openproject_id": 10}},
                "user": {"alice": {"openproject_id": 5}},
            }

        def get_mapping(self, name: str) -> dict[str, object]:
            return self._maps.get(name, {})

        def set_mapping(self, name: str, data: dict[str, object]) -> None:
            self._maps[name] = data

    dummy = DummyMappings()
    import src.config as cfg

    monkeypatch.setattr(cfg, "mappings", dummy, raising=False)
    return dummy


def test_watcher_migration_adds_watchers(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            return [{"name": "alice"}]

    jira = DummyJira()
    wm = WatcherMigration(jira_client=cast("JiraClient", jira), op_client=cast("OpenProjectClient", op))

    # Production iterates a Jira issues cache on disk; seed a minimal one so
    # the loop actually visits J1 instead of skipping on an empty dict.
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    assert res.success
    assert op.added == [(10, 5)]


# --- Skip-reason breakdown ---------------------------------------------------
# Per the live NRS audit (2026-05-06): the watcher migration silently
# dropped 58% of watchers with no per-row logging. These tests pin a
# categorized ``skip_reasons`` breakdown surfaced in
# ``result.details`` so the next live run is diagnosable.


def test_skip_reasons_user_unmapped(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """Most common skip in practice — watcher is a Jira user not in
    the OP user mapping (locked / disabled / never logged in to OP).
    """
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            # alice is in the user map (id=5), bob is NOT.
            return [{"name": "alice"}, {"name": "bob"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    breakdown = res.details["skip_reasons"]
    assert breakdown.get("user_unmapped") == 1, breakdown
    assert res.details["created"] == 1


def test_watcher_resolves_via_server_dc_key(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """On Jira Server/DC the user mapping is keyed by the Jira ``key``
    (e.g. JIRAUSER18400), which differs from ``name`` for renamed/inactive
    accounts. The resolver must probe ``key`` so such watchers map instead of
    being skipped as ``user_unmapped`` (#260).
    """
    _map_store.set_mapping("user", {"JIRAUSER18400": {"openproject_id": 7}})
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            # name differs from the Jira key, which is how the map is keyed.
            return [{"key": "JIRAUSER18400", "name": "anne.geissler"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    assert res.success
    assert op.added == [(10, 7)], res.details


def test_skip_reasons_wp_unmapped(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """Issue whose key isn't in the WP map → ``wp_unmapped``."""
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            return [{"name": "alice"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    # J99 is NOT in the WP mapping; J1 IS (mapped to id=10).
    (cache_dir / "jira_issues_cache.json").write_text(
        '{"J1": {"key": "J1"}, "J99": {"key": "J99"}}',
    )
    wm.data_dir = cache_dir

    res = wm.run()
    breakdown = res.details["skip_reasons"]
    assert breakdown.get("wp_unmapped") == 1, breakdown


def test_unmapped_users_set_is_distinct(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """Same Jira user watching N issues counts ONCE in the unmapped set.

    Per the live TEST audit (2026-05-06): 38 watcher rows missing,
    but likely only ~10 distinct users. Telling the operator
    "10 users to fix" is far more actionable than "38 watchers
    skipped". Pin the dedup so a future regression that increments
    a list (instead of a set) is caught.
    """
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            # Same unmapped user (bob) appears on every issue.
            return [{"name": "bob"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    # 3 issues all mapped to the same WP, all watched by ``bob``.
    _map_store.set_mapping(
        "work_package",
        {
            "J1": {"openproject_id": 10},
            "J2": {"openproject_id": 11},
            "J3": {"openproject_id": 12},
        },
    )
    (cache_dir / "jira_issues_cache.json").write_text(
        '{"J1": {"key": "J1"}, "J2": {"key": "J2"}, "J3": {"key": "J3"}}',
    )
    wm.data_dir = cache_dir

    res = wm.run()
    # 3 watcher rows dropped (one per issue) but only 1 distinct user.
    assert res.details["unmapped_user_count"] == 1, res.details
    assert res.details["unmapped_users"] == ["bob"], res.details
    # Aggregate skip count still matches all the dropped rows.
    assert res.details["skip_reasons"].get("user_unmapped") == 3, res.details


def test_unmapped_users_records_identity_via_probe_order(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """Recorded identity matches ``_resolve_user_id``'s probe order.

    Operators search the user mapping with the SAME identity the
    resolver tried. Logging ``account_id`` first (then name, email,
    display_name) means the operator can paste the logged value
    straight into the mapping key.
    """
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            # Watcher with both account_id AND name; account_id wins.
            return [{"accountId": "557058:abc", "name": "fallback-name"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    # account_id wins over name in the probe order.
    assert res.details["unmapped_users"] == ["557058:abc"], res.details


def test_unmapped_users_empty_when_all_mapped(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """All watchers map cleanly → unmapped_users is empty list."""
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            return [{"name": "alice"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    assert res.details["unmapped_users"] == [], res.details
    assert res.details["unmapped_user_count"] == 0


def test_skip_reasons_breakdown_sums_to_total_skipped(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """The breakdown's values must sum to the aggregate ``skipped``.

    Mirror of the relation-side ``test_run_skip_reasons_breakdown_sums_to_total_skipped``.
    Pins the load-bearing invariant: a future refactor that
    introduces a bare ``skipped += 1`` (bypassing the Counter) or
    stops adding ``bulk_dedup_or_invalid`` to the breakdown dict
    would silently desynchronize the breakdown from the aggregate.
    Multiple buckets fire simultaneously here so the sum-check is
    actually exercised.
    """
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            # Two unmapped users on J1, plus a parse-failure-shaped object
            return [{"name": "alice"}, {"name": "bob"}, {"name": "charlie"}, None]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    # J1 is mapped (will see the unmapped-user + parse-fail buckets fire);
    # J99 is NOT (will see the wp_unmapped bucket fire).
    (cache_dir / "jira_issues_cache.json").write_text(
        '{"J1": {"key": "J1"}, "J99": {"key": "J99"}}',
    )
    wm.data_dir = cache_dir

    res = wm.run()
    breakdown = res.details["skip_reasons"]

    # Multiple buckets must have fired (different reasons).
    assert len([k for k, v in breakdown.items() if v]) >= 2, breakdown

    # Sum of breakdown values must equal the aggregate ``skipped``.
    assert sum(breakdown.values()) == res.details["skipped"], (
        breakdown,
        res.details["skipped"],
    )


def test_watcher_migration_fails_loud_on_empty_wp_mapping(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """Empty WP mapping must FAIL loud — same anti-pattern as #194/#197.

    If ``work_packages_skeleton`` didn't persist its mapping, the
    pre-#198 watcher path returned the default ``success=True``
    result with a "skipping" log line, masking the upstream
    failure. Pin: empty WP mapping → ``success=False`` with the
    stable ``missing_work_package_mapping`` error tag.
    """
    op = DummyOpClient()
    # Override autouse fixture with an empty WP mapping (the bug
    # condition). The cache file is irrelevant — early exit fires
    # before it's checked.
    _map_store.set_mapping("work_package", {})

    class DummyJira:
        def get_issue_watchers(self, key: str):
            return []

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    wm.data_dir = tmp_path

    res = wm.run()

    assert res.success is False, res
    assert any("missing_work_package_mapping" in str(e) for e in (res.errors or [])), res.errors


def test_skip_reasons_empty_when_all_succeed(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """All watchers map cleanly → ``skip_reasons`` is empty dict."""
    op = DummyOpClient()

    class DummyJira:
        def get_issue_watchers(self, key: str):
            return [{"name": "alice"}]

    wm = WatcherMigration(jira_client=cast("JiraClient", DummyJira()), op_client=cast("OpenProjectClient", op))
    cache_dir = tmp_path / "data"
    cache_dir.mkdir()
    (cache_dir / "jira_issues_cache.json").write_text('{"J1": {"key": "J1"}}')
    wm.data_dir = cache_dir

    res = wm.run()
    breakdown = res.details["skip_reasons"]
    assert breakdown == {}, breakdown
    assert res.details["created"] == 1
    assert res.details["skipped"] == 0


def test_watchers_added_without_issue_cache(
    monkeypatch: pytest.MonkeyPatch,
    _map_store,
    tmp_path,
):
    """No ``jira_issues_cache.json`` → watchers still get processed.

    Regression: live TEST run (2026-05-07) showed all 4204 watchers
    skipped as ``empty_issue`` because the no-cache fallback built
    ``issues = {k: {} for k in jira_keys}`` and the immediate
    ``if not issue: skip_reasons["empty_issue"]`` rejected every
    placeholder. The ``issue`` value is only used by the
    field-fallback path when the explicit ``get_issue_watchers``
    API call raises — without a cache the API call still works,
    so we must iterate keys regardless.
    """
    op = DummyOpClient()

    class DummyJira:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_issue_watchers(self, key: str):
            self.calls.append(key)
            return [{"name": "alice"}]

    jira = DummyJira()
    wm = WatcherMigration(jira_client=cast("JiraClient", jira), op_client=cast("OpenProjectClient", op))
    # Empty data_dir — NO cache file present.
    wm.data_dir = tmp_path

    res = wm.run()

    # The watcher was created via the API path despite no cache.
    assert res.success
    assert op.added == [(10, 5)], op.added
    assert "J1" in jira.calls, jira.calls
    # No ``empty_issue`` skip reason — that bucket has been removed.
    assert "empty_issue" not in res.details["skip_reasons"], res.details
