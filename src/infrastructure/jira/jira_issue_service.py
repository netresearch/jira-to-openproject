# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Jira issue-domain queries.

Phase 3k of ADR-002 — the final big slice of the jira_client.py
decomposition. The five issue-domain methods (full-project pagination,
single-issue detail extraction, JQL-based batch fetch with its private
helper, and the streaming paginator) move into a focused service.

The service is exposed on ``JiraClient`` as ``self.issues`` and the
client keeps thin delegators so existing call sites continue to work
unchanged. ``get_all_issues_for_project`` in particular is also called
from ``JiraTempoService`` and ``JiraWorklogService`` via
``self._client.get_all_issues_for_project(...)`` — those keep working
because the delegator stays in place.

Like the other Phase 3 services this is HTTP-only — calls go through
the ``jira`` SDK — so there is no Ruby-script escaping to worry about.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import requests

from src.config import logger
from src.infrastructure.jira import CLIENT_NOT_INITIALIZED
from src.infrastructure.jira.issue_pagination import iter_issue_pages
from src.infrastructure.jira.jira_client import (
    JiraApiError,
    JiraConnectionError,
    JiraResourceNotFoundError,
    require_jira,
)
from src.utils.performance_optimizer import rate_limited

if TYPE_CHECKING:
    from jira import Issue

    from src.infrastructure.jira.jira_client import JiraClient

# Maximum number of issue keys per ``search_issues`` call.
#
# URL-length limits vary by server: Apache Tomcat defaults to 8 KB
# (``maxHttpHeaderSize``); Traefik defaults to 64 KB; intermediate proxies may
# impose stricter limits.  Each URL-encoded, double-quoted Jira key —
# e.g. ``%22NRS-4311%22%2C`` — is roughly 25 bytes when percent-encoded.
# 25 keys therefore produce ≈ 625 bytes of JQL argument on top of the
# ~100-byte base URL, staying safely under the lowest common limit.
# 100 keys (the ``BatchProcessor`` default) would produce ≈ 2 500 bytes of
# JQL argument alone, risking rejection on servers with a tighter URL cap.
_FETCH_BATCH_CHUNK_SIZE: int = 25

# An unexpected 401/403 on a chunk (after earlier requests succeeded) is almost
# always a transient session/proxy/WAF blip rather than broken credentials, so
# retry the chunk once with a short backoff before giving up. A persistent auth
# failure simply costs one extra attempt per chunk.
_CHUNK_TRANSIENT_RETRIES: int = 1
_CHUNK_TRANSIENT_RETRY_BACKOFF_SECONDS: float = 2.0


class JiraIssueService:
    """Issue-domain queries for ``JiraClient``."""

    def __init__(self, client: JiraClient) -> None:
        self._client = client
        # ``JiraClient`` uses the module-level ``logger`` from
        # ``src.infrastructure.jira.jira_client`` — pick that up so the service can
        # log through ``self._logger`` like the OpenProject services do.
        from src.infrastructure.jira.jira_client import logger

        self._logger = logger

    # ── reads ────────────────────────────────────────────────────────────

    def get_all_issues_for_project(
        self,
        project_key: str,
        *,
        expand_changelog: bool = True,
    ) -> list[Issue]:
        """Get all issues for a specific project, handling pagination."""
        max_results = 100  # Fetch in batches of 100
        # Surround project key with quotes to handle reserved words
        jql = f'project = "{project_key}" ORDER BY created ASC, key ASC'
        fields = None  # Get all fields
        # Include renderedFields to fetch comments, along with optional changelog
        expand_parts = []
        if expand_changelog:
            expand_parts.append("changelog")
        expand_parts.append("renderedFields")  # Includes comments
        expand = ",".join(expand_parts)

        self._logger.notice("Fetching all issues for project '%s'...", project_key)

        if not self._client.jira:
            msg = CLIENT_NOT_INITIALIZED
            raise JiraConnectionError(msg)

        # Verify project exists
        try:
            # Simple way to check if project exists - will raise exception if not found
            self._client.jira.project(project_key)
        except Exception as e:
            msg = f"Project '{project_key}' not found: {e!s}"
            raise JiraResourceNotFoundError(msg) from e

        def fetch_page(offset: int, size: int) -> list[Issue]:
            return require_jira(self._client.jira).search_issues(
                jql,
                startAt=offset,
                maxResults=size,
                fields=fields,
                expand=expand,
                json_result=False,
            )

        all_issues = list(iter_issue_pages(project_key, fetch_page, max_results))
        self._logger.info(
            "Finished fetching %s issues for project '%s'.",
            len(all_issues),
            project_key,
        )
        return all_issues

    def get_issue_details(self, issue_key: str) -> dict[str, Any]:
        """Get detailed information about a specific issue.

        Args:
            issue_key: The key of the issue to get details for

        Returns:
            A dictionary containing detailed issue information

        Raises:
            JiraResourceNotFoundError: If the issue is not found
            JiraApiError: If the API request fails

        """
        if not self._client.jira:
            msg = CLIENT_NOT_INITIALIZED
            raise JiraConnectionError(msg)

        try:
            issue = self._client.jira.issue(issue_key)

            # Extract basic issue data
            issue_data = {
                "id": issue.id,
                "key": issue.key,
                "summary": issue.fields.summary,
                "description": issue.fields.description,
                "issue_type": {
                    "id": issue.fields.issuetype.id,
                    "name": issue.fields.issuetype.name,
                },
                "status": {
                    "id": issue.fields.status.id,
                    "name": issue.fields.status.name,
                },
                "created": issue.fields.created,
                "updated": issue.fields.updated,
                "assignee": None,
                "reporter": None,
                "comments": [],
                "attachments": [],
            }

            # Add assignee if exists
            if hasattr(issue.fields, "assignee") and issue.fields.assignee:
                issue_data["assignee"] = {
                    "name": issue.fields.assignee.name,
                    "display_name": issue.fields.assignee.displayName,
                }

            # Add reporter if exists
            if hasattr(issue.fields, "reporter") and issue.fields.reporter:
                issue_data["reporter"] = {
                    "name": issue.fields.reporter.name,
                    "display_name": issue.fields.reporter.displayName,
                }

            # Embedded comments lack the audience check used by the content migration.
            if hasattr(issue.fields, "comment") and issue.fields.comment:
                issue_data["comments"] = [
                    {
                        "id": comment.id,
                        "body": comment.body,
                        "author": getattr(comment.author, "displayName", None),
                        "created": comment.created,
                    }
                    for comment in self._client.select_comments_for_migration(issue_key).comments
                ]

            # Add attachments
            if hasattr(issue.fields, "attachment") and issue.fields.attachment:
                issue_data["attachments"] = [
                    {
                        "id": attachment.id,
                        "filename": attachment.filename,
                        "size": attachment.size,
                        "content": attachment.url,
                    }
                    for attachment in issue.fields.attachment
                ]

            return issue_data
        except Exception as e:
            error_msg = f"Failed to get issue details for {issue_key}: {e!s}"
            self._logger.exception(error_msg)
            if "issue does not exist" in str(e).lower() or "issue not found" in str(e).lower():
                msg = f"Issue {issue_key} not found"
                raise JiraResourceNotFoundError(msg) from e
            raise JiraApiError(error_msg) from e

    # ── batch operations ─────────────────────────────────────────────────

    def batch_get_issues(self, issue_keys: list[str]) -> dict[str, Issue]:
        """Retrieve multiple issues in batches for optimal performance."""
        if not issue_keys:
            return {}
        if not self._client.jira:
            msg = CLIENT_NOT_INITIALIZED
            raise JiraConnectionError(msg)

        # ``BatchProcessor.process_batches`` returns a ``list`` of
        # results from each batch — and each batch result is a
        # ``dict[str, Issue]``. Flatten into a single dict so callers
        # see the documented return shape (the pre-extraction code
        # silently returned a ``list[dict]`` typed as ``dict[str,
        # Issue]``).
        batch_results: list[dict[str, Issue]] = self._client.performance_optimizer.batch_processor.process_batches(
            issue_keys,
            self._fetch_issues_batch,
        )
        merged: dict[str, Issue] = {}
        for batch_result in batch_results:
            if isinstance(batch_result, dict):
                merged.update(batch_result)
        return merged

    def _fetch_issues_batch(self, issue_keys: list[str], **kwargs: object) -> dict[str, Issue]:
        """Fetch a batch of issues from Jira API.

        Deduplicates ``issue_keys`` (preserving order), then splits them into
        sub-chunks of at most ``_FETCH_BATCH_CHUNK_SIZE`` keys before building
        the JQL query.  This keeps the ``key in (...)`` clause below the URL
        length limit enforced by Apache Tomcat and reverse proxies (which reject
        an over-long URI with HTTP 414, or 413/400 on some proxies).  A chunk
        that is still rejected as too long is recovered by ``_fetch_single_chunk``
        splitting it further; genuine auth failures (401/403) are reported as
        such rather than misattributed to URL length.
        """
        # Deduplicate while preserving insertion order so the caller's ordering
        # is respected and duplicate keys don't inflate chunk count or JQL size.
        unique_keys = list(dict.fromkeys(k for k in issue_keys if k))
        if not unique_keys:
            return {}

        # Split into URL-safe sub-chunks and merge results.  The loop handles
        # any list size uniformly — no need for a separate single-chunk branch.
        merged: dict[str, Issue] = {}
        for chunk_idx in range(0, len(unique_keys), _FETCH_BATCH_CHUNK_SIZE):
            chunk = unique_keys[chunk_idx : chunk_idx + _FETCH_BATCH_CHUNK_SIZE]
            chunk_result = self._fetch_single_chunk(
                chunk,
                chunk_idx // _FETCH_BATCH_CHUNK_SIZE,
                **kwargs,
            )
            merged.update(chunk_result)

        # Reconcile requested-vs-returned so a dropped chunk is never silent at
        # the batch level (#260).  A genuine 401/403 chunk drop is non-fatal by
        # design (per-chunk WARNING above), but a partial result previously
        # looked complete to callers.  Surface the gap with a single summary so
        # operators can see issues went unfetched.  Note: missing keys can also
        # be issues deleted in Jira (``key in (...)`` JQL omits them silently),
        # so the message names both causes rather than asserting an error.
        missing = [k for k in unique_keys if k not in merged]
        if missing:
            sample = ", ".join(missing[:10])
            self._logger.warning(
                "Issue fetch reconciliation (batch_num=%s): requested %d key(s), received %d; "
                "%d key(s) were not returned by Jira — either deleted in Jira, or dropped by a "
                "fetch error (see the per-chunk warnings above). Missing sample: [%s%s]",
                kwargs.get("batch_num"),
                len(unique_keys),
                len(merged),
                len(missing),
                sample,
                "" if len(missing) <= 10 else ", …",
            )
        return merged

    def _split_oversized_chunk(
        self, issue_keys: list[str], chunk_index: int, status: int, **kwargs: object
    ) -> dict[str, Issue]:
        batch_num = kwargs.get("batch_num")
        first_key, last_key = (issue_keys[0], issue_keys[-1]) if issue_keys else ("?", "?")
        # HTTP 413/414: the request URI is genuinely too long.  Recover by
        # halving the chunk and retrying — the only failure mode where
        # "URL-length" is the honest cause and where data can be reclaimed.
        if len(issue_keys) > 1:
            mid = len(issue_keys) // 2
            self._logger.warning(
                "Chunk too large (HTTP %s): batch_num=%s, chunk_index=%s, keys=[%s..%s];"
                " splitting %d keys into %d+%d and retrying",
                status,
                batch_num,
                chunk_index,
                first_key,
                last_key,
                len(issue_keys),
                mid,
                len(issue_keys) - mid,
            )
            merged: dict[str, Issue] = {}
            merged.update(self._fetch_single_chunk(issue_keys[:mid], chunk_index, **kwargs))
            merged.update(self._fetch_single_chunk(issue_keys[mid:], chunk_index, **kwargs))
            return merged
        # A single key whose URI is still rejected cannot be split further.
        self._logger.warning(
            "Single issue key %s rejected as too large (HTTP %s); skipping it (batch_num=%s, chunk_index=%s)",
            first_key,
            status,
            batch_num,
            chunk_index,
        )
        return {}

    def _fetch_single_chunk(
        self,
        issue_keys: list[str],
        chunk_index: int,
        **kwargs: object,
    ) -> dict[str, Issue]:
        """Fetch one URL-safe chunk of issue keys from the Jira search API.

        Args:
            issue_keys:  The sub-list of keys to fetch (length ≤ ``_FETCH_BATCH_CHUNK_SIZE``).
            chunk_index: Zero-based index of this chunk within the enclosing
                         batch; included in the error log so operators can
                         identify which range of keys failed.
            **kwargs:    Forwarded from :meth:`_fetch_issues_batch`; may contain
                         ``batch_num`` supplied by ``BatchProcessor`` for
                         cross-batch log correlation.

        Returns:
            ``dict[key → Issue]`` for the keys that were found; empty dict on error.

        """
        # Quote each key so a key containing a JQL reserved word /
        # special char (e.g. issue-key collisions with Jira keywords)
        # doesn't break the query. The pre-extraction code joined
        # raw keys, which is fine for vanilla Jira issue keys but
        # fragile for any issue type that allows extended characters.
        quoted_keys = ",".join(f'"{key}"' for key in issue_keys)
        jql = f"key in ({quoted_keys})"
        batch_num = kwargs.get("batch_num")
        first_key, last_key = (issue_keys[0], issue_keys[-1]) if issue_keys else ("?", "?")

        auth_retries = 0
        while True:
            try:
                issues = require_jira(self._client.jira).search_issues(
                    jql,
                    maxResults=len(issue_keys),
                    expand="changelog",
                )
                return {issue.key: issue for issue in issues}
            except Exception as exc:
                status = self._extract_http_status(exc)

                if status in {413, 414}:
                    return self._split_oversized_chunk(issue_keys, chunk_index, status, **kwargs)
                # HTTP 401/403: an unexpected auth failure on a pre-bounded chunk is
                # usually a transient session/proxy/WAF blip — retry once with a short
                # backoff before giving up. NOT a URL-length rejection.
                if status in {401, 403} and auth_retries < _CHUNK_TRANSIENT_RETRIES:
                    auth_retries += 1
                    self._logger.warning(
                        "Chunk fetch hit HTTP %s (auth) for batch_num=%s, chunk_index=%s, keys=[%s..%s];"
                        " retrying once (%d/%d) after %.1fs in case of a transient session/proxy blip",
                        status,
                        batch_num,
                        chunk_index,
                        first_key,
                        last_key,
                        auth_retries,
                        _CHUNK_TRANSIENT_RETRIES,
                        _CHUNK_TRANSIENT_RETRY_BACKOFF_SECONDS,
                    )
                    time.sleep(_CHUNK_TRANSIENT_RETRY_BACKOFF_SECONDS)
                    continue
                location = (batch_num, chunk_index, first_key, last_key)
                if status is None:
                    self._logger.exception("Chunk fetch failed: batch_num=%s, chunk_index=%s, keys=[%s..%s]", *location)
                else:
                    self._log_http_chunk_failure(status, location, auth_retries, len(issue_keys))
                return {}

    def _log_http_chunk_failure(
        self, status: int, location: tuple[object, int, str, str], auth_retries: int, issue_count: int
    ) -> None:
        if status in {401, 403}:
            self._logger.warning(
                "Chunk fetch failed: batch_num=%s, chunk_index=%s, keys=[%s..%s]"
                " — authentication/authorization failure (HTTP %s) after %d retr(y/ies);"
                " these %d issue(s) were NOT fetched. Check Jira credentials/session and re-run.",
                *location,
                status,
                auth_retries,
                issue_count,
            )
        else:
            self._logger.warning(
                "Chunk fetch failed: batch_num=%s, chunk_index=%s, keys=[%s..%s]"
                " — Jira returned HTTP %s; these %d issue(s) were NOT fetched.",
                *location,
                status,
                issue_count,
            )

    @staticmethod
    def _extract_http_status(exc: BaseException) -> int | None:
        """Return the HTTP status code carried by an exception or its cause chain.

        Production surfaces the status in several shapes, all handled here:
        * a jira-lib ``JIRAError`` exposes ``.status_code`` (often on
          ``exc.__cause__`` after ``JiraClient`` re-wraps it ``from`` the cause);
        * a ``requests`` error exposes ``.response.status_code``;
        * ``JiraClient._handle_response`` raises ``JiraAuthenticationError`` /
          ``JiraApiError`` ``from None`` with the status only in the message
          (``"HTTP Error <code>: ..."``) — no attribute and no ``__cause__``.

        ``id()`` tracking guards against cyclic ``__cause__`` chains.
        """
        seen: set[int] = set()
        current: BaseException | None = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            code = getattr(current, "status_code", None)
            if isinstance(code, int):
                return code
            response = getattr(current, "response", None)
            resp_code = getattr(response, "status_code", None) if response is not None else None
            if isinstance(resp_code, int):
                return resp_code
            match = re.search(r"HTTP Error (\d{3})\b", str(current))
            if match:
                return int(match.group(1))
            current = current.__cause__
        return None

    # ── streaming ────────────────────────────────────────────────────────

    @rate_limited()
    def stream_all_issues_for_project(
        self,
        project_key: str,
        fields: str | None = None,
        batch_size: int | None = None,
    ) -> Iterator[Issue]:
        """Stream project issues, respecting the page size negotiated by Jira."""
        if not self._client.jira:
            msg = CLIENT_NOT_INITIALIZED
            raise JiraConnectionError(msg)

        # Use ``is not None`` so a caller-supplied ``batch_size=0`` is
        # respected literally (rather than swapped for the default).
        effective_batch_size = batch_size if batch_size is not None else self._client.batch_size

        # Quote ``project_key`` in JQL so reserved words / special
        # characters in project keys don't break the query — same
        # treatment ``get_all_issues_for_project`` uses.
        jql = f'project = "{project_key}" ORDER BY created ASC, key ASC'

        def fetch_page(offset: int, size: int) -> list[Issue]:
            return require_jira(self._client.jira).search_issues(jql, startAt=offset, maxResults=size, fields=fields)

        yield from iter_issue_pages(project_key, fetch_page, effective_batch_size)

    # ── watchers ─────────────────────────────────────────────────────────

    def _watchers_with_one_retry(self, jira: Any, issue_key: str) -> Any:
        """Read the watchers; an unexpected 401/403 gets one more attempt, as issue chunks do.

        In a full run, single watcher reads were refused with 401 about every 30 minutes while the
        same request succeeded right after, so one retry keeps those watchers.
        """
        for attempt in range(_CHUNK_TRANSIENT_RETRIES + 1):
            try:
                return jira.watchers(issue_key)
            except Exception as exc:
                status = self._extract_http_status(exc)
                if status not in {401, 403} or attempt == _CHUNK_TRANSIENT_RETRIES:
                    raise
                self._logger.warning(
                    "Watcher read of %s refused with HTTP %s; retrying once after %.0fs",
                    issue_key,
                    status,
                    _CHUNK_TRANSIENT_RETRY_BACKOFF_SECONDS,
                )
                time.sleep(_CHUNK_TRANSIENT_RETRY_BACKOFF_SECONDS)
        return None  # unreachable: the last attempt returns or raises

    def get_issue_watchers(self, issue_key: str) -> list[dict[str, Any]]:
        """Get the watchers for a specific Jira issue.

        Args:
            issue_key: The key of the issue to get watchers for (e.g., 'PROJECT-123')

        Returns:
            List of watcher dictionaries

        Raises:
            JiraResourceNotFoundError: If the issue is not found
            JiraApiError: If the API request fails

        """
        if not self._client.jira:
            msg = CLIENT_NOT_INITIALIZED
            raise JiraConnectionError(msg)

        try:
            result = self._watchers_with_one_retry(self._client.jira, issue_key)

            if not result:
                self._logger.debug("No watchers found for issue %s", issue_key)
                return []

            return [
                {
                    "name": getattr(watcher, "name", None),
                    # Server/DC internal user key (e.g. JIRAUSER18400); the user
                    # mapping is keyed by it, so it must be carried for watcher
                    # resolution (#260).
                    "key": getattr(watcher, "key", None),
                    "accountId": getattr(watcher, "accountId", None),
                    "displayName": getattr(watcher, "displayName", None),
                    "emailAddress": getattr(watcher, "emailAddress", None),
                    "active": getattr(watcher, "active", True),
                }
                for watcher in result.watchers
            ]
        except Exception as e:
            error_msg = f"Failed to get watchers for issue {issue_key}: {e!s}"
            self._logger.exception(error_msg)
            if "issue does not exist" in str(e).lower() or "issue not found" in str(e).lower():
                msg = f"Issue {issue_key} not found"
                raise JiraResourceNotFoundError(msg) from e
            raise JiraApiError(error_msg) from e


def _page_retry_reason(exc: Exception) -> str | None:
    """Classify the original Jira SDK or requests failure preserved by the client."""
    cause = (exc.__cause__ or exc) if isinstance(exc, JiraApiError) else exc
    if isinstance(cause, (requests.RequestException, JiraApiError)) or isinstance(
        getattr(cause, "status_code", None), int
    ):
        status = JiraIssueService._extract_http_status(cause)
        if status is not None:
            return "HTTP 429" if status == 429 else None
        if isinstance(cause, (requests.Timeout, requests.ConnectionError)):
            return "transport failure"
    return None


def fetch_issue_page_with_retry(
    jira_client: JiraClient,
    *,
    jql: str,
    start_at: int,
    max_results: int,
    fields: str | None,
    expand: str | None,
    project_key: str,
) -> list[Issue]:
    """Fetch issues with exponential backoff for rate limiting.

    Args:
        jql: JQL query string
        start_at: Starting index for pagination
        max_results: Maximum results per page
        fields: Fields to retrieve
        expand: Expand options
        project_key: Project key for logging

    Returns:
        List of issues for this page

    Raises:
        Exception: If all retries are exhausted

    """
    max_retries = 5
    attempt = 0
    while True:
        logger.debug(
            "Fetching issues for %s: startAt=%s, maxResults=%s (attempt %s)",
            project_key,
            start_at,
            max_results,
            attempt + 1,
        )
        try:
            return require_jira(jira_client.jira).search_issues(
                jql,
                startAt=start_at,
                maxResults=max_results,
                fields=fields,
                expand=expand,
                json_result=False,
            )
        except Exception as exc:
            reason = _page_retry_reason(exc)
            if reason is None or attempt >= max_retries:
                if isinstance(exc, (requests.RequestException, JiraApiError)):
                    raise
                msg = f"Failed to get issues page for project {project_key} at startAt={start_at}: {exc!s}"
                logger.exception(msg)
                raise JiraApiError(msg) from exc
            delay = 2**attempt
            attempt += 1
            logger.warning(
                "Retrying Jira page for %s at startAt=%s after %ss (retry %s/%s, %s)",
                project_key,
                start_at,
                delay,
                attempt,
                max_retries,
                reason,
            )
            time.sleep(delay)
