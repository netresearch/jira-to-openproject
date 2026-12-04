#!/usr/bin/env python3
# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""User migration module for Jira to OpenProject migration.

Handles the migration of users and their accounts from Jira to OpenProject.

Phase 7i notes
--------------
This migration is the **canonical write side of the** ``user_mapping``
**namespace**. Every other migration in the suite consumes
``user_mapping`` (via ``config.mappings.get_mapping("user")``) and
probes it through the canonical
``account_id -> name -> key -> email_address -> display_name`` order
(see ``work_package_skeleton_migration._map_user``,
``work_package_content_migration._resolve_jira_user_id``,
``attachment_provenance_migration._author_identifiers``,
``category_defaults_migration._resolve_user_id`` and
``watcher_migration``). The on-disk storage shape -- a ``dict[str, dict]``
keyed by Jira user key with the documented payload (``jira_key``,
``jira_name``, ``jira_email``, ``jira_display_name``, ``openproject_id``,
``openproject_login``, ``openproject_email``, ``matched_by``,
``j2o_origin_system``, ``j2o_user_id``, ``j2o_user_key``,
``j2o_external_url``, ``time_zone``, ``locale``, ``avatar_url``) -- is
a contract with all of those readers and is **deliberately preserved
unchanged** here.

What Phase 7i does change is the **boundary parse** of incoming Jira
user payloads in :meth:`_build_user_origin_metadata`. The raw camelCase
Jira REST shape is now validated through :class:`JiraUser.from_dict`
(populate_by_name + alias handling for ``accountId`` / ``displayName`` /
``emailAddress`` / ``timeZone`` / ``avatarUrls``) and the typed fields
drive the metadata derivation. The original dict fallbacks for
non-canonical key variants -- lowercase ``timezone`` and capitalised
``Locale`` -- are kept side-by-side, because :class:`JiraUser` only
recognises the canonical Jira aliases and we want to preserve observable
behaviour for unusual upstream sources. The
:meth:`_ensure_jira_user_details` enrichment still mutates the passed-in
dict in place so cached entries pick up ``accountId`` / ``timeZone`` /
``locale`` / ``avatarUrls`` from a follow-up ``GET /user`` round-trip.

This migration carries no ``wp_map`` ladder hits (it does not consume
the work_package mapping at all), so the
:class:`WorkPackageMappingEntry.from_legacy` / bare-int-skip pattern
from earlier Phase 7 batches does not apply.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import uuid
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote

from pydantic import ValidationError

from src import config
from src.application.components.base_migration import BaseMigration, register_entity_types
from src.display import ProgressTracker
from src.domain import provenance_fields
from src.infrastructure.jira.jira_client import JiraClient
from src.infrastructure.openproject.container_staging import private_container_directory
from src.infrastructure.openproject.openproject_client import OpenProjectClient, escape_ruby_single_quoted
from src.models import ComponentResult, JiraUser, MigrationError

_JIRA_USERS_FILE = "jira_users.json"
_OP_USERS_FILE = "op_users.json"


def _printable_name(value: str, fallback: str) -> str:
    import re

    printable = "".join(char for char in value if char.isprintable()).strip() or fallback
    return re.sub(r"[^\w\s\-']", "", printable).strip() or fallback


def _find_mapped_user(entry: dict, lookup: Any) -> dict | None:
    for probe in (entry.get("jira_name"), entry.get("jira_email")):
        if not probe:
            continue
        try:
            user = lookup(probe)
        except Exception:
            continue
        if isinstance(user, dict) and user.get("id"):
            return user
    return None


class _UserIndex:
    """OpenProject users by ID, exact login and mail, following the rules of ``get_user``."""

    def __init__(self, users: list) -> None:
        self.by_id: dict[int, dict] = {}
        self.by_login: dict[str, dict] = {}
        self.by_mail: dict[str, dict] = {}
        for user in users:
            if isinstance(user, dict):
                self._add(user)

    def _add(self, user: dict) -> None:
        if str(user.get("id", "")).isdigit():
            self.by_id.setdefault(int(user["id"]), user)
        if isinstance(user.get("login"), str):
            self.by_login.setdefault(user["login"], user)
        mail = user.get("mail") or user.get("email")
        if isinstance(mail, str):
            self.by_mail.setdefault(mail.lower(), user)

    def find(self, probe: Any) -> dict | None:
        """Digits are an ID, a value with ``@`` a mail address (case-insensitive), else an exact login."""
        value = probe.strip() if isinstance(probe, str) else probe
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            return self.by_id.get(int(value))
        if not isinstance(value, str) or not value:
            return None
        return self.by_mail.get(value.lower()) if "@" in value else self.by_login.get(value)


def _op_user_lookup(op_client: Any, logger: Any) -> Any:
    """Look users up the way ``get_user`` does, from one read of every OpenProject user.

    ``get_user`` answers a miss with a Rails query, and a first run misses for every Jira
    user: about two queries per user. If the list cannot be read, each probe falls back to
    ``get_user``.
    """
    try:
        users = op_client.get_users(refresh=True)
    except Exception as exc:
        logger.debug("Reading all OpenProject users failed, looking users up one by one: %s", exc)
        users = None
    return _UserIndex(users).find if isinstance(users, list) else op_client.get_user


def _backfill_unmapped_users_from_op(
    user_mapping: dict[str, dict[str, Any]],
    op_client: Any,
    logger: Any,
) -> int:
    """Reconcile ``matched_by="none"`` mapping entries with live OP users.

    The initial probe in ``create_user_mapping`` can leave entries with
    ``matched_by="none"`` and ``openproject_id: None`` even when the user
    actually exists in OP (custom-field provenance not populated, login
    case mismatch, the disk file came from a partial earlier run, etc.).
    Walk those entries and try a final ``op_client.get_user(login)`` /
    ``...(email)`` lookup; back-fill the mapping when found.

    Returns the count of mappings updated.
    """
    n = 0
    pending = [
        entry
        for entry in user_mapping.values()
        if isinstance(entry, dict) and not entry.get("openproject_id") and entry.get("matched_by") == "none"
    ]
    lookup = _op_user_lookup(op_client, logger) if pending else None
    for entry in pending:
        existing = _find_mapped_user(entry, lookup)
        if not existing:
            continue
        entry["openproject_id"] = int(existing["id"])
        if existing.get("login"):
            entry["openproject_login"] = existing.get("login")
        if existing.get("mail") or existing.get("email"):
            entry["openproject_email"] = existing.get("mail") or existing.get("email")
        entry["matched_by"] = "backfill_op_lookup"
        n += 1
    if n:
        logger.info("Backfilled %d previously-unmapped users from OP lookup", n)
    return n


def _apply_created_user_ids_to_mapping(
    batch: list[dict[str, Any]],
    meta: list[dict[str, Any]],
    created_list: list[dict[str, Any]],
) -> int:
    """Write fresh-created OP user ids back to their mapping entries.

    ``bulk_create_records("User", ...)`` returns ``[{index: N, id: OP_ID}]``
    for each successfully-created user. The caller knows ``batch[N]`` is
    the corresponding mapping entry and ``meta[N]`` carries login/mail.
    Without this back-fill, downstream WP migration's ``_map_user`` treats
    the mapping entry as un-mapped (``openproject_id is None``) and
    silently drops the assignee for every WP authored by that user.

    Returns the count of mappings updated.
    """
    n = 0
    for item in created_list:
        idx = item.get("index")
        if not isinstance(idx, int) or not (0 <= idx < len(batch)) or not (0 <= idx < len(meta)):
            continue
        new_op_id = item.get("id")
        if not new_op_id:
            continue
        target = batch[idx]
        # Don't trample an existing mapping (e.g. from duplicate resolution
        # earlier in the same run) — that one was deliberate.
        if target.get("openproject_id"):
            continue
        target["openproject_id"] = int(new_op_id)
        target["openproject_login"] = meta[idx].get("login")
        target["openproject_email"] = meta[idx].get("mail")
        target["matched_by"] = "created"
        n += 1
    return n


def _is_inactive(jira_user: dict | None) -> bool:
    """Only an explicit ``active: false`` proves a Jira account inactive."""
    return jira_user is not None and jira_user.get("active") is False


@register_entity_types("users", "user_accounts")
class UserMigration(BaseMigration):
    """Handles the migration of users from Jira to OpenProject.

    Since both systems use LDAP/AD for authentication, the focus is on:
    1. Identifying the users in Jira
    2. Ensuring they exist in OpenProject (via LDAP sync)
    3. Creating a mapping between Jira and OpenProject user IDs for later use
    """

    def __init__(
        self,
        jira_client: JiraClient | None = None,
        op_client: OpenProjectClient | None = None,
    ) -> None:
        """Initialize the user migration tools.

        Args:
            jira_client: Initialized Jira client instance
            op_client: Initialized OpenProject client instance

        """
        # Initialize base migration with client dependencies
        super().__init__(
            jira_client=jira_client,
            op_client=op_client,
        )

        # Data storage
        self.jira_users: list[dict[str, Any]] = []
        self.op_users: list[dict[str, Any]] = []
        self.user_mapping: dict[str, Any] = {}

        # Setup file paths
        self.jira_users_file = self.data_dir / _JIRA_USERS_FILE
        self.op_users_file = self.data_dir / _OP_USERS_FILE
        self.user_mapping_file = self.data_dir / "user_mapping.json"

        # Logging
        self.logger.debug("UserMigration initialized with data dir: %s", self.data_dir)

        # Load existing data if available
        self.jira_users = self._load_from_json(Path(_JIRA_USERS_FILE)) or []
        self.op_users = self._load_from_json(Path(_OP_USERS_FILE)) or []

        self.user_mapping = config.mappings.get_mapping("user") or {}

        # If mapping is empty but OP might have provenance data, try to restore
        if not self.user_mapping:
            self.logger.info(
                "User mapping is empty - will attempt restoration from OP on first use",
            )

        # Caches for provenance helpers
        self._origin_cf_id_map: dict[str, int] | None = None
        self._origin_system_label_cache: str | None = None
        self._jira_base_url_cache: str | None = None
        self._jira_user_index: dict[str, dict[str, Any]] | None = None
        self._supported_languages: set[str] | None = None
        self.avatar_cache_file = self.data_dir / "user_avatar_cache.json"
        self._avatar_cache: dict[str, Any] = self._load_from_json(self.avatar_cache_file) or {}

    def extract_jira_users(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Extract users from Jira.

        Returns:
            List of Jira users

        Raises:
            MigrationError: If users cannot be extracted from Jira

        """
        # Whether we hit the directory or used the cache, ALWAYS
        # also run discovery against the issues cache. The previous
        # arrangement skipped discovery on cache-hit, which made
        # this fix inert on every re-run (the common case in
        # production migrations) — caught by the Copilot review of
        # PR #196.
        if self.jira_users and not force:
            self.logger.info("Using cached Jira users (%s entries)", len(self.jira_users))
        else:
            self.logger.info("Extracting users from Jira...")
            self.jira_users = self.jira_client.get_users()
            if not self.jira_users:
                msg = "Failed to extract users from Jira"
                raise MigrationError(msg)
            self.logger.info("Extracted %s users from Jira", len(self.jira_users))

        # Augment with users discovered from cached issues
        # (watchers, assignees, reporters, comment authors). Per
        # the live TEST audit (2026-05-06) and PR #195, the
        # directory ``get_users()`` call systematically misses
        # inactive / disabled / never-logged-in accounts that
        # nonetheless appear as watchers — driving the 93% watcher
        # loss class. Discovered users get mapped + provisioned
        # BEFORE watcher_migration tries to resolve them.
        discovered = self._discover_users_from_cached_issues()
        self._merge_discovered_users(discovered)

        self._save_to_json(self.jira_users, Path(_JIRA_USERS_FILE))

        return self.jira_users

    @staticmethod
    def _stable_user_id(raw: dict[str, Any]) -> str:
        """Lowercase ``accountId`` or ``name`` — whichever is present.

        Note the camelCase keys: this consumes raw Jira-shaped dicts
        as they come back from ``get_users()`` and the issue cache,
        not the ``snake_case`` ``JiraUser`` model. Used as a dedup
        key when merging discovered users into ``self.jira_users``.
        Mirrors the probe order of
        :meth:`watcher_migration._resolve_user_id` so two callers
        agree on which identity is "the same user".
        """
        for key in ("accountId", "name"):
            value = raw.get(key)
            if isinstance(value, str) and value:
                return value.lower()
        return ""

    def _discover_users_from_cached_issues(self) -> list[dict[str, Any]]:
        """Harvest user identities from the cached Jira issues file.

        For each issue in ``data_dir / 'jira_issues_cache.json'``,
        collect raw user dicts from:

        - ``fields.watches.watchers[*]``
        - ``fields.assignee``
        - ``fields.reporter``
        - ``fields.comment.comments[*].author``

        Returns deduped list (by lowercase ``accountId`` or ``name``)
        of raw dicts. Discovery is best-effort — on cache-read failure
        it returns an empty list (the directory pass remains the
        fallback).
        """
        import json as _json

        cache_file = self.data_dir / "jira_issues_cache.json"
        if not cache_file.exists():
            return []
        try:
            with open(cache_file, encoding="utf-8") as f:
                issues = _json.load(f)
        except (OSError, _json.JSONDecodeError) as exc:
            # Narrow to realistic failure modes — a refactor bug
            # (e.g. accidental ``getattr`` typo) should crash loud
            # instead of being silently classified as "could not
            # read cache".
            self.logger.warning(
                "Could not read jira_issues_cache.json for user discovery: %s",
                exc,
            )
            return []

        if not isinstance(issues, dict):
            self.logger.warning(
                "jira_issues_cache.json is not a dict at the top level — skipping user discovery",
            )
            return []

        discovered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        # Track user dicts that had neither ``accountId`` nor
        # ``name`` — they're silently unmappable by
        # ``watcher_migration._resolve_user_id`` too (the probe
        # ladder starts with those two fields), so dropping is
        # correct, but the COUNT must be visible so a future audit
        # can quantify the residual loss.
        dropped_no_identity = 0

        def _add(raw: Any) -> None:
            nonlocal dropped_no_identity
            if not isinstance(raw, dict):
                return
            stable = self._stable_user_id(raw)
            if not stable:
                dropped_no_identity += 1
                return
            if stable in seen_ids:
                return
            seen_ids.add(stable)
            discovered.append(raw)

        for issue in issues.values():
            for candidate in self._cached_issue_users(issue):
                _add(candidate)

        if dropped_no_identity:
            self.logger.info(
                "User discovery: %d dict(s) had neither accountId nor name and"
                " were skipped (unmappable downstream — anonymized accounts /"
                " pre-7.x Server users / system actors)",
                dropped_no_identity,
            )

        return discovered

    @staticmethod
    def _cached_issue_users(issue: Any) -> Iterator[Any]:
        """Yield the identities carried by the standard fields on a cached issue."""
        if not isinstance(issue, dict) or not isinstance(fields := issue.get("fields"), dict):
            return
        watches = fields.get("watches") or {}
        if isinstance(watches, dict):
            yield from watches.get("watchers") or []
        yield fields.get("assignee")
        yield fields.get("reporter")
        comments = fields.get("comment") or {}
        if isinstance(comments, dict):
            yield from (c.get("author") for c in comments.get("comments") or [] if isinstance(c, dict))

    def extract_openproject_users(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Extract users from OpenProject.

        Returns:
            List of OpenProject users

        Raises:
            MigrationError: If users cannot be extracted from OpenProject

        """
        if self.op_users and not force:
            self.logger.info("Using cached OpenProject users (%s entries)", len(self.op_users))
            return self.op_users

        self.logger.info("Extracting users from OpenProject...")

        # Get users from OpenProject - no fallbacks or mocks. A forced read also
        # bypasses the client's user cache, which predates users created since.
        self.op_users = self.op_client.get_users(refresh=True) if force else self.op_client.get_users()

        if not self.op_users:
            # Instead of failing completely, log a warning and continue with empty list
            # This allows the migration to proceed even if user extraction has issues
            self.logger.warning(
                "Failed to extract users from OpenProject - continuing with empty user list",
            )
            self.logger.warning(
                "This may be due to JSON parsing issues with large user datasets",
            )
            self.op_users = []

        self.logger.info(
            "Extracted %s users from OpenProject",
            len(self.op_users),
        )

        self._save_to_json(self.op_users, Path(_OP_USERS_FILE))

        return self.op_users

    def create_user_mapping(self) -> dict[str, Any]:
        """Create a mapping between Jira and OpenProject users.

        Returns:
            Dictionary keyed by Jira user key with OpenProject IDs and J2O provenance metadata

        Raises:
            MigrationError: If required user data is missing

        """
        self.logger.info("Creating user mapping...")

        if not self.jira_users:
            self.extract_jira_users()

        if not self.op_users:
            self.extract_openproject_users()

        self._validate_openproject_users()

        indices = self._target_users_by_identity()

        mapping: dict[str, Any] = {}

        with ProgressTracker(
            "Mapping users",
            len(self.jira_users),
            "Recent User Mappings",
        ) as tracker:
            for jira_user in self.jira_users:
                jira_key = jira_user.get("key", "")  # Ensure non-None value
                if not jira_key:
                    self.logger.warning("Found Jira user without key, skipping")
                    continue

                # Enrich with up-to-date Jira metadata (accountId, timezone, etc.)
                origin_meta = self._build_user_origin_metadata(jira_user)

                jira_name = (jira_user.get("name") or "").lower()
                jira_email = (jira_user.get("emailAddress") or "").lower()
                jira_display_name = jira_user.get("displayName", "")
                tracker.update_description(f"Mapping user: {jira_display_name}")
                op_user, matched_by = self._match_user(indices, origin_meta, jira_name, jira_email)
                target = op_user or {}
                mapping[jira_key] = {
                    "jira_key": jira_key,
                    "jira_name": jira_name,
                    "jira_email": jira_email,
                    "jira_display_name": jira_display_name,
                    "openproject_id": target.get("id"),
                    "openproject_login": target.get("login"),
                    "openproject_email": target.get("mail") or target.get("email"),
                    "matched_by": matched_by,
                    "j2o_origin_system": origin_meta.get("origin_system"),
                    "j2o_user_id": origin_meta.get("user_id"),
                    "j2o_user_key": origin_meta.get("user_key"),
                    "j2o_external_url": origin_meta.get("external_url"),
                    "time_zone": origin_meta.get("time_zone"),
                    "locale": origin_meta.get("locale"),
                    "avatar_url": origin_meta.get("avatar_url"),
                }
                if op_user:
                    tracker.add_log_item(f"Matched by {matched_by}: {jira_display_name} → {op_user.get('login')}")
                else:
                    tracker.add_log_item(f"No match found: {jira_display_name}")
                tracker.increment()

        # Save the mapping via controller only
        config.mappings.set_mapping("user", mapping)
        self.user_mapping = mapping

        # Persist the refreshed OpenProject user snapshot with provenance values
        for user in self.op_users:
            user.pop("jira_user_key", None)
        self._save_to_json(self.op_users, Path(_OP_USERS_FILE))

        return mapping

    def ensure_j2o_custom_fields(self) -> dict[str, int]:
        """Ensure J2O user provenance custom fields exist in OpenProject.

        Creates the following UserCustomField entries if they don't exist:
        - J2O Origin System: Source system identifier
        - J2O User ID: Original Jira user ID/accountId
        - J2O User Key: Original Jira user key
        - J2O External URL: Link back to Jira user profile

        Returns:
            Dictionary mapping field names to their OP custom field IDs

        """
        return self._get_user_origin_cf_ids()

    def restore_mapping_from_openproject(self) -> dict[str, Any]:
        """Restore user mapping from OpenProject provenance data alone.

        This method rebuilds the user mapping by querying OP for users that have
        J2O provenance custom fields populated. It does NOT require Jira data,
        making it suitable for recovery scenarios where local mapping files are
        missing but OP contains provenance data from previous migrations.

        Prioritizes J2O provenance fields, falls back to username/email matching
        if provenance data is not available.

        Returns:
            Dictionary keyed by Jira user key with OpenProject mapping data

        """
        self.logger.info("Restoring user mapping from OpenProject provenance data...")

        # Ensure J2O custom fields exist (creates them if missing)
        cf_ids = self.ensure_j2o_custom_fields()
        if cf_ids:
            self.logger.info("J2O user custom fields available: %s", list(cf_ids.keys()))

        # Extract fresh OP users (force refresh to get latest provenance data)
        self.op_users = self.op_client.get_users(refresh=True)
        if not self.op_users:
            self.logger.warning("No users found in OpenProject")
            return {}

        self.logger.info("Found %d users in OpenProject", len(self.op_users))

        mapping: dict[str, Any] = {}
        restored_from_provenance = 0
        restored_from_username = 0

        for op_user in self.op_users:
            if not isinstance(op_user, dict):
                continue

            op_id = op_user.get("id")
            op_login = op_user.get("login", "")
            op_email = op_user.get("mail") or op_user.get("email") or ""

            # Try to get J2O provenance data from the user
            j2o_user_key = op_user.get("j2o_user_key") or ""
            j2o_user_id = op_user.get("j2o_user_id") or ""
            j2o_origin_system = op_user.get("j2o_origin_system") or ""
            j2o_external_url = op_user.get("j2o_external_url") or ""

            # If provenance data exists, use it as the mapping key
            if j2o_user_key:
                mapping[j2o_user_key] = {
                    "jira_key": j2o_user_key,
                    "jira_name": op_login,  # Best guess from OP data
                    "jira_email": op_email,  # Best guess from OP data
                    "jira_display_name": f"{op_user.get('firstname', '')} {op_user.get('lastname', '')}".strip(),
                    "openproject_id": op_id,
                    "openproject_login": op_login,
                    "openproject_email": op_email,
                    "matched_by": "j2o_provenance",
                    "j2o_origin_system": j2o_origin_system,
                    "j2o_user_id": j2o_user_id,
                    "j2o_user_key": j2o_user_key,
                    "j2o_external_url": j2o_external_url,
                    "restored_from_op": True,
                }
                restored_from_provenance += 1
            elif op_login:
                # Fall back to using OP login as key (assumes login matches Jira username)
                # This handles users that existed in OP before J2O custom fields were created
                mapping[op_login] = {
                    "jira_key": op_login,  # Best guess
                    "jira_name": op_login,
                    "jira_email": op_email,
                    "jira_display_name": f"{op_user.get('firstname', '')} {op_user.get('lastname', '')}".strip(),
                    "openproject_id": op_id,
                    "openproject_login": op_login,
                    "openproject_email": op_email,
                    "matched_by": "username_fallback",
                    "j2o_origin_system": j2o_origin_system or "unknown",
                    "j2o_user_id": j2o_user_id,
                    "j2o_user_key": j2o_user_key,
                    "j2o_external_url": j2o_external_url,
                    "restored_from_op": True,
                }
                restored_from_username += 1

        self.logger.info(
            "Restored %d users from OP: %d from J2O provenance, %d from username fallback",
            len(mapping),
            restored_from_provenance,
            restored_from_username,
        )

        # Persist the restored mapping
        if mapping:
            config.mappings.set_mapping("user", mapping)
            self.user_mapping = mapping
            self._save_to_json(self.op_users, Path(_OP_USERS_FILE))

        return mapping

    def _build_fallback_email(
        self,
        login: str,
        existing_emails: set[str] | None = None,
    ) -> str:
        """Build a safe, unique fallback email address for a user.

        Args:
            login: The user's login name from JIRA
            existing_emails: Set of existing email addresses to avoid collisions

        Returns:
            A valid, unique email address

        """
        if existing_emails is None:
            existing_emails = set()

        # Sanitize login to RFC-5322 compliant format
        # Keep only letters, digits, dots, underscores, and hyphens
        sanitized_login = re.sub(r"[^a-zA-Z0-9._-]", "", login.lower())

        # If sanitization results in empty string, use UUID
        if not sanitized_login:
            sanitized_login = str(uuid.uuid4())[:8]

        # Build base email
        base_email = f"{sanitized_login}@{config.FALLBACK_MAIL_DOMAIN}"

        # Check for uniqueness
        if base_email not in existing_emails:
            return base_email

        # Handle collisions by appending counter
        counter = 1
        while True:
            candidate_email = f"{sanitized_login}.{counter}@{config.FALLBACK_MAIL_DOMAIN}"
            if candidate_email not in existing_emails:
                return candidate_email
            counter += 1

    def _get_user_origin_cf_ids(self) -> dict[str, int]:
        """Ensure and cache user-level origin custom field IDs."""
        if self._origin_cf_id_map is not None:
            return self._origin_cf_id_map

        cf_names = (
            (provenance_fields.ORIGIN_SYSTEM, "string"),
            (provenance_fields.USER_ID, "string"),
            (provenance_fields.USER_KEY, "string"),
            (provenance_fields.EXTERNAL_URL, "string"),
        )
        ids: dict[str, int] = {}
        for name, field_format in cf_names:
            try:
                cf = self.op_client.ensure_custom_field(
                    name,
                    field_format=field_format,
                    cf_type="UserCustomField",
                )
                if isinstance(cf, dict) and cf.get("id"):
                    ids[name] = int(cf["id"])
            except Exception as exc:
                self.logger.warning("Unable to ensure user custom field %s: %s", name, exc)

        if len(ids) == len(cf_names):
            self._origin_cf_id_map = ids
        return ids

    def _get_origin_system_label(self) -> str:
        if self._origin_system_label_cache:
            return self._origin_system_label_cache

        label = "Jira"
        try:
            jira_client = getattr(self, "jira_client", None)
            server_info = None
            if jira_client and getattr(jira_client, "jira", None):
                server_info = jira_client.jira.server_info()

            deployment = None
            version = None
            if isinstance(server_info, dict):
                deployment = server_info.get("deploymentType") or server_info.get("deploymenttype")
                version = server_info.get("version") or server_info.get("serverVersion")

            parts: list[str] = ["Jira"]
            if deployment:
                parts.append(str(deployment).title())
            elif config.jira_config.get("deployment"):
                parts.append(str(config.jira_config.get("deployment")).title())
            if version:
                parts.append(str(version))

            label = " ".join(part for part in parts if part).strip()
        except Exception as exc:
            self.logger.debug("Failed to derive Jira origin label: %s", exc)

        self._origin_system_label_cache = label or "Jira"
        return self._origin_system_label_cache

    def _get_jira_base_url(self) -> str:
        if self._jira_base_url_cache:
            return self._jira_base_url_cache

        base_url = ""
        try:
            jira_client = getattr(self, "jira_client", None)
            server_info = None
            if jira_client and getattr(jira_client, "jira", None):
                server_info = jira_client.jira.server_info()
            if isinstance(server_info, dict):
                base_url = str(server_info.get("baseUrl") or "").strip()
        except Exception:
            base_url = ""

        if not base_url:
            base_url = str(config.jira_config.get("url", "")).strip()

        self._jira_base_url_cache = base_url.rstrip("/") if base_url else ""
        return self._jira_base_url_cache

    def _get_supported_languages(self) -> set[str]:
        if self._supported_languages is not None:
            return self._supported_languages

        try:
            locales = self.op_client.execute_query_to_json_file(
                "I18n.available_locales.map(&:to_s)",
            )
            if isinstance(locales, list):
                normalized = {str(locale).strip().lower().replace("-", "_") for locale in locales if locale}
                self._supported_languages = normalized
            else:
                self._supported_languages = set()
        except Exception as exc:
            self.logger.debug("Failed to fetch supported languages: %s", exc)
            self._supported_languages = set()

        return self._supported_languages

    def _map_locale_to_language(self, locale: str | None) -> str:
        if not locale:
            return ""

        supported = self._get_supported_languages()
        if not supported:
            return ""

        normalized = str(locale).strip().lower().replace("-", "_")
        candidates = [normalized]
        if "_" in normalized:
            candidates.append(normalized.split("_", 1)[0])

        for candidate in candidates:
            if candidate in supported:
                return candidate
        return ""

    def _prepare_avatar_job(
        self,
        *,
        jira_user: dict[str, Any],
        op_user: dict[str, Any] | None,
        mapping: dict[str, Any],
        meta: dict[str, Any],
    ) -> dict[str, Any] | None:
        avatar_url = str(meta.get("avatar_url") or "").strip()
        if not avatar_url:
            return None

        op_id = mapping.get("openproject_id") or mapping.get("openproject_user_id")
        if not op_id:
            return None

        try:
            op_id_int = int(op_id)
        except Exception:
            return None

        jira_key = mapping.get("jira_key") or meta.get("user_key")
        if not jira_key:
            return None

        # A stale mapping must never attach another account's image.
        if jira_user.get("key") and str(jira_user["key"]) != str(jira_key):
            return None
        if op_user and op_user.get("id") is not None and str(op_user["id"]) != str(op_id_int):
            return None
        cache_entry = self._avatar_cache.get(str(jira_key)) or {}
        return {
            "jira_key": str(jira_key),
            "openproject_id": op_id_int,
            "avatar_url": avatar_url,
            "cache": cache_entry,
        }

    def _sync_user_avatars(self, jobs: list[dict[str, Any]]) -> dict[str, Any]:
        """Download Jira user avatars and upload them to OpenProject.

        Returns a dict with:

        - ``uploaded`` (int): avatars successfully transferred + set on OP.
        - ``skipped`` (int): aggregate of *every* job that didn't upload —
          including idempotent re-run hits. NOT a "real loss" count;
          inspect ``skip_reasons`` below to subtract the expected
          buckets (notably ``cached_digest_match``).
        - ``skip_reasons`` (dict[str, int]): breakdown by reason. Sums
          to ``skipped`` by construction. Buckets:

          - ``cached_digest_match`` — *expected*; idempotent re-run.
          - ``download_failed`` — Jira returned no avatar bytes.
          - ``local_persist_failed`` — host write failed.
          - ``container_transfer_failed`` — ``docker cp`` raised.
          - ``set_avatar_api_raised`` — OP API call raised an exception.
          - ``set_avatar_api_returned_false`` — OP API returned
            cleanly with ``success=False`` (semantic rejection).

        Consumers reading ``skipped`` for alerting / dashboards SHOULD
        compute ``skipped - skip_reasons.get("cached_digest_match", 0)``
        for "actual failures" — otherwise idempotent re-runs trigger
        false alarms.
        """
        if not jobs:
            return {"uploaded": 0, "skipped": 0, "skip_reasons": {}}

        try:
            self.op_client.ensure_local_avatars_enabled()
        except Exception as exc:
            self.logger.warning("Failed to ensure local avatars are enabled: %s", exc)
            # Whole batch fails one bucket — surface so consumers can
            # tell "OP-side avatar feature off" from per-row failures.
            return {
                "uploaded": 0,
                "skipped": len(jobs),
                "skip_reasons": {"local_avatars_disabled": len(jobs)},
            }

        avatar_dir = self.data_dir / "avatars"
        avatar_dir.mkdir(parents=True, exist_ok=True)

        uploaded = 0
        skip_reasons: Counter[str] = Counter()
        for job in jobs:
            reason = self._sync_avatar(job, avatar_dir)
            if reason:
                skip_reasons[reason] += 1
            else:
                uploaded += 1

        skipped = sum(skip_reasons.values())
        if skipped:
            self.logger.info(
                "Avatar upload skip breakdown (%d total): %s",
                skipped,
                dict(skip_reasons),
            )

        self._save_avatar_cache()
        return {
            "uploaded": uploaded,
            "skipped": skipped,
            "skip_reasons": dict(skip_reasons),
        }

    def _sync_avatar(self, job: dict[str, Any], avatar_dir: Path) -> str | None:
        """Upload one changed avatar, returning the reason for any skip."""
        jira_key = job["jira_key"]
        url = job["avatar_url"]
        download = self.jira_client.download_user_avatar(url)
        if not download:
            return "download_failed"
        data, content_type = download
        digest = hashlib.sha256(data).hexdigest()
        cache_entry = job.get("cache") or {}
        if digest == str(cache_entry.get("digest")) and url == str(cache_entry.get("url")):
            self._avatar_cache[jira_key] = cache_entry
            self.logger.debug("Skipping avatar upload for %s (digest match)", jira_key)
            return "cached_digest_match"

        ext = self._guess_avatar_extension(content_type, url)
        try:
            with TemporaryDirectory(dir=avatar_dir) as tmp:
                # Keep the original display name separate from both filesystem paths.
                local_path = Path(tmp) / f"avatar.{ext}"
                local_path.write_bytes(data)
                reason = self._upload_avatar(job, content_type, local_path)
        except OSError as exc:
            self.logger.warning("Failed to persist avatar for %s: %s", jira_key, exc)
            return "local_persist_failed"
        if reason is None:
            self._avatar_cache[jira_key] = {"digest": digest, "url": url}
        return reason

    def _upload_avatar(self, job: dict[str, Any], content_type: str, local_path: Path) -> str | None:
        jira_key = job["jira_key"]
        try:
            with private_container_directory(self.op_client.docker_client) as directory:
                target = directory / local_path.name
                self.op_client.transfer_file_to_container(local_path, target)
                try:
                    result = self.op_client.set_user_avatar(
                        user_id=job["openproject_id"],
                        container_path=target,
                        filename=f"{jira_key}{local_path.suffix}",
                        content_type=content_type,
                    )
                except Exception as exc:
                    self.logger.warning("Failed to set avatar for %s: %s", jira_key, exc)
                    return "set_avatar_api_raised"
        except Exception as exc:
            self.logger.warning("Failed to stage avatar for %s: %s", jira_key, exc)
            return "container_transfer_failed"
        return None if result.get("success") else "set_avatar_api_returned_false"

    def _guess_avatar_extension(self, content_type: str, avatar_url: str) -> str:
        candidate = ""
        if content_type:
            candidate = (mimetypes.guess_extension(content_type) or "").lstrip(".")
        if not candidate and avatar_url:
            path_ext = avatar_url.split("?", maxsplit=1)[0].rsplit(".", 1)
            if len(path_ext) == 2:
                candidate = path_ext[1]
        return candidate.lower() if re.fullmatch(r"[A-Za-z0-9]{1,12}", candidate) else "png"

    def _save_avatar_cache(self) -> None:
        try:
            self._save_to_json(self._avatar_cache, self.avatar_cache_file)
        except Exception as exc:
            self.logger.debug("Failed to persist avatar cache: %s", exc)

    def _get_jira_user_index(self) -> dict[str, dict[str, Any]]:
        if self._jira_user_index is not None:
            return self._jira_user_index

        index: dict[str, dict[str, Any]] = {}
        for user in self.jira_users:
            for key in (user.get("key"), user.get("name"), user.get("accountId")):
                if key:
                    index[str(key)] = user
        self._jira_user_index = index
        return index

    def _ensure_jira_user_details(self, jira_user: dict[str, Any]) -> None:
        if not jira_user:
            return

        needs_enrichment = any(not jira_user.get(field) for field in ("accountId", "timeZone", "locale", "avatarUrls"))

        if not needs_enrichment:
            return

        key = jira_user.get("key") or jira_user.get("name")
        if not key:
            return

        try:
            details = self.jira_client.get_user_info(str(key))
        except Exception as exc:
            self.logger.debug("Failed to enrich Jira user %s: %s", key, exc)
            return

        if not details:
            return

        for attr in ("accountId", "timeZone", "emailAddress", "displayName", "locale", "avatarUrls"):
            if attr not in jira_user or not jira_user[attr]:
                value = details.get(attr)
                if value:
                    jira_user[attr] = value

    def _build_user_origin_metadata(self, jira_user: dict[str, Any]) -> dict[str, Any]:
        """Build the J2O origin-metadata payload for a Jira user dict.

        Phase 7i: parse the raw Jira user dict at the boundary via
        :class:`JiraUser.from_dict`. The pydantic model handles the
        canonical Jira REST aliases (``accountId``, ``displayName``,
        ``emailAddress``, ``timeZone``, ``avatarUrls``) and -- because
        ``populate_by_name`` is enabled -- also accepts the snake_case
        equivalents (``account_id``, ``display_name``, …). Non-canonical
        legacy fallbacks (lowercase ``timezone``, capital ``Locale``)
        are preserved as dict-level fallbacks because :class:`JiraUser`
        intentionally only knows the canonical Jira aliases.

        Note: :meth:`_ensure_jira_user_details` still mutates the
        passed-in ``jira_user`` dict in place to enrich missing
        ``accountId`` / ``timeZone`` / ``locale`` / ``avatarUrls`` from
        a follow-up ``GET /user`` round-trip; downstream callers (e.g.
        :meth:`backfill_user_origin_metadata`) rely on that side-effect.
        """
        self._ensure_jira_user_details(jira_user)

        try:
            user = JiraUser.from_dict(jira_user)
        except (ValidationError, TypeError) as exc:
            # Boundary parse must never bring down user mapping;
            # fall back to a permissive empty model and lean on the
            # explicit dict fallbacks below. Log at debug so malformed
            # upstream payloads are still diagnosable.
            self.logger.debug(
                "JiraUser.from_dict failed for upstream user payload: %s",
                exc,
            )
            user = JiraUser()

        origin_system = self._get_origin_system_label()
        # Probe canonical Jira REST keys first (covers Cloud + Server/DC),
        # then snake_case for parity with legacy in-process payloads. The
        # dict-side fallbacks are explicit so a JiraUser parse failure
        # doesn't silently lose any identifier.
        account_id = user.account_id or jira_user.get("accountId") or jira_user.get("account_id")
        name_candidate = user.name or jira_user.get("name")
        key_candidate = user.key or jira_user.get("key")
        display_name_candidate = user.display_name or jira_user.get("displayName") or jira_user.get("display_name")
        jira_key = key_candidate or name_candidate
        # Canonical user_id probe: account_id → name → key → email → display_name
        # (matches AttachmentProvenanceMigration / WatcherMigration probe order).
        user_id = (
            account_id
            or name_candidate
            or key_candidate
            or user.email_address
            or jira_user.get("emailAddress")
            or jira_user.get("email")
            or display_name_candidate
        )

        external_url = self._profile_url(jira_key, account_id, name_candidate)

        # Probe canonical Jira REST keys first (``timeZone``), then the
        # non-canonical lowercase/capital legacy fallbacks for parity.
        timezone = user.time_zone or jira_user.get("timeZone") or jira_user.get("timezone")
        locale = user.locale or jira_user.get("locale") or jira_user.get("Locale")
        avatar_urls = user.avatar_urls or jira_user.get("avatarUrls") or {}

        avatar_url = self._preferred_avatar_url(avatar_urls)

        return {
            "origin_system": origin_system,
            "user_id": str(user_id) if user_id else "",
            "user_key": str(jira_key) if jira_key else "",
            "external_url": external_url,
            "time_zone": str(timezone) if timezone else "",
            "locale": str(locale) if locale else "",
            "avatar_url": avatar_url,
        }

    def create_missing_users(self, batch_size: int | None = None) -> dict[str, Any]:
        """Create missing users in OpenProject using the LDAP synchronization.

        Args:
            batch_size: Number of users to create in each batch (defaults to config value)

        Returns:
            Dictionary with results of user creation

        Raises:
            MigrationError: If user mapping is missing or if users cannot be created

        """
        self.logger.info("Creating missing users in OpenProject...")

        # Use config default if no batch_size provided
        if batch_size is None:
            batch_size = config.USER_CREATION_BATCH_SIZE

        if not self.user_mapping:
            self.create_user_mapping()

        # Bug A2 reconcile: the initial probe in ``create_user_mapping``
        # sometimes can't match a user that already exists in OP — e.g.
        # because the user-provenance CFs aren't populated yet, or the
        # disk file came from an older partial run. Look those rows up
        # by login / email before deciding who's "missing", so we don't
        # try to re-create users that exist (and avoid leaving the
        # mapping with ``openproject_id: None`` for users we know are
        # there — which silently drops their downstream WP/TimeEntry
        # author/assignee assignments).
        try:
            _backfill_unmapped_users_from_op(self.user_mapping, self.op_client, self.logger)
        except Exception as backfill_err:
            self.logger.warning("User-mapping back-fill skipped: %s", backfill_err)

        missing_users = [user for user in self.user_mapping.values() if user["matched_by"] == "none"]

        total = len(missing_users)
        created = 0
        failed = 0
        created_users: list[dict[str, Any]] = []

        if not missing_users:
            self.logger.info("No missing users to create")
        else:
            self.logger.info(
                "Found %s users missing in OpenProject",
                total,
            )

        # Collect existing emails to prevent collisions
        existing_emails = {user["mail"] for user in self.op_users or [] if isinstance(user, dict) and "mail" in user}

        cf_ids = self._get_user_origin_cf_ids()
        jira_index = self._get_jira_user_index()
        created_locked = self._keys_created_locked(missing_users, jira_index)

        if missing_users:
            with ProgressTracker(
                "Creating users",
                total,
                "Recent User Creations",
            ) as tracker:
                for i in range(0, len(missing_users), batch_size):
                    batch = missing_users[i : i + batch_size]

                    # Prepare data for user creation
                    users_to_create = [
                        self._new_user_record(user, existing_emails, jira_index, cf_ids, created_locked)
                        for user in batch
                    ]

                    batch_users = [user["jira_name"] for user in batch]
                    tracker.update_description(f"Creating users: {', '.join(batch_users)}")

                    # Use generic bulk create helper
                    try:
                        batch_created, batch_failed = self._submit_user_batch(
                            users_to_create, batch, jira_index, created_users
                        )
                        created += batch_created
                        failed += batch_failed

                        tracker.add_log_item(
                            f"Created {batch_created}/{len(batch)} users in batch",
                        )
                    except Exception as e:
                        error_msg = f"Exception during bulk user creation: {e!s}"
                        self.logger.exception(error_msg)
                        failed += len(batch)
                        tracker.add_log_item(
                            f"Exception during creation: {', '.join(batch_users)}",
                        )
                        raise MigrationError(error_msg) from e

                    tracker.increment(len(batch))

        # Summarize creation results clearly
        self.logger.info(
            "User creation summary: created=%s failed=%s total=%s",
            created,
            failed,
            total,
        )

        try:
            provenance_stats = self.backfill_user_origin_metadata()
            self.logger.info(
                "Backfilled user origin metadata: updated=%s errors=%s avatars_uploaded=%s",
                provenance_stats.get("updated", 0),
                provenance_stats.get("errors", 0),
                provenance_stats.get("avatars_uploaded", 0),
            )
        except Exception as e:
            self.logger.warning("Failed to backfill user origin metadata: %s", e)

        # Refresh OpenProject cache and mapping now that provenance has been updated
        self.extract_openproject_users(force=True)
        self.create_user_mapping()

        # Users created by earlier runs, or linked to existing accounts, keep
        # whatever status they had; lock those whose Jira account is inactive.
        lock_stats = self.lock_inactive_users()

        return {
            "created": created,
            "failed": failed,
            "total": total,
            "created_count": created,  # Add for test compatibility
            "created_users": created_users,
            "locked": lock_stats,
        }

    @staticmethod
    def _keys_created_locked(missing_users: list, jira_index: dict) -> set[str]:
        """Return the Jira keys whose new target may be created locked.

        A taken login or email links a later identity to the account an earlier
        one created, so identities sharing a login or a non-empty email, also
        through others, can end up on one target. Such a group's target is
        created locked only when every identity in the group is inactive.
        """
        parent = list(range(len(missing_users)))

        def root(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        first_with: dict[tuple[str, str], int] = {}
        for i, user in enumerate(missing_users):
            for field in ("jira_name", "jira_email"):
                value = str(user.get(field) or "").strip().lower()
                if value:
                    parent[root(i)] = root(first_with.setdefault((field, value), i))

        keys = [str(user.get("jira_key")) for user in missing_users]
        active_groups = {root(i) for i, key in enumerate(keys) if not _is_inactive(jira_index.get(key))}
        return {key for i, key in enumerate(keys) if root(i) not in active_groups}

    def _user_ids_to_lock(self) -> tuple[list[int], int]:
        """Return target users whose every mapped Jira identity is inactive, plus skipped admins.

        Only an explicit ``active: false`` counts as inactive; an identity whose
        Jira record is missing or carries no flag keeps the target unlocked.
        """
        jira_index = self._get_jira_user_index()
        inactive: set[int] = set()
        keep_unlocked: set[int] = set()
        for mapping in (self.user_mapping or {}).values():
            try:
                op_id = int(mapping.get("openproject_id"))
            except TypeError, ValueError:
                continue
            if _is_inactive(jira_index.get(str(mapping.get("jira_key")))):
                inactive.add(op_id)
            else:
                keep_unlocked.add(op_id)

        op_users_by_id = self._target_users_by_id()
        ids: list[int] = []
        skipped_admin = 0
        for op_id in sorted(inactive - keep_unlocked):
            op_user = op_users_by_id.get(op_id) or {}
            if op_user.get("status") == "locked":
                continue
            if op_user.get("admin"):
                skipped_admin += 1
                self.logger.warning(
                    "Not locking OpenProject admin %s (id %s) although its Jira account is inactive",
                    op_user.get("login"),
                    op_id,
                )
                continue
            ids.append(op_id)
        return ids, skipped_admin

    def lock_inactive_users(self) -> dict[str, int]:
        """Lock mapped OpenProject users whose Jira account is inactive.

        This only ever locks. The user provenance fields do not record who
        locked an account, so a lock set by an administrator cannot be told
        apart from one set by this tool, and no user is unlocked here.

        Raises:
            MigrationError: If OpenProject does not confirm every requested lock.

        """
        ids, skipped_admin = self._user_ids_to_lock()
        stats = {"requested": len(ids), "locked": 0, "missing": 0, "skipped_admin": skipped_admin}
        if not ids:
            return stats

        ruby = (
            "require 'json'\n"
            f"ids = JSON.parse({json.dumps(json.dumps(ids))})\n"
            "locked = []\n"
            "missing = []\n"
            "admins = []\n"
            "errors = []\n"
            "ids.each do |id|\n"
            "  begin\n"
            "    outcome = User.transaction do\n"
            "      user = User.lock.find_by(id: id)\n"
            "      if user.nil?\n"
            "        :missing\n"
            "      elsif user.admin?\n"
            "        :admin\n"
            "      else\n"
            "        unless user.locked?\n"
            "          user.status = 'locked'\n"
            "          user.save(validate: false)\n"
            "        end\n"
            "        :saved\n"
            "      end\n"
            "    end\n"
            "    # Confirm from the committed row, after the transaction has ended.\n"
            "    if outcome == :missing\n"
            "      missing << id\n"
            "    elsif outcome == :admin\n"
            "      admins << id\n"
            "    elsif User.find_by(id: id)&.locked?\n"
            "      locked << id\n"
            "    end\n"
            "  rescue => e\n"
            "    errors << { id: id, error: e.message }\n"
            "  end\n"
            "end\n"
            "{ locked: locked, missing: missing, admins: admins, errors: errors }\n"
        )
        summary = self.op_client.execute_query_to_json_file(ruby, timeout=180)
        if not isinstance(summary, dict):
            msg = f"Locking inactive users returned no result for ids {ids}"
            raise MigrationError(msg)

        confirmed = {int(i) for i in summary.get("locked") or []}
        missing = {int(i) for i in summary.get("missing") or []}
        admins = {int(i) for i in summary.get("admins") or []}
        unconfirmed = sorted(set(ids) - confirmed - missing - admins)
        if unconfirmed:
            msg = f"OpenProject did not confirm the lock of users {unconfirmed}: {summary.get('errors')}"
            raise MigrationError(msg)
        if missing:
            self.logger.warning("Users to lock no longer exist in OpenProject: %s", sorted(missing))
        if admins:
            self.logger.warning(
                "Not locking OpenProject admins %s although their Jira account is inactive", sorted(admins)
            )

        stats["locked"] = len(confirmed)
        stats["missing"] = len(missing)
        stats["skipped_admin"] += len(admins)
        self.logger.info("Locked %d OpenProject users whose Jira account is inactive", len(confirmed))
        return stats

    def backfill_user_origin_metadata(self) -> dict[str, int]:
        """Update origin custom fields and timezone for existing OpenProject users."""
        if not self.op_users:
            self.extract_openproject_users()
        if not self.user_mapping:
            self.create_user_mapping()

        cf_ids = self._get_user_origin_cf_ids()
        if not cf_ids:
            self.logger.warning("User origin custom fields missing; skipping backfill")
            return {"updated": 0, "errors": 1}

        op_users_by_id = self._target_users_by_id()

        jira_index = self._get_jira_user_index()

        rows: list[dict[str, Any]] = []
        avatar_jobs: list[dict[str, Any]] = []
        for mapping in self.user_mapping.values():
            op_id = mapping.get("openproject_id")
            jira_key = mapping.get("jira_key")
            if not op_id or not jira_key:
                continue

            try:
                op_id_int = int(op_id)
            except Exception:
                continue

            op_user = op_users_by_id.get(op_id_int)
            jira_user = jira_index.get(str(jira_key))
            if not jira_user:
                continue

            meta = self._build_user_origin_metadata(jira_user)
            if not any(meta.values()):
                continue

            self._collect_origin_update(
                mapping, jira_user, op_user, meta, cf_ids=cf_ids, rows=rows, avatar_jobs=avatar_jobs
            )

        if not rows:
            avatar_result = self._sync_user_avatars(avatar_jobs)
            return {
                "updated": 0,
                "errors": 0,
                "avatars_uploaded": avatar_result.get("uploaded", 0),
                "avatars_skipped": avatar_result.get("skipped", 0),
            }

        summary = self._persist_user_origin_updates(rows)
        avatar_result = self._sync_user_avatars(avatar_jobs)
        return {
            "updated": int(summary.get("updated", 0)),
            "errors": int(summary.get("errors", 0)),
            "avatars_uploaded": avatar_result.get("uploaded", 0),
            "avatars_skipped": avatar_result.get("skipped", 0),
        }

    def _persist_user_origin_updates(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        if not rows:
            return {"updated": 0, "errors": 0}

        batch_size = 50
        total_updated = 0
        total_errors = 0

        for i in range(0, len(rows), batch_size):
            chunk = rows[i : i + batch_size]
            payload_literal = json.dumps(chunk)
            ruby = (
                "require 'json'\n"
                f"rows = JSON.parse({json.dumps(payload_literal)})\n"
                "updated = 0\n"
                "errors = []\n"
                "rows.each do |row|\n"
                "  begin\n"
                "    user = User.find_by(id: row['id'])\n"
                "    next unless user && user.respond_to?(:custom_value_for)\n"
                "    touched = false\n"
                "    Array(row['custom_fields']).each do |cfh|\n"
                "      cf = CustomField.find_by(id: cfh['id'])\n"
                "      next unless cf\n"
                "      new_val = cfh['value']\n"
                "      current = user.custom_value_for(cf)&.value\n"
                "      next if (current || '').to_s == (new_val || '').to_s\n"
                "      cv = user.custom_value_for(cf)\n"
                "      if cv\n"
                "        cv.value = new_val\n"
                "        cv.save\n"
                "      else\n"
                "        values = user.custom_field_values || {}\n"
                "        values[cf.id] = new_val\n"
                "        user.custom_field_values = values\n"
                "        user.save\n"
                "      end\n"
                "      touched = true\n"
                "    end\n"
                "    pref_payload = row['pref'] || {}\n"
                "    tz = pref_payload['time_zone']\n"
                "    if tz && !tz.to_s.strip.empty? && user.respond_to?(:pref)\n"
                "      pref = user.pref\n"
                "      pref ||= user.respond_to?(:build_pref) ? user.build_pref : nil\n"
                "      if pref && pref.time_zone != tz\n"
                "        pref.time_zone = tz\n"
                "        pref.save\n"
                "        touched = true\n"
                "      end\n"
                "    end\n"
                "    updated += 1 if touched\n"
                "  rescue => e\n"
                "    errors << { id: row['id'], error: e.message }\n"
                "  end\n"
                "end\n"
                "{ updated: updated, errors: errors.length }\n"
            )

            summary = self.op_client.execute_query_to_json_file(ruby, timeout=180)
            total_updated += int(summary.get("updated", 0) or 0)
            total_errors += int(summary.get("errors", 0) or 0)

        return {"updated": total_updated, "errors": total_errors}

    def analyze_user_mapping(self) -> dict[str, Any]:
        """Analyze the user mapping for statistics and potential issues.

        Returns:
            Dictionary with analysis results

        Raises:
            MigrationError: If user mapping is missing

        """
        if not self.user_mapping:
            self.create_user_mapping()

        total_users = len(self.user_mapping)
        matched_by_username = len(
            [u for u in self.user_mapping.values() if u["matched_by"] == "username"],
        )
        matched_by_email = len(
            [u for u in self.user_mapping.values() if u["matched_by"] == "email"],
        )
        not_matched = len(
            [u for u in self.user_mapping.values() if u["matched_by"] == "none"],
        )

        analysis = {
            "total_users": total_users,
            "matched_by_username": matched_by_username,
            "matched_by_email": matched_by_email,
            "not_matched": not_matched,
            "username_match_percentage": ((matched_by_username / total_users) * 100 if total_users > 0 else 0),
            "email_match_percentage": ((matched_by_email / total_users) * 100 if total_users > 0 else 0),
            "total_match_percentage": (
                ((matched_by_username + matched_by_email) / total_users) * 100 if total_users > 0 else 0
            ),
            "not_matched_percentage": ((not_matched / total_users) * 100 if total_users > 0 else 0),
        }

        # Display the analysis
        self.logger.info("User mapping analysis:")
        self.logger.info("Total users: %s", total_users)
        self.logger.info(
            "Matched by username: %s (%s%%)",
            matched_by_username,
            analysis["username_match_percentage"],
        )
        self.logger.info(
            "Matched by email: %s (%s%%)",
            matched_by_email,
            analysis["email_match_percentage"],
        )
        self.logger.info(
            "Total matched: %s (%s%%)",
            matched_by_username + matched_by_email,
            analysis["total_match_percentage"],
        )
        self.logger.info(
            "Not matched: %s (%s%%)",
            not_matched,
            analysis["not_matched_percentage"],
        )

        return analysis

    def _get_current_entities_for_type(self, entity_type: str) -> list[dict[str, Any]]:
        """Get current entities from Jira for a specific type.

        Args:
            entity_type: Type of entities to retrieve

        Returns:
            List of current entities from Jira

        Raises:
            ValueError: If entity_type is not supported by this migration

        """
        if entity_type == "users":
            return self.jira_client.get_users()
        msg = f"UserMigration does not support entity type: {entity_type}. Supported types: ['users']"
        raise ValueError(
            msg,
        )

    def run(self) -> ComponentResult:
        """Execute the complete user migration process."""
        self.logger.info("Starting user migration")

        try:
            # Always refresh upstream/downstream snapshots before mapping
            self.extract_jira_users(force=True)
            self.extract_openproject_users()
            self._get_user_origin_cf_ids()

            result = self.create_missing_users()
            # Consider success if we have results (even if 0 users needed creation)
            created = result.get("created", 0)
            total = result.get("total", 0)
            failed = result.get("failed", 0)

            # Backfill provenance metadata for all mapped users (existing + newly created)
            try:
                provenance_stats = self.backfill_user_origin_metadata()
                self.logger.info(
                    "Backfilled user origin metadata: updated=%s errors=%s avatars_uploaded=%s",
                    provenance_stats.get("updated", 0),
                    provenance_stats.get("errors", 0),
                    provenance_stats.get("avatars_uploaded", 0),
                )
            except Exception as e:
                self.logger.warning("Failed to backfill user origin metadata: %s", e)

            # Success if failure rate is below threshold (allow partial success for data quality issues)
            # Users with invalid last names in Jira cannot be migrated - this is a source data issue
            success_rate = (created / total * 100) if total > 0 else 100
            failure_threshold_pct = 15  # Allow up to 15% failure rate for data quality issues
            is_success = (100 - success_rate) <= failure_threshold_pct

            if failed > 0 and is_success:
                self.logger.warning(
                    "User migration completed with %d failures (%.1f%% success rate) - "
                    "failures likely due to invalid data in Jira (e.g., invalid last names)",
                    failed,
                    success_rate,
                )

            message = (
                f"User migration completed: {created}/{total} users created ({success_rate:.1f}%), {failed} failed"
            )

            return ComponentResult(
                success=is_success,
                message=message,
                data=result,
                success_count=created,
                failed_count=failed,
                total_count=total,
            )
        except Exception as e:
            self.logger.exception("User migration failed")
            return ComponentResult(
                message=f"User migration failed: {e}",
                data={"error": str(e)},
            )

    @staticmethod
    def _origin_field_changes(meta: dict, cf_ids: dict, current: dict) -> list[dict]:
        fields = (
            ("origin_system", provenance_fields.ORIGIN_SYSTEM, "j2o_origin_system"),
            ("user_id", provenance_fields.USER_ID, "j2o_user_id"),
            ("user_key", provenance_fields.USER_KEY, "j2o_user_key"),
            ("external_url", provenance_fields.EXTERNAL_URL, "j2o_external_url"),
        )
        return [
            {"id": cf_ids[label], "value": meta[key]}
            for key, label, existing_key in fields
            if meta.get(key) and cf_ids.get(label) and meta[key] != current.get(existing_key)
        ]

    @staticmethod
    def _user_names(user: dict) -> tuple[str, str]:
        display = (user["jira_display_name"] or "").strip()
        first, _, last = display.partition(" ")
        first = first or "User"
        last = last.strip() or (user["jira_name"] or "").strip() or "Unknown"
        for opening, closing in (("[", "]"), ("(", ")")):
            last = last.rstrip()
            if last.endswith(closing):
                # A suffix cannot span a newline in Jira display names.
                start = last.find(opening, last.rfind("\n") + 1)
                if start != -1:
                    last = last[:start].strip()
        return _printable_name(first, "User"), _printable_name(last, "Unknown")

    def _new_user_record(
        self, user: dict, existing_emails: set, jira_index: dict, cf_ids: dict, created_locked: set[str]
    ) -> dict:
        first_name, last_name = self._user_names(user)
        email = user["jira_email"]
        if not email or email.strip() == "":
            # Generate safe, unique fallback email
            email = self._build_fallback_email(
                user["jira_name"],
                existing_emails,
            )
            existing_emails.add(email)  # Track newly generated email
            self.logger.info(
                f"Using fallback email for user {user['jira_name']}: {email}",
            )

        jira_payload = jira_index.get(str(user.get("jira_key")))
        if not jira_payload:
            jira_payload = {
                "key": user.get("jira_key"),
                "name": user.get("jira_name"),
                "emailAddress": user.get("jira_email"),
                "displayName": user.get("jira_display_name"),
            }
        origin_meta = self._build_user_origin_metadata(jira_payload)

        cf_payload = self._origin_field_changes(origin_meta, cf_ids, {})
        user_record: dict[str, Any] = {
            "login": user["jira_name"],
            "firstname": first_name,
            "lastname": last_name,
            "mail": email,
            "admin": False,
            # An inactive Jira account must not become a usable OpenProject login,
            # unless an active identity will be linked to the same account.
            "status": "locked" if str(user.get("jira_key")) in created_locked else "active",
        }
        if cf_payload:
            user_record["custom_fields"] = cf_payload
        if origin_meta.get("time_zone"):
            user_record["pref_attributes"] = {"time_zone": origin_meta["time_zone"]}
        return user_record

    def _preference_updates(self, meta: dict, user: dict) -> dict:
        updates = {}
        zone = meta["time_zone"]
        if zone and zone != user.get("time_zone") and user.get("type") not in {"SystemUser", "DeletedUser"}:
            updates["time_zone"] = zone
        language = self._map_locale_to_language(meta.get("locale"))
        if language and language != user.get("language"):
            updates["language"] = language
        return updates

    def _unresolved_user_errors(self, errors: list, batch: list, jira_index: dict) -> set[int]:
        unresolved = set()
        for err in errors:
            try:
                index = int(err.get("index"))
            except TypeError, ValueError, OverflowError:
                continue
            if not 0 <= index < len(batch):
                continue
            messages = [str(message).lower() for message in err.get("errors", [])]
            duplicate = any(
                "username has already been taken" in m or "email has already been taken" in m for m in messages
            )
            if not duplicate or not self._link_existing_user(batch[index], jira_index):
                unresolved.add(index)
        return unresolved

    def _existing_user_for_mapping(self, mapping: dict) -> dict | None:
        existing_op_user = None
        login_candidate = mapping.get("jira_name") or mapping.get("jira_display_name")
        email_candidate = mapping.get("jira_email")
        try:
            if login_candidate:
                existing_op_user = self.op_client.get_user(login_candidate)
        except Exception:
            existing_op_user = None
        if (not existing_op_user) and email_candidate:
            try:
                existing_op_user = self.op_client.get_user(email_candidate)
            except Exception:
                existing_op_user = None

        if (not existing_op_user) and login_candidate:
            try:
                ruby_expr = f"user = User.find_by(login: '{escape_ruby_single_quoted(login_candidate)}'); user && user.as_json.merge({{ 'mail' => user.mail }})"
                found = self.op_client.execute_json_query(ruby_expr)
                existing_op_user = found if isinstance(found, dict) else None
            except Exception:
                existing_op_user = None
        return existing_op_user

    def _link_existing_user(self, target_mapping: dict, jira_index: dict) -> bool:
        jira_key = target_mapping.get("jira_key")
        jira_user = jira_index.get(str(jira_key)) if jira_key else None
        origin_meta = self._build_user_origin_metadata(jira_user) if jira_user else {}
        existing_op_user = self._existing_user_for_mapping(target_mapping)
        if not existing_op_user or not existing_op_user.get("id"):
            return False
        op_id = int(existing_op_user["id"])  # type: ignore[arg-type]
        target_mapping["openproject_id"] = op_id
        target_mapping["openproject_login"] = existing_op_user.get("login")
        target_mapping["openproject_email"] = existing_op_user.get(
            "mail",
        ) or existing_op_user.get(
            "email",
        )
        target_mapping["matched_by"] = "username_existing"
        record = next((u for u in self.op_users if isinstance(u, dict) and u.get("id") == op_id), None)
        if record is None:
            record = dict(existing_op_user)
            self.op_users.append(record)
        for key in ("origin_system", "user_id", "user_key", "external_url", "time_zone"):
            if origin_meta.get(key):
                record[key if key == "time_zone" else f"j2o_{key}"] = origin_meta[key]
        record.pop("jira_user_key", None)
        self.logger.info(
            "Resolved duplicate for Jira user %s by linking to existing OpenProject account %s",
            jira_key,
            existing_op_user.get("login"),
        )
        return True

    @staticmethod
    def _created_user_rows(created_list: list, meta: list) -> list:
        created_users = []
        for item in created_list:
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(meta):
                m = meta[idx]
                created_users.append(
                    {
                        "status": "success",
                        "login": m.get("login"),
                        "mail": m.get("mail"),
                        "id": item.get("id"),
                    },
                )
        return created_users

    def _log_user_creation_errors(self, error_list: list, meta: list) -> None:
        if error_list and self.logger.isEnabledFor(logging.DEBUG):
            for err in error_list[:3]:
                idx = err.get("index")
                safe_login = meta[idx]["login"] if isinstance(idx, int) and 0 <= idx < len(meta) else "unknown"
                self.logger.debug("User creation error: %s -> %s", safe_login, err.get("errors", []))

    def _merge_discovered_users(self, discovered: list) -> None:
        """Augment the directory with issue identities missing from its original listing."""
        if discovered:
            existing_ids = {self._stable_user_id(u) for u in self.jira_users if self._stable_user_id(u)}
            added = 0
            for raw in discovered:
                stable_id = self._stable_user_id(raw)
                if not stable_id or stable_id in existing_ids:
                    continue
                # CRITICAL: ``create_user_mapping`` skips users
                # without a ``key`` (line 497 in this file). Watcher
                # responses don't carry ``key`` — only ``accountId``,
                # ``name``, etc. Synthesize a ``key`` from the
                # stable identity so the discovered user actually
                # makes it through mapping + creation. Without this
                # fallback the entire discovery pass silently
                # dropped through.
                if not raw.get("key"):
                    raw["key"] = raw.get("accountId") or raw.get("name") or stable_id
                self.jira_users.append(raw)
                existing_ids.add(stable_id)
                added += 1
            if added:
                self.logger.info(
                    "Discovered %d additional users from cached issues (watchers/"
                    "assignee/reporter/comments) — total now %d",
                    added,
                    len(self.jira_users),
                )

    def _validate_openproject_users(self) -> None:
        """Filter invalid target user records before indexing their identity fields."""
        # Debug: Check what type of data we're getting
        self.logger.debug("OpenProject users data type: %s", type(self.op_users))
        if self.op_users:
            self.logger.debug("First user data type: %s", type(self.op_users[0]))
            self.logger.debug("First user content: %s", str(self.op_users[0])[:200])

        # Ensure we have a list of dictionaries
        if not isinstance(self.op_users, list):
            msg = f"Expected list of users, got {type(self.op_users)}"
            raise MigrationError(msg)

        # Filter out any non-dictionary items
        valid_users = []
        for i, user in enumerate(self.op_users):
            if isinstance(user, dict):
                valid_users.append(user)
            else:
                self.logger.warning(
                    "Skipping invalid user data at index %d: %s (type: %s)",
                    i,
                    str(user)[:100],
                    type(user),
                )

        self.op_users = valid_users
        self.logger.info("Filtered to %d valid user records", len(self.op_users))

    def _target_users_by_identity(self) -> dict[str, dict]:
        """Build target user indices in their native, case-insensitive matching forms."""
        op_users_by_username = {user.get("login", "").lower(): user for user in self.op_users if user.get("login")}
        # Prefer deterministic mapping via J2O provenance custom fields
        op_users_by_origin_key: dict[str, dict[str, Any]] = {}
        op_users_by_origin_id: dict[str, dict[str, Any]] = {}
        # OpenProject user email field is 'mail'; fall back to 'email' if present
        op_users_by_email: dict[str, dict[str, Any]] = {}
        for user in self.op_users:
            op_mail = (user.get("mail") or user.get("email") or "").lower()
            if op_mail:
                op_users_by_email[op_mail] = user

            origin_key = (user.get("j2o_user_key") or user.get("jira_user_key") or "").lower()
            if origin_key:
                op_users_by_origin_key[origin_key] = user

            origin_id = (user.get("j2o_user_id") or "").lower()
            if origin_id:
                op_users_by_origin_id[origin_id] = user
        return {
            "key": op_users_by_origin_key,
            "id": op_users_by_origin_id,
            "login": op_users_by_username,
            "email": op_users_by_email,
        }

    def _profile_url(self, jira_key: str | None, account_id: str | None, name_candidate: str | None) -> str:
        """Build a profile link using the source identity that is available."""
        base_url = self._get_jira_base_url()
        external_url = ""
        if base_url and jira_key:
            if account_id:
                external_url = f"{base_url}/secure/ViewProfile.jspa?accountId={quote(str(account_id))}"
            elif name_candidate:
                external_url = f"{base_url}/secure/ViewProfile.jspa?name={quote(str(name_candidate))}"
            else:
                external_url = f"{base_url}/secure/ViewProfile.jspa?name={quote(str(jira_key))}"
        return external_url

    @staticmethod
    def _preferred_avatar_url(avatar_urls: dict) -> str:
        """Select the highest preferred avatar size before considering other URLs."""
        avatar_url = ""
        if isinstance(avatar_urls, dict):
            for size_key in ("128x128", "72x72", "48x48", "32x32", "16x16"):
                candidate = avatar_urls.get(size_key)
                if candidate:
                    avatar_url = str(candidate)
                    break
            if not avatar_url:
                # pick any value deterministically (sorted)
                for key in sorted(avatar_urls):
                    candidate = avatar_urls.get(key)
                    if candidate:
                        avatar_url = str(candidate)
                        break
        return avatar_url

    def _submit_user_batch(
        self, users_to_create: list, batch: list, jira_index: dict, created_users: list
    ) -> tuple[int, int]:
        """Create users and reconcile their confirmed target identities."""
        self.logger.info(f"Creating {len(users_to_create)} users via bulk_create_records")
        # Build records for User model
        records = users_to_create
        meta = [{"login": user["login"], "mail": user["mail"]} for user in records]

        result = self.op_client.bulk_create_records(
            model="User",
            records=records,
            timeout=getattr(config, "USER_CREATION_TIMEOUT", 120),
            result_basename="j2o_user_bulk_result.json",
        )

        if not isinstance(result, dict) or result.get("status") != "success":
            raise MigrationError(result.get("message", "Bulk user creation failed"))

        created_list = result.get("created", []) or []
        error_list = result.get("errors", []) or []

        batch_created = len(created_list)
        failed = len(self._unresolved_user_errors(error_list, batch, jira_index))

        # Write the new OP id back to the mapping for each
        # freshly-created user. Without this, downstream
        # ``_map_user`` lookups in the WP migration treat
        # these users as un-mapped (the file still has
        # ``openproject_id: None`` from the initial probe)
        # and silently drop ~half of all assignees.
        _apply_created_user_ids_to_mapping(batch, meta, created_list)

        # Build created_users payload to retain for summary (limited fields, no PII beyond login/mail)
        created_users.extend(self._created_user_rows(created_list, meta))

        # Log a few errors safely
        self._log_user_creation_errors(error_list, meta)
        return batch_created, failed

    def _target_users_by_id(self) -> dict[int, dict]:
        """Index existing users by a valid target ID."""
        op_users_by_id: dict[int, dict[str, Any]] = {}
        for op_user in self.op_users:
            try:
                uid = int(op_user["id"])
            except Exception:
                continue
            op_users_by_id[uid] = op_user
        return op_users_by_id

    def _collect_origin_update(
        self,
        mapping: dict,
        jira_user: dict,
        op_user: dict | None,
        meta: dict,
        *,
        cf_ids: dict,
        rows: list,
        avatar_jobs: list,
    ) -> None:
        """Record the preferences, custom fields and avatar changes needed by one user."""
        op_id_int = int(mapping["openproject_id"])
        custom_fields = self._origin_field_changes(meta, cf_ids, op_user or {})

        pref_payload = self._preference_updates(meta, op_user or {})

        avatar_job = self._prepare_avatar_job(
            jira_user=jira_user,
            op_user=op_user,
            mapping=mapping,
            meta=meta,
        )
        if avatar_job:
            avatar_jobs.append(avatar_job)

        if not custom_fields and not pref_payload:
            return

        row: dict[str, Any] = {"id": op_id_int}
        if custom_fields:
            row["custom_fields"] = custom_fields
        if pref_payload:
            row["pref"] = pref_payload

        rows.append(row)

    @staticmethod
    def _match_user(indices: dict, origin_meta: dict, jira_name: str, jira_email: str) -> tuple[dict | None, str]:
        """Prefer stable provenance keys before trying a target login or email."""
        jira_account_id = (origin_meta.get("user_id") or "").lower()
        origin_key_lower = (origin_meta.get("user_key") or "").lower()

        probes = (
            (origin_key_lower, "key", "j2o_user_key_cf"),
            (jira_account_id, "key", "j2o_user_key_cf"),
            (jira_account_id, "id", "j2o_user_id_cf"),
            (jira_name, "login", "username"),
            (jira_email, "email", "email"),
        )
        return next(
            ((indices[index][key], reason) for key, index, reason in probes if key and key in indices[index]),
            (None, "none"),
        )
