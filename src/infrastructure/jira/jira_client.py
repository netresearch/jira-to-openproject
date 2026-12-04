# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Jira API client for the migration project.

Provides a clean, exception-based interface for Jira resource access.
Enhanced with performance optimizations including batch operations,
caching, and parallel processing.
"""

from __future__ import annotations

import importlib
import importlib.util
import site
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from requests import Response

if TYPE_CHECKING:
    from jira import JIRA, Issue
    from jira.exceptions import JIRAError as AtlassianJIRAError
    from jira.resilientsession import ResilientSession

    from src.infrastructure.jira.comment_audience import CommentSelection
else:
    # At runtime, avoid importing jira to prevent stub issues
    AtlassianJIRAError = Exception  # type: ignore[misc,assignment]
from src import config
from src.config import logger
from src.infrastructure.jira import CLIENT_NOT_INITIALIZED
from src.utils.config_validation import ConfigurationValidationError, SecurityValidator
from src.utils.performance_optimizer import (
    PerformanceOptimizer,
)
from src.utils.rate_limiter import create_jira_rate_limiter

HTTP_OK = 200
HTTP_BAD_REQUEST_MIN = 400
HTTP_NOT_FOUND = 404


class JiraError(Exception):
    """Base exception for all Jira client errors."""


class JiraConnectionError(JiraError):
    """Error when connection to Jira server fails."""


class JiraAuthenticationError(JiraError):
    """Error when authentication to Jira fails."""


class JiraApiError(JiraError):
    """Error when Jira API returns an error response."""


class JiraResourceNotFoundError(JiraError):
    """Error when a requested Jira resource is not found."""


class JiraCaptchaError(JiraError):
    """Error when Jira requires CAPTCHA resolution."""


class JiraServiceUnavailableError(JiraError):
    """A Jira endpoint returned a non-JSON response.

    Causes vary across deployments:

    * The plugin or endpoint is not installed (e.g. Tempo Timesheets /
      Tempo Accounts missing on Jira Server) — the URL falls through to
      Jira's HTML "page not found" view or a catch-all action.
    * Authentication failed and Jira returned the login page at HTTP 200
      instead of HTTP 401.
    * A reverse proxy in front of Jira intercepted the request and
      returned its own HTML page.
    * A CAPTCHA or WebSudo challenge is active.

    j2o callers that depend on optional services (e.g. Tempo, project
    roles) should catch this exception and skip cleanly rather than
    fail the whole migration component.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def http_status_from_error(error: BaseException | None) -> int | None:
    """Read the HTTP status from a client, SDK or requests exception and its causes."""
    while error is not None:
        status = getattr(error, "status_code", None)
        if status is None:
            status = getattr(getattr(error, "response", None), "status_code", None)
        if status is not None:
            return int(status)
        error = error.__cause__
    return None


def jira_session(jira: JIRA | None) -> ResilientSession:
    """Return the HTTP session of a connected ``JIRA`` client.

    The SDK's ``JIRA.close()`` sets the session to ``None``; a missing client or a
    closed session raises :class:`JiraConnectionError` instead of an ``AttributeError``.
    """
    session = None if jira is None else jira._session
    if session is None:
        raise JiraConnectionError(CLIENT_NOT_INITIALIZED)
    return session


def require_jira(jira: JIRA | None) -> JIRA:
    """Return the connected ``JIRA`` client, or raise :class:`JiraConnectionError` when there is none."""
    if jira is None:
        raise JiraConnectionError(CLIENT_NOT_INITIALIZED)
    return jira


def _header_value(response: Response, name: str) -> str | None:
    """Case-insensitive header lookup tolerant of mock-style test doubles.

    ``requests.structures.CaseInsensitiveDict`` already handles case folding
    in production, but tests and alternative environments sometimes pass a
    plain ``dict`` with lowercase keys (or a Mock that doesn't implement
    ``.get()`` at all). Walk the mapping ourselves to stay robust across
    both paths.
    """
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target and isinstance(value, str):
            return value
    return None


def _looks_like_html(response: Response) -> bool:
    """Return ``True`` when a response body is HTML/XML rather than JSON.

    Two heuristics, OR-ed:

    * ``Content-Type`` header contains ``html`` (case-insensitive).
    * Body — after stripping leading whitespace — starts with ``<``.

    The second heuristic catches misconfigured servers that send
    ``text/plain`` or even ``application/json`` with an HTML body.
    """
    raw_ctype = _header_value(response, "Content-Type")
    ctype = raw_ctype.lower() if raw_ctype else ""
    if "html" in ctype:
        return True
    body = getattr(response, "text", "")
    if not isinstance(body, str):
        return False
    return body.lstrip().startswith("<")


def _assert_json_response(response: Response, *, path: str) -> None:
    """Raise ``JiraServiceUnavailableError`` when a response is not JSON.

    Use this before calling ``response.json()`` on responses from optional
    Jira endpoints (Tempo, project roles, etc.) so the caller gets a typed
    signal it can handle as "skip cleanly" instead of a downstream
    ``json.JSONDecodeError``.
    """
    if not _looks_like_html(response):
        return
    ctype = _header_value(response, "Content-Type") or "unknown"
    msg = (
        f"Jira endpoint {path} returned a non-JSON response "
        f"(HTTP {response.status_code}, Content-Type {ctype!r}). "
        "Likely causes: the plugin or endpoint is not installed; "
        "authentication failed and Jira returned the login page; "
        "a reverse proxy intercepted the request; or a CAPTCHA / "
        "WebSudo challenge is active."
    )
    raise JiraServiceUnavailableError(msg, status_code=response.status_code)


def _remove_local_jira_stub() -> None:
    filename = getattr(sys.modules.get("jira"), "__file__", None)
    if not filename:
        return
    local_stub = Path(__file__).resolve().parents[3] / "jira" / "__init__.py"
    if Path(filename).resolve() == local_stub.resolve():
        modules = [key for key in sys.modules if key == "jira" or key.startswith("jira.")]
        for key in modules:
            sys.modules.pop(key, None)


def _jira_package_locations() -> list[Path]:
    locations = []
    with suppress(AttributeError, OSError):
        locations.extend(Path(item) for item in site.getsitepackages())
    with suppress(AttributeError, OSError):
        location = site.getusersitepackages()
        if location:
            locations.append(Path(location))
    return locations


def _import_real_jira_module() -> Any:
    """Prefer the installed SDK when the repository's test stub shadows its package."""
    try:
        _remove_local_jira_stub()
        for base in _jira_package_locations():
            path = base / "jira" / "__init__.py"
            if not path.is_file():
                continue
            spec = importlib.util.spec_from_file_location("jira", str(path))
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules["jira"] = module
            spec.loader.exec_module(module)
            if hasattr(module, "JIRA"):
                return module
    except ImportError, AttributeError, OSError:
        logger.debug("Could not locate the installed Jira SDK; trying its normal import path", exc_info=True)
    return importlib.import_module("jira")


class JiraClient:
    """Jira client for API interactions.

    Provides a clean, exception-based interface for interacting with the Jira API,
    including project/issue operations and Tempo plugin integration.

    Instead of returning empty lists or None on failure, methods will raise appropriate
    exceptions that can be caught and handled by the caller.
    """

    def __init__(self, **kwargs: object) -> None:
        """Initialize the Jira client with proper exception handling and performance optimizations."""
        # Get connection details from config
        self.jira_url: str = config.jira_config.get("url", "")
        self.jira_username: str = config.jira_config.get("username", "")
        self.jira_token: str = config.jira_config.get("api_token", "")
        self.verify_ssl: bool = config.jira_config.get("verify_ssl", True)

        # Validate required configuration
        if not self.jira_url:
            msg = "Jira URL is required"
            raise ValueError(msg)
        if not self.jira_token:
            msg = "Jira API token is required"
            raise ValueError(msg)

        # ScriptRunner configuration
        self.scriptrunner_enabled = config.jira_config.get("scriptrunner", {}).get(
            "enabled",
            False,
        )
        self.scriptrunner_custom_field_options_endpoint = config.jira_config.get(
            "scriptrunner",
            {},
        ).get(
            "custom_field_options_endpoint",
            "",
        )

        # Initialize client
        self.jira: JIRA | None = None

        # Initialize rate limiter
        self.rate_limiter = create_jira_rate_limiter()
        self.request_count = 0
        self.period_start = time.time()
        self.base_url = self.jira_url.rstrip("/")

        # Cache fields
        self.project_cache: list[dict[str, Any]] | None = None
        self.issue_type_cache: list[dict[str, Any]] | None = None
        self.field_options_cache: dict[str, Any] = {}

        # ===== PERFORMANCE OPTIMIZER SETUP =====
        # Validate performance configuration parameters using SecurityValidator.
        # Without allow_none it never returns None, and NUMERIC_BOUNDS coerces these names to int.
        try:
            cache_size = cast(
                "int",
                SecurityValidator.validate_numeric_parameter("cache_size", kwargs.get("cache_size", 2000)),
            )
            cache_ttl = cast(
                "int",
                SecurityValidator.validate_numeric_parameter("cache_ttl", kwargs.get("cache_ttl", 1800)),
            )
            batch_size = cast(
                "int",
                SecurityValidator.validate_numeric_parameter("batch_size", kwargs.get("batch_size", 100)),
            )
            max_workers = cast(
                "int",
                SecurityValidator.validate_numeric_parameter("max_workers", kwargs.get("max_workers", 15)),
            )
            rate_limit = cast(
                "int",
                SecurityValidator.validate_numeric_parameter("rate_limit_per_sec", kwargs.get("rate_limit", 15.0)),
            )

            # Validate resource allocation to prevent system overload
            SecurityValidator.validate_resource_allocation(
                batch_size,
                max_workers,
                2048,
            )  # 2GB memory limit

        except ConfigurationValidationError:
            logger.exception("JiraClient configuration validation failed")
            raise

        # Initialize performance optimizer with validated parameters
        self.performance_optimizer = PerformanceOptimizer(
            cache_size=cache_size,
            cache_ttl=cache_ttl,
            batch_size=batch_size,
            max_workers=max_workers,
            rate_limit=rate_limit,
        )

        self.batch_size = batch_size
        self.parallel_workers = max_workers

        # Service composition (Phases 3a–3j of ADR-002 — see ADR for the
        # decomposition plan).
        from src.infrastructure.jira.jira_agile_service import JiraAgileService
        from src.infrastructure.jira.jira_field_service import JiraFieldService
        from src.infrastructure.jira.jira_group_service import JiraGroupService
        from src.infrastructure.jira.jira_issue_service import JiraIssueService
        from src.infrastructure.jira.jira_project_service import JiraProjectService
        from src.infrastructure.jira.jira_reporting_service import JiraReportingService
        from src.infrastructure.jira.jira_search_service import JiraSearchService
        from src.infrastructure.jira.jira_tempo_service import JiraTempoService
        from src.infrastructure.jira.jira_user_service import JiraUserService
        from src.infrastructure.jira.jira_workflow_service import JiraWorkflowService
        from src.infrastructure.jira.jira_worklog_service import JiraWorklogService

        self.projects = JiraProjectService(self)
        self.workflows = JiraWorkflowService(self)
        self.agile = JiraAgileService(self)
        self.users = JiraUserService(self)
        self.worklogs = JiraWorklogService(self)
        self.tempo = JiraTempoService(self)
        self.groups = JiraGroupService(self)
        self.reporting = JiraReportingService(self)
        self.search = JiraSearchService(self)
        self.fields = JiraFieldService(self)
        self.issues = JiraIssueService(self)

        # Connect to Jira
        self._connect()
        self._patch_jira_client()

    def _connect(self) -> None:
        """Connect to the Jira API.

        Raises:
            JiraConnectionError: If connection to Jira server fails
            JiraAuthenticationError: If authentication fails

        """
        connection_errors = []

        jira_mod = _import_real_jira_module()

        # Try to connect using token auth (Jira Cloud and Server PAT)
        try:
            logger.info("Attempting to connect to Jira using token authentication")
            self.jira = jira_mod.JIRA(
                server=self.jira_url,
                token_auth=self.jira_token,
                options={"verify": self.verify_ssl},
            )
            server_info = self.jira.server_info()
            logger.success(
                "Successfully connected to Jira server: %s (%s)",
                server_info.get("baseUrl"),
                server_info.get("version"),
            )
            # Explicit auth verification: /rest/api/2/myself must be 200 for valid PAT
            try:
                resp = self.jira._session.get(f"{self.base_url}/rest/api/2/myself")
                if resp.status_code != HTTP_OK:
                    logger.error(
                        "Auth verification failed on /myself: HTTP %s, headers=%s",
                        resp.status_code,
                        {k: v for k, v in resp.headers.items() if k.lower() in ("www-authenticate", "x-ausername")},
                    )
                    auth_msg = f"/myself auth check failed with HTTP {resp.status_code}"
                    raise JiraAuthenticationError(auth_msg)
                logger.info("Auth verification successful on /myself")
            except JiraAuthenticationError:
                raise
            except Exception as e:
                logger.warning("Auth verification error on /myself: %s", e)
            return
        except Exception as e:
            error_msg = f"Token authentication failed: {e!s}"
            logger.warning(error_msg)
            connection_errors.append(error_msg)

        # Try basic authentication
        try:
            self.jira = jira_mod.JIRA(
                server=self.jira_url,
                basic_auth=(self.jira_username, self.jira_token),
                options={"verify": self.verify_ssl},
            )
            self._patch_jira_client()
            logger.debug(
                "Successfully connected using basic authentication",
            )
            return
        except Exception as e2:
            error_msg = f"Basic authentication failed: {e2!s}"
            logger.warning(error_msg)
            connection_errors.append(error_msg)

        # If all methods failed, raise exception with details
        error_details = "; ".join(connection_errors)
        logger.error(
            "All authentication methods failed for Jira connection to %s",
            self.jira_url,
        )
        msg = f"Failed to authenticate with Jira: {error_details}"
        raise JiraAuthenticationError(msg) from None

    def get_projects(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.projects.get_projects``."""
        return self.projects.get_projects()

    def get_issue_types(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.projects.get_issue_types``."""
        return self.projects.get_issue_types()

    def get_all_issues_for_project(
        self,
        project_key: str,
        *,
        expand_changelog: bool = True,
    ) -> list[Issue]:
        """Thin delegator over ``self.issues.get_all_issues_for_project``."""
        return self.issues.get_all_issues_for_project(
            project_key,
            expand_changelog=expand_changelog,
        )

    def get_issue_details(self, issue_key: str) -> dict[str, Any]:
        """Thin delegator over ``self.issues.get_issue_details``."""
        return self.issues.get_issue_details(issue_key)

    def get_users(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.users.get_users``."""
        return self.users.get_users()

    def get_user_info(self, user_key: str) -> dict[str, Any] | None:
        """Thin delegator over ``self.users.get_user_info``."""
        return self.users.get_user_info(user_key)

    def download_user_avatar(self, avatar_url: str) -> tuple[bytes, str] | None:
        """Thin delegator over ``self.users.download_user_avatar``."""
        return self.users.download_user_avatar(avatar_url)

    def get_groups(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.groups.get_groups``."""
        return self.groups.get_groups()

    def get_group_members(self, group_name: str) -> list[dict[str, Any]]:
        """Thin delegator over ``self.groups.get_group_members``."""
        return self.groups.get_group_members(group_name)

    def get_project_roles(self, project_key: str) -> list[dict[str, Any]]:
        """Thin delegator over ``self.projects.get_project_roles``."""
        return self.projects.get_project_roles(project_key)

    def get_project_permission_scheme(self, project_key: str) -> dict[str, Any]:
        """Thin delegator over ``self.projects.get_project_permission_scheme``."""
        return self.projects.get_project_permission_scheme(project_key)

    def get_issue_count(self, project_key: str) -> int:
        """Thin delegator over ``self.search.get_issue_count``."""
        return self.search.get_issue_count(project_key)

    def select_comments_for_migration(self, issue_key: str) -> CommentSelection:
        from src.infrastructure.jira.comment_audience import select_comments

        return select_comments(self, issue_key)

    def get_issue_watchers(self, issue_key: str) -> list[dict[str, Any]]:
        """Thin delegator over ``self.issues.get_issue_watchers``."""
        return self.issues.get_issue_watchers(issue_key)

    def get_all_statuses(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.search.get_all_statuses``."""
        return self.search.get_all_statuses()

    def get_priorities(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.search.get_priorities``."""
        return self.search.get_priorities()

    def get_issue_remote_links(self, issue_key: str) -> list[dict[str, Any]]:
        """The remote links of an issue; a Jira search never returns them (#501)."""
        links = self._make_request(f"/rest/api/2/issue/{quote(issue_key, safe='')}/remotelink").json()
        if not isinstance(links, list) or not all(isinstance(link, dict) for link in links):
            msg = f"Malformed remote links of {issue_key}"
            raise JiraApiError(msg)
        return links

    def get_issue_simpletasks(self, issue_key: str) -> list[dict[str, Any]]:
        """Read the same issue-scoped task list as the Jira Software sidebar."""
        return self._make_request("/rest/tasklist/1.0/tasks", params={"issue": issue_key}).json()

    def get_issue_property(self, issue_key: str, property_key: str) -> dict[str, Any] | None:
        """Thin delegator over ``self.fields.get_issue_property``."""
        return self.fields.get_issue_property(issue_key, property_key)

    def _check_captcha_header(self, response: Response) -> None:
        # Check for CAPTCHA challenge header
        if "X-Authentication-Denied-Reason" in response.headers:
            header_value = response.headers["X-Authentication-Denied-Reason"]
            if "CAPTCHA_CHALLENGE" in header_value:
                # Extract login URL if present
                login_url = self.jira_url + "/login.jsp"  # Default
                if "; login-url=" in header_value:
                    login_url = header_value.split("; login-url=")[1].strip()

                error_msg = (
                    f"CAPTCHA challenge detected. Please open {login_url} in your web "
                    f"browser, log in to resolve the CAPTCHA, and then restart the application"
                )
                logger.error("CAPTCHA challenge detected from Jira!")
                logger.error(
                    "Please open %s in your web browser and log in to resolve the CAPTCHA challenge",
                    login_url,
                )
                logger.debug("Jira client request count: %s", self.request_count)

                raise JiraCaptchaError(error_msg)

    def _handle_response(self, response: Response) -> None:
        """Check response for CAPTCHA challenge and raise appropriate exception if found.

        Args:
            response: The HTTP response to check

        Raises:
            JiraCaptchaError: If a CAPTCHA challenge is detected

        """
        self._check_captcha_header(response)
        # Check for other error responses
        if response.status_code >= HTTP_BAD_REQUEST_MIN:
            # If the body is HTML, the endpoint itself is unavailable (missing
            # plugin, reverse-proxy interception, login page returned with
            # a 4xx, CAPTCHA / WebSudo). Hand callers a typed signal they
            # can treat as "skip cleanly" instead of a misleading
            # status-specific exception (JiraResourceNotFoundError on 404
            # was the production path the test fixture's stubbed
            # `_make_request` happened to bypass).
            if _looks_like_html(response):
                ctype = _header_value(response, "Content-Type") or "unknown"
                msg = (
                    f"Jira returned a non-JSON response (HTTP "
                    f"{response.status_code}, Content-Type {ctype!r}). "
                    "Likely causes: the plugin or endpoint is not "
                    "installed; authentication failed and Jira returned "
                    "the login page; a reverse proxy intercepted the "
                    "request; or a CAPTCHA / WebSudo challenge is active."
                )
                raise JiraServiceUnavailableError(msg, status_code=response.status_code) from None

            error_msg = f"HTTP Error {response.status_code}: {response.reason}"
            try:
                error_json = response.json()
                if "errorMessages" in error_json:
                    error_msg = f"{error_msg} - {', '.join(error_json['errorMessages'])}"
                elif "errors" in error_json:
                    error_msg = f"{error_msg} - {error_json['errors']}"
            except Exception:
                pass

            if response.status_code == HTTP_NOT_FOUND:
                raise JiraResourceNotFoundError(error_msg) from None
            if response.status_code in {401, 403}:
                raise JiraAuthenticationError(error_msg) from None
            raise JiraApiError(error_msg) from None

    def get_status_categories(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.search.get_status_categories``."""
        return self.search.get_status_categories()

    def get_field_metadata(self, field_id: str) -> dict[str, Any]:
        """Thin delegator over ``self.fields.get_field_metadata``."""
        return self.fields.get_field_metadata(field_id)

    def get_custom_fields(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.fields.get_custom_fields``."""
        return self.fields.get_custom_fields()

    def _patch_jira_client(self) -> None:
        """Patch the JIRA client to catch CAPTCHA challenges.

        This adds CAPTCHA detection to all API requests made through the JIRA library.
        """
        if not self.jira:
            msg = "Cannot patch JIRA client: No active connection"
            raise JiraConnectionError(msg)

        # Store original _session.request method
        session = jira_session(self.jira)
        original_request = session.request

        # Create patched method that checks for CAPTCHA
        def patched_request(method: str, url: str, **kwargs: Any) -> Response:
            try:
                self.request_count += 1
                # dump requestcount
                logger.debug("Jira client request count: %s", self.request_count)
                response = original_request(method, url, **kwargs)

                # Check for CAPTCHA or other errors
                self._handle_response(response)

                return response
            except (
                JiraCaptchaError,
                JiraAuthenticationError,
                JiraResourceNotFoundError,
                JiraServiceUnavailableError,
            ):
                raise  # Re-raise specific exceptions
            except Exception as e:
                msg = f"Error during API request to {url}: {e!s}"
                raise JiraApiError(msg) from e

        # Replace the method with our patched version
        session.request = patched_request  # ty: ignore[invalid-assignment]  # deliberate instance-level monkeypatch of the bound method
        logger.debug("JIRA client patched to handle errors and CAPTCHA challenges")

    def _make_request(
        self,
        path: str,
        method: str = "GET",
        content_type: str = "application/json",
        **kwargs: Any,
    ) -> Response:
        """Make API requests with proper error handling and CAPTCHA detection.

        Args:
            path: API path relative to base_url
            method: HTTP method (GET, POST, etc.)
            content_type: Content type for request headers
            **kwargs: Additional arguments to pass to jira._session.request

        Returns:
            Response object if successful

        Raises:
            JiraConnectionError: If client is not initialized or connection fails
            JiraApiError: If the API request fails
            JiraCaptchaError: If a CAPTCHA challenge is detected

        """
        if not self.jira:
            msg = "Jira client is not initialized"
            raise JiraConnectionError(msg)

        # Construct full URL
        url = f"{self.base_url}{path}"

        # Add content headers if requested
        headers = {}
        if content_type:
            headers.update(
                {
                    "Content-Type": content_type,
                    "Accept": content_type,
                },
            )

        # Add any headers passed in kwargs
        if "headers" in kwargs:
            headers.update(kwargs.pop("headers"))

        try:
            return jira_session(self.jira).request(method, url, headers=headers, **kwargs)

            # If we got here, we've passed the CAPTCHA check in patched_request
        except (
            JiraCaptchaError,
            JiraAuthenticationError,
            JiraResourceNotFoundError,
            JiraApiError,
            JiraServiceUnavailableError,
        ):
            raise  # Re-raise specific exceptions
        except Exception as e:
            msg = f"Error during API request to {url}: {e!s}"
            raise JiraConnectionError(msg) from e

    # Tempo API methods
    def get_tempo_accounts(self, *, expand: bool = False) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_accounts``."""
        return self.tempo.get_tempo_accounts(expand=expand)

    def get_tempo_customers(self) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_customers``."""
        return self.tempo.get_tempo_customers()

    def get_tempo_account_links_for_project(
        self,
        project_id: int,
    ) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_account_links_for_project``."""
        return self.tempo.get_tempo_account_links_for_project(project_id)

    def get_issue_link_types(self) -> list[dict[str, Any]]:
        """Delegate to ``self.worklogs.get_issue_link_types``."""
        return self.worklogs.get_issue_link_types()

    def get_work_logs_for_issue(self, issue_key: str, level_id: str | None = None) -> list[dict[str, Any]]:
        """Delegate to ``self.worklogs.get_work_logs_for_issue``; ``level_id`` names the required level."""
        if level_id is None:
            return self.worklogs.get_work_logs_for_issue(issue_key)
        return self.worklogs.get_work_logs_for_issue(issue_key, level_id)

    def get_all_work_logs_for_project(
        self,
        project_key: str,
        *,
        include_empty: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """Delegate to ``self.worklogs.get_all_work_logs_for_project``."""
        return self.worklogs.get_all_work_logs_for_project(
            project_key,
            include_empty=include_empty,
        )

    def get_work_log_details(self, issue_key: str, work_log_id: str) -> dict[str, Any]:
        """Delegate to ``self.worklogs.get_work_log_details``."""
        return self.worklogs.get_work_log_details(issue_key, work_log_id)

    def get_tempo_work_logs(
        self,
        *,
        issue_key: str | None = None,
        project_key: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        user_key: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_work_logs``."""
        return self.tempo.get_tempo_work_logs(
            issue_key=issue_key,
            project_key=project_key,
            date_from=date_from,
            date_to=date_to,
            user_key=user_key,
            limit=limit,
        )

    def get_tempo_work_attributes(self) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_work_attributes``."""
        return self.tempo.get_tempo_work_attributes()

    # ---------------------------------------------------------------------- #
    # Workflow configuration helpers                                        #
    # ---------------------------------------------------------------------- #

    def get_workflow_schemes(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.workflows.get_workflow_schemes``."""
        return self.workflows.get_workflow_schemes()

    def get_workflow_transitions(self, workflow_name: str) -> list[dict[str, Any]]:
        """Thin delegator over ``self.workflows.get_workflow_transitions``."""
        return self.workflows.get_workflow_transitions(workflow_name)

    def get_workflow_statuses(self, workflow_name: str) -> list[dict[str, Any]]:
        """Thin delegator over ``self.workflows.get_workflow_statuses``."""
        return self.workflows.get_workflow_statuses(workflow_name)

    # ---------------------------------------------------------------------- #
    # Jira Software (Agile) helpers                                         #
    # ---------------------------------------------------------------------- #

    def get_boards(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.agile.get_boards``."""
        return self.agile.get_boards()

    def get_boards_for_project(self, project_key: str) -> list[dict[str, Any]]:
        """List boards associated with the selected Jira project."""
        return self.agile.get_boards_for_project(project_key)

    def get_board_projects(self, board_id: int) -> list[dict[str, Any]]:
        """Return projects covered by the board."""
        return self.agile.get_board_projects(board_id)

    def get_board_issue_keys(self, board_id: int, project_key: str) -> list[str]:
        """List the board's visible issues within one project."""
        return self.agile.get_board_issue_keys(board_id, project_key)

    def get_board_configuration(self, board_id: int) -> dict[str, Any]:
        """Thin delegator over ``self.agile.get_board_configuration``."""
        return self.agile.get_board_configuration(board_id)

    def get_board_sprints(self, board_id: int) -> list[dict[str, Any]]:
        """Thin delegator over ``self.agile.get_board_sprints``."""
        return self.agile.get_board_sprints(board_id)

    # ---------------------------------------------------------------------- #
    # Reporting helpers (filters & dashboards)                               #
    # ---------------------------------------------------------------------- #

    def get_filters(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.reporting.get_filters``."""
        return self.reporting.get_filters()

    def get_dashboards(self) -> list[dict[str, Any]]:
        """Thin delegator over ``self.reporting.get_dashboards``."""
        return self.reporting.get_dashboards()

    def get_dashboard_details(self, dashboard_id: int) -> dict[str, Any]:
        """Thin delegator over ``self.reporting.get_dashboard_details``."""
        return self.reporting.get_dashboard_details(dashboard_id)

    def get_tempo_all_work_logs_for_project(
        self,
        project_key: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_all_work_logs_for_project``."""
        return self.tempo.get_tempo_all_work_logs_for_project(
            project_key,
            date_from=date_from,
            date_to=date_to,
        )

    def get_tempo_work_log_by_id(self, tempo_worklog_id: str) -> dict[str, Any]:
        """Delegate to ``self.tempo.get_tempo_work_log_by_id``."""
        return self.tempo.get_tempo_work_log_by_id(tempo_worklog_id)

    def get_tempo_user_work_logs(
        self,
        user_key: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_user_work_logs``."""
        return self.tempo.get_tempo_user_work_logs(
            user_key,
            date_from=date_from,
            date_to=date_to,
        )

    def get_tempo_time_entries(
        self,
        project_keys: list[str] | None = None,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        user_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate to ``self.tempo.get_tempo_time_entries``."""
        return self.tempo.get_tempo_time_entries(
            project_keys,
            date_from=date_from,
            date_to=date_to,
            user_key=user_key,
        )

    # ===== ENHANCED PERFORMANCE FEATURES =====

    def get_performance_stats(self) -> dict[str, Any]:
        """Get comprehensive performance statistics."""
        return self.performance_optimizer.get_comprehensive_stats()

    # ===== BATCH OPERATIONS =====

    def batch_get_issues(self, issue_keys: list[str]) -> dict[str, Issue]:
        """Thin delegator over ``self.issues.batch_get_issues``."""
        return self.issues.batch_get_issues(issue_keys)

    def batch_get_projects(self, project_keys: list[str]) -> dict[str, dict]:
        """Thin delegator over ``self.projects.batch_get_projects``."""
        return self.projects.batch_get_projects(project_keys)

    def stream_all_issues_for_project(
        self,
        project_key: str,
        fields: str | None = None,
        batch_size: int | None = None,
    ) -> Iterator[Issue]:
        """Thin delegator over ``self.issues.stream_all_issues_for_project``."""
        return self.issues.stream_all_issues_for_project(
            project_key,
            fields=fields,
            batch_size=batch_size,
        )

    def batch_get_users_by_keys(self, user_keys: list[str]) -> dict[str, dict]:
        """Thin delegator over ``self.users.batch_get_users_by_keys``."""
        return self.users.batch_get_users_by_keys(user_keys)

    def get_project_metadata_enhanced(self, project_key: str) -> dict[str, Any]:
        """Thin delegator over ``self.projects.get_project_metadata_enhanced``."""
        return self.projects.get_project_metadata_enhanced(project_key)
