# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Migrate Jira votes count to OpenProject via integer CF fallback.

Creates/ensures a WorkPackage custom field "Votes" (int) and writes the
Jira `fields.votes.votes` count for mapped issues.
"""

from __future__ import annotations

from src.application.components import written_values
from src.application.components.base_migration import register_entity_types
from src.application.components.level_fields import LevelFieldsMigration
from src.config import logger
from src.infrastructure.jira.jira_client import JiraClient
from src.infrastructure.openproject.openproject_client import OpenProjectClient
from src.models import ComponentResult, WorkPackageMappingEntry
from src.models.jira import JiraIssueFields

VOTES_CF_NAME = "Votes"


@register_entity_types("votes_reactions")
class VotesMigration(LevelFieldsMigration):  # noqa: D101
    def __init__(self, jira_client: JiraClient, op_client: OpenProjectClient) -> None:
        super().__init__(jira_client=jira_client, op_client=op_client)

    def _get_current_entities_for_type(self, entity_type: str) -> list[dict]:
        """Get current entities for change detection.

        VotesMigration is a transformation-only component that operates on
        already-migrated work packages. It doesn't fetch source data from Jira,
        so change detection is not supported.

        Args:
            entity_type: Type of entities

        Raises:
            ValueError: Always, as this migration is transformation-only

        """
        msg = f"{type(self).__name__} is transformation-only and does not support change detection for entity type: {entity_type}"
        raise ValueError(msg)

    def _extract(self) -> ComponentResult:
        """Extract Jira votes count per issue mapped to a WP."""
        wp_map = self._work_package_map()
        keys = self._jira_keys_from_wp_map(wp_map)
        issues = self._merge_batch_issues(keys)

        votes_by_key: dict[str, int] = {}
        for k, issue in issues.items():
            try:
                fields = JiraIssueFields.from_issue_any(issue)
                count = fields.votes.votes if fields.votes else None
                if isinstance(count, int):
                    votes_by_key[k] = count
            except Exception:
                continue
        return ComponentResult(success=True, data={"votes": votes_by_key})

    def _load(self, mapped: ComponentResult) -> ComponentResult:
        cf_id = self._ensure_wp_custom_field(VOTES_CF_NAME, "int")
        if not cf_id:
            return ComponentResult(success=False, failed=1)

        wp_map = self._index_by_jira_key(self._work_package_map())
        votes_by_key: dict[str, int] = self._data_dict(mapped).get("votes", {})  # type: ignore[assignment]

        # Collect all CF values for bulk update
        cf_values_to_set: list[dict] = []
        projects_with_values: set[int] = set()

        for jira_key, count in votes_by_key.items():
            # Only track non-zero votes (meaningful values)
            if count == 0:
                continue
            raw_entry = wp_map.get(jira_key)
            if raw_entry is None:
                continue
            try:
                entry = WorkPackageMappingEntry.from_legacy(jira_key, raw_entry)
            except ValueError:
                # Corrupt or unsupported wp_map shape — skip silently to
                # preserve the pre-typed call-site behaviour.
                continue
            wp_id = int(entry.openproject_id)
            # Track project for selective enablement
            if entry.openproject_project_id is not None:
                projects_with_values.add(int(entry.openproject_project_id))
            cf_values_to_set.append(
                {
                    "work_package_id": wp_id,
                    "custom_field_id": cf_id,
                    "value": str(count),
                },
            )

        # Bulk set all CF values in single Rails call
        updated = 0
        failed = 0
        if cf_values_to_set:
            logger.info("Bulk setting %d votes values...", len(cf_values_to_set))
            # A value changed in OpenProject since J2O wrote it is kept (ADR-013).
            outcome = written_values.write_custom_values(self.op_client, cf_values_to_set, what="votes", logger=logger)
            updated = outcome.updated + outcome.unchanged
            failed = outcome.failed
            logger.info("Bulk votes: updated=%d, failed=%d", updated, failed)

        # Enable CF only for projects that have values
        if projects_with_values:
            self._enable_cf_for_projects(cf_id, projects_with_values, cf_name=VOTES_CF_NAME)

        return ComponentResult(success=failed == 0, updated=updated, failed=failed)

    def run(self) -> ComponentResult:
        """Run Votes migration, also for the level work packages (ADR-009)."""
        return self._with_level_fields(lambda: self._run_etl_pipeline("Votes"))
