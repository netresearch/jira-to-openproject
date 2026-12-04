# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Comprehensive Time Entry Migration for Jira to OpenProject migration.

This module provides complete time tracking data migration capabilities:
1. Extracts work logs from Jira with all metadata
2. Extracts Tempo time entries with account and billing information
3. Transforms and maps time entries to OpenProject format
4. Handles bulk migration with error handling and reporting
5. Integrates with Rails console for advanced operations
6. Provides comprehensive validation and reporting
"""

import json
import os
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from src import config
from src.application.components.work_package_files import write_issue_snapshot
from src.display import configure_logging
from src.infrastructure.jira.comment_audience import has_comment_audience
from src.infrastructure.jira.jira_client import JiraClient
from src.infrastructure.openproject.openproject_client import OpenProjectClient
from src.models.migration_error import MigrationError
from src.utils.scoped_receipts import ScopedReceipts
from src.utils.tempo_attribute_archive import has_values, seal_values
from src.utils.time_entry_transformer import TimeEntryTransformer

# Get logger from config
logger = configure_logging("INFO", None)


type EntryOutcome = tuple[str, int | str | None, str | None]


def _extract_worklog_keys_from_op_entries(
    entries: list[dict[str, Any]],
    worklog_cf_id: int,
) -> set[str]:
    """Pull the set of ``jira_worklog_key`` values present on existing OP
    TimeEntries.

    OP's serialized ``custom_field_values`` shape is a list of dicts with
    ``custom_field_id`` (no ``name`` key), so the dedup loop can't match
    by CF name. Resolve the CF id once and match by id here.

    Backward-compat: also handles a flat ``jira_worklog_key`` meta
    passthrough and the legacy ``customFields`` / ``cfs`` payload keys.
    """
    keys: set[str] = set()
    for te in entries:
        if not isinstance(te, dict):
            continue
        # Meta passthrough — older code shapes / per-entry HTTP path
        meta_key = te.get("jira_worklog_key")
        if isinstance(meta_key, str) and meta_key:
            keys.add(meta_key)
        for name in ("custom_fields", "customFields", "cfs"):
            keys.update(_worklog_custom_values(te.get(name), worklog_cf_id))
    return keys


def _worklog_custom_values(values: Any, worklog_cf_id: int) -> set[str]:
    if isinstance(values, dict):
        value = values.get(str(worklog_cf_id)) or values.get(worklog_cf_id)
        return {value} if isinstance(value, str) and value else set()
    keys = set()
    for item in values if isinstance(values, list) else ():
        if not isinstance(item, dict):
            continue
        try:
            field_id = int(item.get("custom_field_id"))
        except TypeError, ValueError:
            continue
        value = item.get("value")
        if field_id == worklog_cf_id and isinstance(value, str) and value:
            keys.add(value)
    return keys


def _filter_already_migrated_entries(
    entries: list[dict[str, Any]],
    existing_keys: set[str],
) -> tuple[list[dict[str, Any]], int]:
    """Drop entries whose ``_meta.jira_worklog_key`` is already in OP.

    Without this filter, the batch path of the time-entry migrator
    happily re-creates every worklog on every run — Bug C: running the
    migration twice produced 10606 TimeEntries vs 5303 worklogs in
    Jira.

    Returns ``(kept, skipped_count)``. Entries without a worklog key
    are kept (we can't dedup them; the surrounding migrator warns).
    """
    if not existing_keys:
        return entries, 0
    kept: list[dict[str, Any]] = []
    skipped = 0
    for e in entries:
        meta = e.get("_meta") if isinstance(e, dict) else None
        key = meta.get("jira_worklog_key") if isinstance(meta, dict) else None
        if (
            isinstance(meta, dict)
            and isinstance(key, str)
            and key
            and key in existing_keys
            and not meta.get("tempo_archive")
        ):
            skipped += 1
            continue
        kept.append(e)
    return kept, skipped


class TimeEntryMigrationResult(TypedDict):
    """Type hint for time entry migration results."""

    total_work_logs_found: int
    jira_work_logs_extracted: int
    tempo_entries_extracted: int
    successful_transformations: int
    failed_transformations: int
    successful_migrations: int
    failed_migrations: int
    skipped_entries: int
    unmappable_entries: int
    errors: list[str]
    warnings: list[str]
    processing_time_seconds: float
    tempo_fields_changed: NotRequired[int]  # set by _record_migration_totals()


class TimeEntryMigrator:
    """Comprehensive time entry migrator for Jira to OpenProject migration."""

    def __init__(
        self,
        jira_client: JiraClient,
        op_client: OpenProjectClient,
        data_dir: Path | None = None,
    ) -> None:
        """Initialize the Time Entry Migrator.

        Args:
            jira_client: JiraClient instance for accessing Jira data
            op_client: OpenProjectClient instance for creating time entries
            data_dir: Directory for storing migration data files

        """
        self.jira_client = jira_client
        self.op_client = op_client
        self.logger = logger
        self.data_dir = data_dir or Path(config.get_path("data"))

        # Data storage
        self.extracted_work_logs: dict[str, list[dict[str, Any]]] = {}
        self.extracted_tempo_entries: list[dict[str, Any]] = []
        self.transformed_time_entries: list[dict[str, Any]] = []

        # Migration mappings
        self._worklog_receipts = ScopedReceipts([])
        self.on_worklog_read: Callable[[int, int, bool], None] | None = None
        self._failed_worklog_issues: set[str] = set()
        self._tempo_read_failed = False
        self._combined_tempo = 0
        self._expected_attribute_origins: set[str] = set()
        self._verified_attribute_origins: set[str] = set()
        self._written_attribute_origins: set[str] = set()
        # Tempo billable hours and approval status written or updated (#490), from every receipt.
        self._tempo_fields_changed = 0
        self._requested_issues: set[str] | None = None
        self._target_projects: dict[str, int] = {}
        # Jira key to the security level a selected level issue must still have (ADR-009).
        self._level_ids: dict[str, str] = {}
        self.user_mapping: dict[str, int] = {}
        self.work_package_mapping: dict[str, int] = {}
        self.activity_mapping: dict[str, int] = {}
        self.project_mapping: dict[str, int] = {}
        self.default_activity_id: int | None = None

        # Results tracking
        self.migration_results: TimeEntryMigrationResult = {
            "total_work_logs_found": 0,
            "jira_work_logs_extracted": 0,
            "tempo_entries_extracted": 0,
            "successful_transformations": 0,
            "failed_transformations": 0,
            "successful_migrations": 0,
            "failed_migrations": 0,
            "skipped_entries": 0,
            "unmappable_entries": 0,
            "errors": [],
            "warnings": [],
            "processing_time_seconds": 0.0,
        }

        # Initialize transformer (will be updated with mappings)
        self.transformer = TimeEntryTransformer()

        # Load mappings if available
        self._load_mappings()

        # Fast-forward / upsert controls
        self._ff_enabled: bool = False
        self._ff_field: str = "updated"  # or 'created'
        self._ff_cutoff: datetime | None = None
        self._upsert_enabled: bool = False

    @property
    def unreadable_issues(self) -> frozenset[str]:
        """The issues whose work logs the last extraction could not read."""
        return frozenset(self._failed_worklog_issues)

    # == Timestamp helpers ==
    @staticmethod
    def _parse_ts(ts: str | None) -> datetime | None:
        if not ts or not isinstance(ts, str):
            return None
        ts = ts.strip()
        # Try multiple common formats (OP Ruby .to_s and Jira ISO)
        fmts = [
            "%Y-%m-%d %H:%M:%S %Z",
            "%Y-%m-%d %H:%M:%S %z",
            "%Y-%m-%dT%H:%M:%S.%f%z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S.%fZ",
            "%Y-%m-%dT%H:%M:%SZ",
        ]
        for fmt in fmts:
            try:
                return datetime.strptime(ts, fmt)
            except Exception:
                continue
        # As a last resort, try dropping timezone suffix like '+0000'
        try:
            if ts.endswith("+0000"):
                return datetime.strptime(ts[:-5], "%Y-%m-%dT%H:%M:%S.%f")
        except Exception:
            pass
        return None

    def _ff_accept(self, created: str | None, updated: str | None) -> bool:
        if not self._ff_enabled or not self._ff_cutoff:
            return True
        probe = updated if self._ff_field == "updated" else created
        ts = self._parse_ts(probe)
        if not ts:
            return False  # drop if we cannot determine recency
        return ts > self._ff_cutoff

    @staticmethod
    def _expanded_user_mapping(user_data: dict[str, Any]) -> dict[str, int]:
        expanded: dict[str, int] = {}
        ambiguous: set[str] = set()
        for source_key, record in user_data.items():
            entry: dict[str, Any] = (
                record if isinstance(record, dict) else {"jira_key": source_key, "openproject_id": record}
            )
            op_id = entry.get("openproject_id")
            if op_id:
                aliases = (
                    entry.get(k) for k in ("jira_key", "j2o_user_key", "j2o_user_id", "jira_name", "jira_username")
                )
                for key in filter(None, aliases):
                    if key in expanded and expanded[key] != op_id:
                        ambiguous.add(key)
                    expanded[key] = op_id
        return {key: value for key, value in expanded.items() if key not in ambiguous}

    def _matching_work_logs(self, issue_key: str, work_logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Add issue_key to each work log for later processing
        filtered_logs = []
        for log in work_logs:
            if has_comment_audience(log):
                msg = "Cannot migrate audience-restricted work logs."
                raise ValueError(msg)
            log["issue_key"] = issue_key
            # Fast-forward filter
            try:
                if self._ff_accept(log.get("created"), log.get("updated")):
                    filtered_logs.append(log)
            except Exception:
                # On parse errors, conservatively drop
                continue
        return filtered_logs

    def _existing_worklog_keys(self) -> set[str]:
        """Read migrated Jira worklog keys from the OpenProject provenance field."""
        existing_keys: set[str] = set()
        worklog_cf_id: int | None = None
        try:
            cf = self.op_client.ensure_custom_field(
                name="J2O Origin Worklog Key",
                field_format="string",
                cf_type="TimeEntryCustomField",
            )
            if isinstance(cf, dict) and cf.get("id"):
                worklog_cf_id = int(cf["id"])
        except Exception as cf_err:
            self.logger.warning("Could not resolve TimeEntry worklog CF id for dedup: %s", cf_err)

        if worklog_cf_id:
            # Primary probe: query the CustomValue table directly —
            # matches *every* TimeEntry that already carries a Jira
            # worklog key, regardless of how many TimeEntries are in
            # the database. The earlier ``get_time_entries(limit=2000)``
            # only saw the first 2000 by id, missing recent provenance
            # and producing duplicates on every re-run (Bug C2).
            try:
                key_query = (
                    f"CustomValue.where(custom_field_id: {worklog_cf_id}, "
                    "customized_type: 'TimeEntry').where.not(value: [nil, '']).pluck(:value)"
                )
                rows = self.op_client.execute_json_query(key_query, timeout=60)
                if isinstance(rows, list):
                    existing_keys = {str(v) for v in rows if isinstance(v, str) and v}
            except Exception as probe_err:
                self.logger.debug("Direct CustomValue probe failed, falling back: %s", probe_err)
                existing_keys = set()

            # Fallback: derive worklog keys from the limited
            # ``get_time_entries`` snapshot via
            # ``_extract_worklog_keys_from_op_entries``. This won't see
            # entries past the 2000-row limit (so re-runs after a huge
            # backfill may still duplicate at the tail), but is better
            # than no dedup if the direct probe ever stops working.
            if not existing_keys:
                try:
                    recent = self.op_client.get_time_entries(limit=2000)
                    existing_keys = _extract_worklog_keys_from_op_entries(
                        recent,
                        worklog_cf_id,
                    )
                except Exception as fb_err:
                    self.logger.debug("Fallback worklog snapshot failed: %s", fb_err)
                    existing_keys = set()
        return existing_keys

    def _migrate_adaptive_chunks(
        self, entries_to_migrate: list[dict[str, Any]], batch_size: int, migration_summary: dict[str, Any]
    ) -> list[dict[str, Any]] | None:
        # Process in chunks to avoid timeout (batch_size entries per Rails execution)
        # Adaptive chunk sizing: increase if fast, decrease if slow
        chunk_size = batch_size
        total_entries = len(entries_to_migrate)

        processed_count = 0
        chunk_num = 0

        # Adaptive sizing configuration (timeout is 120s in batch_create_time_entries)
        batch_timeout = 120.0
        min_chunk_size = 100
        max_chunk_size = 800  # Capped at 800 - larger sizes risk timeout
        # Thresholds for adaptive sizing (fraction of timeout)
        fast_threshold = 0.25  # < 30s: increase chunk size by 1.5x
        slow_threshold = 0.50  # > 60s: decrease chunk size by 0.75x

        self.logger.info(
            "Using adaptive batch mode: initial chunk_size=%d, range=[%d-%d], entries=%d",
            chunk_size,
            min_chunk_size,
            max_chunk_size,
            total_entries,
        )

        chunk_start = 0
        while chunk_start < total_entries:
            chunk_end = min(chunk_start + chunk_size, total_entries)
            chunk = entries_to_migrate[chunk_start:chunk_end]
            chunk_num += 1
            remaining = total_entries - chunk_start
            est_chunks_left = (remaining + chunk_size - 1) // chunk_size

            try:
                self.logger.info(
                    "Processing chunk %d (%d entries, size=%d, ~%d chunks remaining)",
                    chunk_num,
                    len(chunk),
                    chunk_size,
                    est_chunks_left,
                )
                chunk_start_time = time.time()
                batch_result = self.op_client.batch_create_time_entries(chunk)
                chunk_elapsed = time.time() - chunk_start_time

                for receipt in batch_result.get("results", []):
                    self._confirm_worklog(receipt)
                created = int(batch_result.get("created", 0))
                failed = int(batch_result.get("failed", 0))
                migration_summary["skipped_entries"] += int(batch_result.get("reused", 0))
                migration_summary["successful_migrations"] += created
                migration_summary["failed_migrations"] += failed
                ids = [
                    r.get("id")
                    for r in batch_result.get("results", [])
                    if r.get("success") and not r.get("reused") and r.get("id")
                ]
                migration_summary["created_time_entry_ids"].extend(ids)
                processed_count += len(chunk)

                # Adaptive chunk sizing based on elapsed time
                old_chunk_size = chunk_size
                time_ratio = chunk_elapsed / batch_timeout
                if time_ratio < fast_threshold and chunk_size < max_chunk_size:
                    # Fast execution: increase chunk size by 1.5x (capped at max)
                    chunk_size = min(int(chunk_size * 1.5), max_chunk_size)
                elif time_ratio > slow_threshold and chunk_size > min_chunk_size:
                    # Slow execution: decrease chunk size by 0.75x (capped at min)
                    chunk_size = max(int(chunk_size * 0.75), min_chunk_size)

                size_change = ""
                if chunk_size != old_chunk_size:
                    size_change = f" [chunk_size: {old_chunk_size}→{chunk_size}]"

                self.logger.info(
                    "Chunk %d done: %d ok, %d fail in %.1fs (%.0f%% timeout) - %d/%d total%s",
                    chunk_num,
                    created,
                    failed,
                    chunk_elapsed,
                    time_ratio * 100,
                    processed_count,
                    total_entries,
                    size_change,
                )

                # Move to next chunk
                chunk_start = chunk_end

            except Exception as e:
                self.logger.warning("Batch chunk %d failed: %s - falling back to per-entry", chunk_num, e)
                migration_summary["errors"].append(f"Batch chunk {chunk_num} failed: {e}")

                # Process remaining entries via per-entry fallback
                return entries_to_migrate[chunk_start:]
        return None

    def _record_migration_totals(self, migration_summary: dict[str, Any], start_time: datetime) -> None:
        processing_time = (datetime.now(tz=UTC) - start_time).total_seconds()
        self.migration_results["successful_migrations"] = migration_summary["successful_migrations"]
        self.migration_results["failed_migrations"] = migration_summary["failed_migrations"]
        self.migration_results["skipped_entries"] = migration_summary["skipped_entries"]
        self.migration_results["tempo_fields_changed"] = migration_summary.get("tempo_fields_changed", 0)
        self.migration_results["processing_time_seconds"] += processing_time
        self.logger.success(
            "Migration completed: %d successful, %d failed in %.2fs",
            migration_summary["successful_migrations"],
            migration_summary["failed_migrations"],
            processing_time,
        )

    def _migrate_individual_entries(
        self,
        entries: list[dict[str, Any]],
        batch_size: int,
        existing_keys: set[str],
        summary: dict[str, Any],
        heartbeat_sec: int,
    ) -> None:
        try:
            concurrency = int(os.environ.get("J2O_TIME_ENTRY_CONCURRENCY", "8"))
        except ValueError:
            concurrency = 8
        step = max(1, batch_size)
        processed = 0
        last_heartbeat = time.time()
        for offset in range(0, len(entries), step):
            batch, duplicates = _filter_already_migrated_entries(entries[offset : offset + step], existing_keys)
            summary["skipped_entries"] += duplicates
            summary["skipped_details"].extend(
                {"entry": None, "reason": "duplicate_external_key"} for _ in range(duplicates)
            )
            for entry, outcome in self._batch_outcomes(batch, concurrency):
                parallel = concurrency > 1
                self._record_entry_outcome(summary, outcome, parallel=parallel, entry=entry)
                if parallel or outcome[0] != "skipped":
                    processed += 1
                    last_heartbeat = self._log_entry_progress(
                        summary, processed, len(entries), last_heartbeat, heartbeat_sec
                    )

    def _batch_outcomes(
        self, batch: list[dict[str, Any]], concurrency: int
    ) -> Iterator[tuple[dict[str, Any] | None, EntryOutcome]]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        if concurrency <= 1:
            for entry in batch:
                yield entry, self._create_time_entry(entry, parallel=False)
            return
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            pending = [executor.submit(self._create_time_entry, entry, parallel=True) for entry in batch]
            for future in as_completed(pending):
                try:
                    outcome = future.result()
                except Exception as exc:
                    outcome = ("failed", None, str(exc))
                yield None, outcome

    def _confirm_worklog(self, receipt: dict[str, Any]) -> None:
        changed = receipt.get("tempo_fields_changed")
        if receipt.get("success") is True and type(changed) is int and changed > 0:
            with self._worklog_receipts.lock:
                self._tempo_fields_changed += changed
        origin = receipt.get("verified_worklog_key")
        if isinstance(origin, str) and receipt.get("success") is True:
            issue, _, identifier = origin.partition(":")
            self._worklog_receipts.confirm(issue, identifier, receipt.get("id"))
            if receipt.get("tempo_attributes_verified") is True:
                with self._worklog_receipts.lock:
                    self._verified_attribute_origins.add(origin)
                    if receipt.get("tempo_attributes_written") is True:
                        self._written_attribute_origins.add(origin)

    def _create_time_entry(self, entry: dict[str, Any], *, parallel: bool) -> EntryOutcome:
        valid, reason = self._validate_time_entry_with_reason(entry)
        if not valid:
            return "skipped", None, reason
        try:
            response = self.op_client.create_time_entry(entry)
            if isinstance(response, dict) and response.get("id"):
                self._confirm_worklog(response)
                if response.get("reused"):
                    return "skipped", None, "verified_existing_worklog"
                identifier = response["id"]
                return "created", int(identifier) if parallel else identifier, None
        except Exception as exc:
            return "failed", None, str(exc)
        return "failed", None, None

    @staticmethod
    def _record_entry_outcome(
        summary: dict[str, Any], outcome: EntryOutcome, *, parallel: bool, entry: dict[str, Any] | None = None
    ) -> None:
        status, identifier, reason = outcome
        if reason and (parallel or status == "failed"):
            summary["errors"].append(reason)
        if status == "created":
            summary["successful_migrations"] += 1
            summary["created_time_entry_ids"].append(identifier)
        elif status == "skipped":
            summary["skipped_entries"] += 1
            summary["skipped_details"].append({"entry": entry, "reason": reason})
        else:
            summary["failed_migrations"] += 1

    def _log_entry_progress(
        self, summary: dict[str, Any], processed: int, total: int, last: float, interval: int
    ) -> float:
        now = time.time()
        if now - last < interval:
            return last
        self.logger.info(
            "Time entries: %d/%d processed (ok=%d, failed=%d, skipped=%d)",
            processed,
            total,
            summary["successful_migrations"],
            summary["failed_migrations"],
            summary["skipped_entries"],
        )
        return now

    def _load_fast_forward_cutoff(self) -> None:
        # Compute cutoff from existing OP entries if enabled
        if not self._ff_enabled:
            return
        try:
            # Gather recent entries and compute max created/updated
            recent = self.op_client.get_time_entries(limit=2000)
            best: datetime | None = None
            for te in recent:
                probe = te.get("updated_at") if self._ff_field == "updated" else te.get("created_at")
                ts = self._parse_ts(str(probe) if probe is not None else None)
                if ts and (best is None or ts > best):
                    best = ts
            self._ff_cutoff = best
            if best:
                self.logger.info("Fast-forward enabled: cutoff=%s field=%s", best.isoformat(), self._ff_field)
        except Exception as e:
            self.logger.warning("Failed to compute fast-forward cutoff: %s", e)
            self._ff_cutoff = None

    def _load_mappings(self) -> None:
        """Load existing mappings from migration data files."""
        try:
            # Load user mapping
            user_mapping_file = self.data_dir / "user_mapping.json"
            if user_mapping_file.exists():
                with user_mapping_file.open(encoding="utf-8") as f:
                    user_data = json.load(f)
                    self.user_mapping = self._expanded_user_mapping(user_data)
                self.logger.info(
                    "Loaded %d user mappings (expanded)",
                    len(self.user_mapping),
                )

            # Load work package mapping
            wp_mapping_file = self.data_dir / "work_package_mapping.json"
            if wp_mapping_file.exists():
                with wp_mapping_file.open(encoding="utf-8") as f:
                    wp_data = json.load(f)
                    self.work_package_mapping = {
                        entry.get("jira_key", ""): entry.get("openproject_id")
                        for entry in wp_data.values()
                        if entry.get("jira_key") and entry.get("openproject_id")
                    }
                self.logger.info(
                    "Loaded %d work package mappings",
                    len(self.work_package_mapping),
                )

            # Load activity mapping from OpenProject
            self._load_activity_mapping()

        except Exception as e:
            self.logger.warning("Failed to load some mappings: %s", e)
            if config.migration_config.get("stop_on_error", False):
                msg = f"Failed to load required mappings: {e}"
                raise MigrationError(msg) from e

    def _load_activity_mapping(self) -> None:
        """Load activity mapping from OpenProject."""
        try:
            activities = self.op_client.get_time_entry_activities()
            self.activity_mapping = {
                activity.get("name", "").lower(): activity["id"]
                for activity in activities
                if activity.get("name") and activity.get("id") is not None
            }

            # Set default activity ID (usually first one)
            if self.activity_mapping:
                self.default_activity_id = next(iter(self.activity_mapping.values()))
            else:
                self.default_activity_id = None

            self.logger.info(
                "Loaded %d activity mappings",
                len(self.activity_mapping),
            )

        except Exception as e:
            self.logger.warning("Failed to load activity mappings: %s", e)
            # Honor stop-on-error if configured to avoid silent partial migrations
            try:
                if config.migration_config.get("stop_on_error", False):
                    msg = f"Failed to load activity mappings: {e}"
                    raise MigrationError(msg) from e
            finally:
                self.activity_mapping = {}
                self.default_activity_id = None

    def _report_worklog_reads(self, *, finished: bool = False) -> None:
        if self.on_worklog_read is not None:
            self.on_worklog_read(len(self._worklog_receipts.inventory), len(self._worklog_receipts.scope), finished)

    def extract_jira_work_logs_for_issues(
        self,
        issue_keys: list[str],
        *,
        save_to_file: bool = True,
    ) -> dict[str, list[dict[str, Any]]]:
        """Extract work logs from Jira for a list of issues.

        Args:
            issue_keys: List of Jira issue keys to extract work logs for
            save_to_file: Whether to save extracted data to file

        Returns:
            Dictionary mapping issue keys to their work logs

        """
        self.logger.info(
            "Extracting work logs for %d Jira issues",
            len(issue_keys),
        )
        start_time = datetime.now(tz=UTC)

        self._worklog_receipts = ScopedReceipts(issue_keys)
        self._report_worklog_reads()
        self._combined_tempo = 0
        self._expected_attribute_origins.clear()
        self._verified_attribute_origins.clear()
        self._written_attribute_origins.clear()
        self._requested_issues = set(issue_keys)
        self._failed_worklog_issues.clear()
        extracted_logs = {}
        total_logs = 0

        for issue_key in issue_keys:
            try:
                level_id = getattr(self, "_level_ids", {}).get(issue_key)
                if level_id is None:
                    work_logs = self.jira_client.get_work_logs_for_issue(issue_key)
                else:
                    work_logs = self.jira_client.get_work_logs_for_issue(issue_key, level_id=level_id)

                if work_logs:
                    filtered_logs = self._matching_work_logs(issue_key, work_logs)
                    extracted_logs[issue_key] = filtered_logs
                    total_logs += len(filtered_logs)
                    self.logger.debug(
                        "Extracted %d work logs for %s",
                        len(filtered_logs),
                        issue_key,
                    )
                else:
                    self.logger.debug("No work logs found for %s", issue_key)

                if isinstance(work_logs, list):
                    self._worklog_receipts.observe(issue_key, [row.get("id") for row in work_logs])
                    self._report_worklog_reads()

            except Exception as e:
                self._failed_worklog_issues.add(issue_key)
                error_msg = f"Failed to extract work logs for {issue_key}: {e}"
                self.logger.exception(error_msg)
                self.migration_results["errors"].append(error_msg)
                continue

        self._report_worklog_reads(finished=True)
        self.extracted_work_logs = extracted_logs
        self.migration_results["jira_work_logs_extracted"] = total_logs
        self.migration_results["total_work_logs_found"] += total_logs

        # Save to file if requested
        if save_to_file:
            self._save_extracted_work_logs()

        processing_time = (datetime.now(tz=UTC) - start_time).total_seconds()
        self.logger.success(
            "Extracted %d work logs from %d issues in %.2fs",
            total_logs,
            len(extracted_logs),
            processing_time,
        )

        return extracted_logs

    def _tempo_allowed(self, row: dict[str, Any]) -> bool:
        issue_key = row.get("issue_key") or (row.get("issue") or {}).get("key")
        if issue_key in self._failed_worklog_issues or has_comment_audience(row):
            return False
        if self._requested_issues is None:
            return True
        jira_id = row.get("jira_worklog_id", row.get("jiraWorklogId"))
        return issue_key in self._requested_issues and str(jira_id) in self._worklog_receipts.inventory.get(
            issue_key, set()
        )

    @staticmethod
    def _verified_tempo_entry(row: dict[str, Any], canonical: dict[str, Any]) -> dict[str, Any]:
        # Tempo Server sends local times without a zone. Anchor the entry to the
        # independently read Jira worklog and reject any different note or worker.
        author = canonical.get("author") or {}
        fields = (
            (author.get("key"), (row.get("author") or {}).get("key")),
            (canonical.get("time_spent_seconds"), row.get("time_spent_seconds")),
        )
        if any(expected is not None and observed != expected for expected, observed in fields):
            msg = "Tempo and Jira disagree about the identity or duration of a work log."
            raise ValueError(msg)
        if (canonical.get("comment") or "") != (row.get("description", row.get("comment")) or ""):
            msg = "Tempo and Jira disagree about the work log comment."
            raise ValueError(msg)
        return {**row, "jira_started": canonical["started"], "jira_author_time_zone": author.get("time_zone")}

    def _selected_tempo_entries(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        jira_rows = {(issue, str(row["id"])): row for issue, logs in self.extracted_work_logs.items() for row in logs}
        selected = []
        for row in entries:
            issue = row.get("issue_key") or (row.get("issue") or {}).get("key")
            if not self._tempo_allowed(row):
                if issue in (self._requested_issues or set()) and has_values(row):
                    self._tempo_read_failed = True
                continue
            identifier = row.get("jira_worklog_id", row.get("jiraWorklogId"))
            canonical = jira_rows.get((issue, str(identifier)))
            if item := self._dated_tempo_entry(row, canonical):
                selected.append(item)
        return selected

    def _dated_tempo_entry(self, row: dict, canonical: dict | None) -> dict | None:
        clock = canonical or row
        if not self._ff_accept(clock.get("created"), clock.get("updated")):
            return None
        if canonical:
            row = self._verified_tempo_entry(row, canonical)
            return seal_values(row, self.jira_client.base_url) if has_values(row) else row
        if has_values(row):
            msg = "Cannot archive Tempo values without the verified Jira worklog."
            raise ValueError(msg)
        return row if self._requested_issues is None else None

    def _read_tempo_entries(
        self, project_keys: list[str] | None, date_from: str | None, date_to: str | None
    ) -> list[dict[str, Any]]:
        if self._requested_issues is not None and not (date_from and date_to):
            # Without dates Server returns a recent period. Pad the source days
            # for offsets between Jira timestamps and Tempo's local calendar.
            days = [
                date.fromisoformat(row["started"][:10]) for rows in self.extracted_work_logs.values() for row in rows
            ]
            if not days:
                return []
            date_from = date_from or (min(days) - timedelta(days=1)).isoformat()
            date_to = date_to or (max(days) + timedelta(days=1)).isoformat()
        return self.jira_client.get_tempo_time_entries(project_keys=project_keys, date_from=date_from, date_to=date_to)

    def extract_tempo_time_entries(
        self,
        project_keys: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        *,
        save_to_file: bool = True,
    ) -> list[dict[str, Any]]:
        """Extract Tempo time entries with enhanced metadata.

        Args:
            project_keys: List of project keys to extract entries for (None for all)
            date_from: Start date for extraction (YYYY-MM-DD format)
            date_to: End date for extraction (YYYY-MM-DD format)
            save_to_file: Whether to save extracted data to file

        Returns:
            List of Tempo time entry dictionaries

        """
        self.extracted_tempo_entries = []
        self._tempo_read_failed = False
        self.logger.info("Extracting Tempo time entries")
        start_time = datetime.now(tz=UTC)

        try:
            # Check if Tempo is available
            if not hasattr(self.jira_client, "get_tempo_time_entries"):
                self.logger.warning(
                    "Tempo integration not available - skipping Tempo extraction",
                )
                return []

            tempo_entries = self._read_tempo_entries(project_keys, date_from, date_to)

            result_entries: list[dict[str, Any]] = []
            if tempo_entries:
                filtered = self._selected_tempo_entries(tempo_entries)
                self._expected_attribute_origins = {
                    f"{row['issue_key']}:{row['jira_worklog_id']}" for row in filtered if row.get("tempo_archive")
                }
                self.extracted_tempo_entries = filtered
                self.migration_results["tempo_entries_extracted"] = len(filtered)
                self.migration_results["total_work_logs_found"] += len(filtered)
                result_entries = filtered

                # Save to file if requested
                if save_to_file:
                    self._save_extracted_tempo_entries()

                processing_time = (datetime.now(tz=UTC) - start_time).total_seconds()
                self.logger.success(
                    "Extracted %d Tempo entries in %.2fs",
                    len(tempo_entries),
                    processing_time,
                )
            else:
                self.logger.info("No Tempo time entries found")

            return result_entries

        except Exception as e:
            self._tempo_read_failed = True
            error_msg = f"Failed to extract Tempo time entries: {e}"
            self.logger.exception(error_msg)
            self.migration_results["errors"].append(error_msg)
            return []

    def _attach_tempo_archives(self, transformed: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach protected values to the same canonical Jira entry, including on backfill."""
        self._combined_tempo = 0
        remaining = []
        entries: dict[str, list[dict]] = {}
        for entry in transformed:
            key = entry.get("_meta", {}).get("jira_worklog_key")
            if key:
                entries.setdefault(key, []).append(entry)
        for row in self.extracted_tempo_entries:
            origin = f"{row.get('issue_key')}:{row.get('jira_worklog_id', row.get('jiraWorklogId'))}"
            matches = entries.get(origin, [])
            archive = row.get("tempo_archive")
            if archive:
                if len(matches) != 1 or "tempo_archive" in matches[0]["_meta"]:
                    msg = "Tempo attributes have no unique, mapped Jira time entry."
                    raise ValueError(msg)
                matches[0]["_meta"]["tempo_archive"] = archive
            elif not (len(matches) == 1 and row.get("jira_started")):
                remaining.append(row)
                continue
            # The Tempo row is consumed here: its billing values go onto the Jira entry (#490).
            matches[0]["_meta"].update(TimeEntryTransformer.tempo_billing(row))
            self._combined_tempo += 1
            self.migration_results["successful_transformations"] += 1
        return remaining

    def transform_all_time_entries(self) -> list[dict[str, Any]]:
        """Transform all extracted work logs and Tempo entries to OpenProject format.

        Returns:
            List of transformed time entries ready for migration

        """
        self.logger.info("Transforming extracted time entries to OpenProject format")
        start_time = datetime.now(tz=UTC)

        # Update transformer with current mappings
        self.transformer = TimeEntryTransformer(
            user_mapping=self.user_mapping,
            work_package_mapping=self.work_package_mapping,
            activity_mapping=self.activity_mapping,
            default_activity_id=getattr(self, "default_activity_id", None),
        )

        transformed_entries = []

        # Transform Jira work logs
        if self.extracted_work_logs:
            jira_work_logs = []
            for work_logs in self.extracted_work_logs.values():
                jira_work_logs.extend(work_logs)

            if jira_work_logs:
                self.logger.info(
                    "Transforming %d Jira work logs",
                    len(jira_work_logs),
                )
                try:
                    jira_transformed = self.transformer.batch_transform_work_logs(
                        jira_work_logs,
                        source_type="jira",
                    )
                    transformed_entries.extend(jira_transformed)
                    self.migration_results["successful_transformations"] += len(
                        jira_transformed,
                    )
                    self.migration_results["unmappable_entries"] += self.transformer.last_unmappable_count

                except Exception as e:
                    error_msg = f"Failed to transform Jira work logs: {e}"
                    self.logger.exception(error_msg)
                    self.migration_results["errors"].append(error_msg)

        # Transform Tempo time entries
        if self.extracted_tempo_entries:
            self.logger.info(
                "Transforming %d Tempo entries",
                len(self.extracted_tempo_entries),
            )
            try:
                tempo_transformed = self.transformer.batch_transform_work_logs(
                    self._attach_tempo_archives(transformed_entries),
                    source_type="tempo",
                )
                transformed_entries.extend(tempo_transformed)
                self.migration_results["successful_transformations"] += len(
                    tempo_transformed,
                )
                self.migration_results["unmappable_entries"] += self.transformer.last_unmappable_count

            except Exception as e:
                self._tempo_read_failed = True
                error_msg = f"Failed to transform Tempo entries: {e}"
                self.logger.exception(error_msg)
                self.migration_results["errors"].append(error_msg)

        for entry in transformed_entries:
            meta = entry.setdefault("_meta", {})
            issue = str(meta.get("jira_issue_key", ""))
            if project := self._target_projects.get(issue, self.project_mapping.get(issue.rpartition("-")[0])):
                meta["target_project_id"] = project
        self.transformed_time_entries = transformed_entries

        # Calculate failed transformations
        total_extracted = (
            self.migration_results["jira_work_logs_extracted"] + self.migration_results["tempo_entries_extracted"]
        )
        self.migration_results["failed_transformations"] = (
            total_extracted - self.migration_results["successful_transformations"]
        )

        processing_time = (datetime.now(tz=UTC) - start_time).total_seconds()
        self.logger.success(
            "Transformed %d time entries in %.2fs",
            len(transformed_entries),
            processing_time,
        )

        return transformed_entries

    def migrate_time_entries_to_openproject(
        self,
        time_entries: list[dict[str, Any]] | None = None,
        batch_size: int = 200,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Migrate time entries to OpenProject.

        Args:
            time_entries: Time entries to migrate (uses transformed_time_entries if None)
            batch_size: Number of entries to process in each batch
            dry_run: If True, don't actually create entries in OpenProject

        Returns:
            Migration results summary

        """
        entries_to_migrate = time_entries or self.transformed_time_entries
        if not entries_to_migrate:
            self.logger.warning("No time entries to migrate")
            return {}

        self.logger.info(
            "Migrating %d time entries to OpenProject",
            len(entries_to_migrate),
        )
        start_time = datetime.now(tz=UTC)

        migration_summary: dict[str, Any] = {
            "total_entries": len(entries_to_migrate),
            "successful_migrations": 0,
            "failed_migrations": 0,
            "skipped_entries": 0,
            "created_time_entry_ids": [],
            "errors": [],
            "warnings": [],
            "skipped_details": [],
        }
        self._tempo_fields_changed = 0

        # Build set of existing external keys to enforce idempotency.
        # The bulk-create script writes provenance to the canonical CF
        # ``J2O Origin Worklog Key`` (matches ``ensure_origin_custom_fields``).
        # OP's serialized ``custom_field_values`` shape carries
        # ``custom_field_id`` but NOT ``name``, so we resolve the CF id
        # once and match by id.
        existing_keys = self._existing_worklog_keys() if dry_run else set()

        # Apply dedup filter BEFORE the batch path takes over. Previously
        # only the per-entry fallback applied this filter, so re-runs in
        # batch mode (the default) duplicated every entry.
        if existing_keys:
            entries_to_migrate, dedup_skipped = _filter_already_migrated_entries(
                entries_to_migrate,
                existing_keys,
            )
            if dedup_skipped:
                self.logger.info(
                    "Skipping %d already-migrated time entries (provenance match)",
                    dedup_skipped,
                )
                migration_summary["skipped_entries"] += dedup_skipped

        if dry_run:
            self.logger.warning("DRY RUN mode - no time entries will be created")
            migration_summary["successful_migrations"] = len(entries_to_migrate)
            return migration_summary

        # Heartbeat configuration (INFO-level progress without DEBUG noise)
        try:
            heartbeat_sec = int(os.environ.get("J2O_TIME_ENTRY_HEARTBEAT_SEC", "30"))
        except Exception:
            heartbeat_sec = 30

        # Prefer batch file-based creation for stability and speed (disabled in unit-test mode)
        use_batch = bool(config.migration_config.get("enable_time_entry_batch", True))
        if config.migration_config.get("unit_test_mode", True):
            use_batch = False
        if use_batch:
            remaining = self._migrate_adaptive_chunks(entries_to_migrate, batch_size, migration_summary)
            if remaining is None:
                migration_summary["tempo_fields_changed"] = self._tempo_fields_changed
                self._record_migration_totals(migration_summary, start_time)
                return migration_summary
            entries_to_migrate = remaining

        self._migrate_individual_entries(
            entries_to_migrate, batch_size, existing_keys, migration_summary, heartbeat_sec
        )
        migration_summary["tempo_fields_changed"] = self._tempo_fields_changed
        self._record_migration_totals(migration_summary, start_time)
        return migration_summary

    def _validate_time_entry_with_reason(self, entry: dict[str, Any]) -> tuple[bool, str]:
        embedded = entry.get("_embedded", {})
        if not embedded.get("workPackage") or not embedded.get("user"):
            self.logger.warning("Skipping entry missing workPackage or user embedding")
            return False, "missing_embedding"
        hours_value = entry.get("hours")
        if (
            not isinstance(hours_value, (int, float))
            or hours_value is None
            or hours_value <= 0
            or entry.get("spentOn") is None
        ):
            self.logger.warning("Skipping entry missing hours or spentOn")
            return False, "invalid_hours_or_date"
        return True, "ok"

    def _tempo_attribute_comparisons(self, worklog_counts: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
        """Publish counts only where Tempo covered the entire selected Jira worklog inventory."""
        if self._tempo_read_failed or not hasattr(self.jira_client, "get_tempo_time_entries"):
            return {}
        observations: dict[str, Counter[str]] = defaultdict(Counter)
        for row in self.extracted_tempo_entries:
            key = row.get("issue_key") or (row.get("issue") or {}).get("key")
            worklog = row.get("jira_worklog_id", row.get("jiraWorklogId"))
            if key and worklog is not None:
                observations[key][str(worklog)] += 1
        incomplete = {
            key.rpartition("-")[0]
            for key, ids in self._worklog_receipts.inventory.items()
            if observations[key] != Counter(ids)
        }
        expected = Counter(origin.partition(":")[0].rpartition("-")[0] for origin in self._expected_attribute_origins)
        verified = Counter(origin.partition(":")[0].rpartition("-")[0] for origin in self._verified_attribute_origins)
        return {
            project: {"source": expected[project], "target": verified[project]}
            if "source" in counts and project not in incomplete
            else {}
            for project, counts in worklog_counts.items()
        }

    def migrate_time_entries_for_issues(
        self,
        migrated_issues: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Migrate time entries for a list of migrated work packages.

        This is the main entry point called by the migration workflow.

        Args:
            migrated_issues: List of dictionaries with jira_key, work_package_id, project_id

        Returns:
            Dictionary with migration results

        """
        self.logger.info(
            "Starting time entry migration for %d work packages",
            len(migrated_issues),
        )
        overall_start_time = datetime.now(tz=UTC)

        try:
            # Extract issue keys for processing
            issue_keys = [issue["jira_key"] for issue in migrated_issues]

            self._target_projects = {r["jira_key"]: r["project_id"] for r in migrated_issues if r.get("project_id")}
            self._level_ids = {r["jira_key"]: r["level_id"] for r in migrated_issues if r.get("level_id")}
            # Update work package mapping from migrated issues
            for issue in migrated_issues:
                if issue.get("jira_key") and issue.get("work_package_id"):
                    self.work_package_mapping[issue["jira_key"]] = issue["work_package_id"]

            # Ensure required project modules are enabled (Time and costs)
            try:
                project_ids: set[int] = set()
                for issue in migrated_issues:
                    pid = issue.get("project_id")
                    if isinstance(pid, int):
                        project_ids.add(pid)
                # OpenProject module for Time and costs is 'costs'
                for pid in sorted(project_ids):
                    _ = self.op_client.enable_project_modules(pid, ["costs"])  # fire-and-forget
            except Exception:
                # Non-fatal; continue with migration
                pass

            # Run complete migration process
            batch_env = int(os.environ.get("J2O_TIME_ENTRY_BATCH_SIZE", "200"))
            _ = self.run_complete_migration(
                issue_keys=issue_keys,
                include_tempo=True,
                batch_size=batch_env,
                dry_run=False,
            )

            # Compose high-level stats for component gating & reporting
            jira_discovered = self.migration_results.get("jira_work_logs_extracted", 0)
            tempo_discovered = self.migration_results.get("tempo_entries_extracted", 0)
            migrated_count = self.migration_results.get("successful_migrations", 0)
            failed_count = self.migration_results.get("failed_migrations", 0)
            failed_count += max(
                0,
                self.migration_results.get("failed_transformations", 0)
                - self.migration_results.get("unmappable_entries", 0),
            )

            unmappable_count = self.migration_results.get("unmappable_entries", 0)
            status = "success"
            missing_attributes = self._expected_attribute_origins - self._verified_attribute_origins
            if failed_count or self._failed_worklog_issues or self._tempo_read_failed or missing_attributes:
                status = "partial_success" if migrated_count else "failed"
            worklog_counts = self._worklog_receipts.counts()
            return {
                "status": status,
                "comparison_by_project": worklog_counts,
                "tempo_attributes_by_project": self._tempo_attribute_comparisons(worklog_counts),
                "jira_work_logs": {
                    "discovered": jira_discovered,
                    "unreadable_issues": len(self._failed_worklog_issues),
                },
                "tempo_time_entries": {
                    "discovered": tempo_discovered,
                    "read_failed": self._tempo_read_failed,
                    "shared_jira_worklogs": self._combined_tempo,
                    "attributes_expected": len(self._expected_attribute_origins),
                    "attributes_verified": len(self._verified_attribute_origins),
                    "attributes_written": len(self._written_attribute_origins),
                },
                "total_time_entries": {
                    "migrated": migrated_count,
                    "failed": failed_count,
                },
                "unmappable": unmappable_count,
                "skipped": self.migration_results.get("skipped_entries", 0),
                "time": (datetime.now(tz=UTC) - overall_start_time).total_seconds(),
            }

        except Exception:
            self.logger.exception("Time entry migration failed")
            return {
                "status": "failed",
                "error": "exception",
            }

    def run_complete_migration(
        self,
        issue_keys: list[str],
        *,
        include_tempo: bool = True,
        batch_size: int = 50,
        dry_run: bool = False,
    ) -> TimeEntryMigrationResult:
        """Run the complete time entry migration process.

        Args:
            issue_keys: List of Jira issue keys to migrate time entries for
            include_tempo: Whether to include Tempo time entries
            batch_size: Batch size for migration
            dry_run: If True, don't actually create entries in OpenProject

        Returns:
            Complete migration results

        """
        self.logger.info("Starting complete time entry migration")
        overall_start_time = datetime.now(tz=UTC)

        try:
            # Step 1: Extract Jira work logs (delta awareness to be refined per-issue later)
            # Configure fast-forward once per run
            try:
                self._ff_enabled = os.environ.get("J2O_TIME_ENTRY_FAST_FORWARD", "0").lower() in ("1", "true", "yes")
                self._ff_field = (
                    os.environ.get("J2O_TIME_ENTRY_FF_FIELD", "updated").lower() in ("created", "updated")
                    and os.environ.get("J2O_TIME_ENTRY_FF_FIELD", "updated").lower()
                ) or "updated"
            except Exception:
                self._ff_enabled = False
                self._ff_field = "updated"

            self._load_fast_forward_cutoff()

            self.extract_jira_work_logs_for_issues(issue_keys)

            # Read Tempo only within the requested Jira project scopes.
            if include_tempo:
                self.extract_tempo_time_entries(project_keys=sorted({key.rsplit("-", 1)[0] for key in issue_keys}))

            # Step 3: Transform all entries
            self.transform_all_time_entries()

            # Step 4: Migrate to OpenProject
            self.migrate_time_entries_to_openproject(
                batch_size=batch_size,
                dry_run=dry_run,
            )

            # Calculate total processing time
            total_time = (datetime.now(tz=UTC) - overall_start_time).total_seconds()
            self.migration_results["processing_time_seconds"] = total_time

            # Generate summary report
            self._generate_migration_report()

            self.logger.success(
                f"Complete time entry migration finished in {total_time:.2f}s. "
                f"Extracted: {self.migration_results['total_work_logs_found']}, "
                f"Transformed: {self.migration_results['successful_transformations']}, "
                f"Migrated: {self.migration_results['successful_migrations']}",
            )

        except Exception as e:
            error_msg = f"Complete migration failed: {e}"
            self.logger.exception(error_msg)
            self.migration_results["errors"].append(error_msg)

        return self.migration_results

    # == Helpers ==
    def _validate_time_entry(self, entry: dict[str, Any]) -> bool:
        """Validate required fields for a time entry."""
        embedded = entry.get("_embedded", {})
        if not embedded.get("workPackage") or not embedded.get("user"):
            self.logger.warning("Skipping entry missing workPackage or user embedding")
            return False
        hours_value = entry.get("hours")
        if (
            not isinstance(hours_value, (int, float))
            or hours_value is None
            or hours_value <= 0
            or entry.get("spentOn") is None
        ):
            self.logger.warning("Skipping entry missing hours or spentOn")
            return False
        return True

    def _save_extracted_work_logs(self) -> None:
        try:
            path = self.data_dir / "jira_work_logs.json"
            with open(str(path), "w", encoding="utf-8") as f:
                json.dump(self.extracted_work_logs, f, indent=2)
        except (OSError, TypeError, ValueError) as e:
            self.logger.warning("Failed to save Jira work logs: %s", e)

    def _save_extracted_tempo_entries(self) -> None:
        try:
            path = self.data_dir / "tempo_time_entries.json"
            write_issue_snapshot(self.extracted_tempo_entries, path)
        except (OSError, TypeError, ValueError) as e:
            self.logger.warning("Failed to save Tempo time entries: %s", e)

    def _generate_migration_report(self) -> None:
        """Generate a comprehensive migration report."""
        try:
            report = {
                "migration_summary": self.migration_results,
                "extraction_details": {
                    "jira_work_logs_by_issue": {issue: len(logs) for issue, logs in self.extracted_work_logs.items()},
                    "tempo_entries_total": len(self.extracted_tempo_entries),
                },
                "mapping_statistics": {
                    "user_mappings": len(self.user_mapping),
                    "work_package_mappings": len(self.work_package_mapping),
                    "activity_mappings": len(self.activity_mapping),
                },
                "transformation_details": {
                    "total_transformed": len(self.transformed_time_entries),
                    "jira_entries": len(
                        [e for e in self.transformed_time_entries if e.get("_meta", {}).get("jira_work_log_id")],
                    ),
                    "tempo_entries": len(
                        [e for e in self.transformed_time_entries if e.get("_meta", {}).get("tempo_worklog_id")],
                    ),
                },
                "generated_at": datetime.now(tz=UTC).isoformat(),
            }

            report_file = self.data_dir / "time_entry_migration_report.json"
            with open(str(report_file), "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2, ensure_ascii=False)

            self.logger.info("Generated migration report: %s", report_file)

        except (OSError, TypeError, ValueError) as e:
            self.logger.warning("Failed to generate migration report: %s", e)

    def get_migration_summary(self) -> dict[str, Any]:
        """Get a summary of the migration results.

        Returns:
            Dictionary with migration summary statistics

        """
        return {
            "total_work_logs_found": self.migration_results["total_work_logs_found"],
            "successful_transformations": self.migration_results["successful_transformations"],
            "successful_migrations": self.migration_results["successful_migrations"],
            "failed_migrations": self.migration_results["failed_migrations"],
            "tempo_fields_changed": self.migration_results.get("tempo_fields_changed", 0),
            "error_count": len(self.migration_results["errors"]),
            "warning_count": len(self.migration_results["warnings"]),
            "processing_time_seconds": self.migration_results["processing_time_seconds"],
            "success_rate": (
                self.migration_results["successful_migrations"]
                / max(self.migration_results["total_work_logs_found"], 1)
                * 100
            ),
        }
