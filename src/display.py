# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Centralized display utilities for console output and progress tracking.

Provides standardized progress bars and logging displays using rich.
"""

import logging
import time
from collections import deque
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import Protocol, TypeVar, cast

from rich.console import Console
from rich.live import Live
from rich.logging import RichHandler
from rich.panel import Panel
from rich.progress import BarColumn, Progress, TextColumn
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

T = TypeVar("T")


# Define Protocol for extended Logger with success and notice methods
class ExtendedLogger(Protocol):
    """Extended logger protocol with success and notice methods."""

    def debug(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log a debug message."""

    def info(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log an info message."""

    def warning(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log a warning message."""

    def error(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log an error message."""

    def critical(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log a critical message."""

    def success(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log a success message."""

    def notice(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log a notice message."""

    def exception(self, msg: str, *args: object, **kwargs: object) -> None:
        """Log an exception with traceback."""

    def isEnabledFor(self, level: int) -> bool:  # noqa: N802  # mirrors logging.Logger.isEnabledFor
        """Return whether a message of ``level`` would be processed."""


# Create a custom theme for logging
LOGGING_THEME = Theme(
    {
        "logging.level.debug": "dim",
        "logging.level.info": "blue",
        "logging.level.notice": "cyan",  # New NOTICE level styling
        "logging.level.warning": "bold yellow",
        "logging.level.error": "bold red",
        "logging.level.critical": "bold red on white",
        "logging.level.success": "bold green",
    },
)

# Global console instance with theme
console = Console(theme=LOGGING_THEME)

# Set up a rich handler for logging
rich_handler = RichHandler(
    console=console,
    rich_tracebacks=True,
    tracebacks_show_locals=False,
    markup=False,
    show_time=True,
    show_level=True,
    enable_link_path=True,
    log_time_format="[%X.%f]",
)

# Idempotent logging configuration guard
_LOGGING_CONFIGURED: bool = False
_LOGGER: logging.Logger | None = None
_LOG_LEVEL_NUM: int | None = None


def _numeric_log_level(level: str) -> int:
    name = level.upper()
    if name == "NOTICE":
        return 21
    if name == "SUCCESS":
        return 25
    return getattr(logging, name, logging.INFO)


# Define a success method for the logger
def _log_success(
    self: logging.Logger,
    message: str,
    *args: object,
    **kwargs: object,
) -> None:
    if self.isEnabledFor(25):
        existing_extra = kwargs.get("extra")
        extra_mapping: dict[str, object] = {}
        if isinstance(existing_extra, dict):
            extra_mapping.update(existing_extra)  # type: ignore[arg-type]
        extra_mapping["markup"] = True
        self._log(25, f"[success]{message}[/]", args, extra=extra_mapping, stacklevel=2)


# Define a notice method for the logger (less prominent than INFO)
def _log_notice(
    self: logging.Logger,
    message: str,
    *args: object,
    **kwargs: object,
) -> None:
    if self.isEnabledFor(21):
        existing_extra = kwargs.get("extra")
        extra_mapping: dict[str, object] = {}
        if isinstance(existing_extra, dict):
            extra_mapping.update(existing_extra)  # type: ignore[arg-type]
        extra_mapping["markup"] = True
        self._log(21, message, args, extra=extra_mapping, stacklevel=2)


def configure_logging(
    level: str = "INFO",
    log_file: Path | None = None,
) -> ExtendedLogger:
    """Configure logging with rich formatting.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        log_file: Optional path to a log file

    Returns:
        Configured logger instance

    """
    # If already configured, return the existing logger without reconfiguring
    global _LOGGING_CONFIGURED, _LOGGER, _LOG_LEVEL_NUM  # noqa: PLW0603
    if _LOGGING_CONFIGURED and _LOGGER is not None:
        # If already configured but requested level differs, upgrade/downgrade levels dynamically
        # This fixes cases where an early import configured INFO before config sets DEBUG
        try:
            current_root = logging.getLogger()
            current_level = current_root.getEffectiveLevel()
        except Exception:
            current_level = logging.INFO

        # Compute requested numeric level (including custom levels)
        requested_level = _numeric_log_level(level)

        # Never downgrade. Only upgrade verbosity (e.g., INFO -> DEBUG)
        if requested_level < current_level:
            current_root.setLevel(requested_level)
            for h in current_root.handlers:
                with suppress(Exception):
                    h.setLevel(requested_level)
            _LOG_LEVEL_NUM = requested_level
        return cast("ExtendedLogger", _LOGGER)

    # Define custom log levels first
    # Create a special success level (between INFO and WARNING)
    logging.addLevelName(25, "SUCCESS")

    # Create a NOTICE level (between INFO and DEBUG)
    logging.addLevelName(21, "NOTICE")

    # Get the numeric logging level - now we support our custom levels too
    numeric_level = _numeric_log_level(level)

    # Create handlers list starting with the rich handler
    handlers: list[logging.Handler] = [rich_handler]

    # Add a file handler if a log file path is provided
    if log_file:
        # Create directory for log file if it doesn't exist
        log_dir = log_file.parent
        if log_dir and not log_dir.exists():
            log_dir.mkdir(parents=True, exist_ok=True)

        # Create a file handler with a more detailed format for the log file
        file_format = logging.Formatter(
            "%(asctime)s.%(msecs)03d - %(name)s - %(levelname)s - %(message)s",
        )
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(file_format)
        file_handler.setLevel(numeric_level)
        handlers.append(file_handler)

    # Set up basic configuration
    logging.basicConfig(
        level=numeric_level,
        format="%(message)s",
        datefmt="[%X.%f]",
        handlers=handlers,
        force=True,  # Ensure we replace pre-existing handlers to avoid duplicates
    )

    # Get the logger and report configuration
    logger = logging.getLogger("migration")

    # Add the success method to the logger class
    # Attach dynamic methods; acceptable for runtime extension in app code
    logging.Logger.success = _log_success  # type: ignore[attr-defined,assignment]  # ty: ignore[missing-attribute]  # monkey-patch

    # Add the notice method to the logger class
    logging.Logger.notice = _log_notice  # type: ignore[attr-defined,assignment]  # ty: ignore[missing-attribute]  # monkey-patch

    logger.info("Rich logging configured")
    if log_file:
        logger.info("Log file: %s", log_file)

    # Mark as configured and cache instance
    _LOGGING_CONFIGURED = True
    _LOG_LEVEL_NUM = numeric_level
    _LOGGER = logger

    return cast("ExtendedLogger", logger)


class ProgressTracker[T]:
    """Centralized progress tracker.

    Provides standardized rich progress bars with a rolling log of recent
    items below the progress bar.
    """

    def __init__(
        self,
        description: str,
        total: int,
        log_title: str = "Recent Items",
        max_log_items: int = 5,
    ) -> None:
        """Initialize a progress tracker with a progress bar and rolling log.

        Args:
            description: Initial description for the progress bar
            total: Total number of items to process
            log_title: Title for the rolling log panel
            max_log_items: Maximum number of items to show in the rolling log

        """
        self.description = description
        self.total = total
        self.log_title = log_title
        self.progress = Progress(
            TextColumn("[bold blue]{task.description}"),
            BarColumn(),
            TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
            TextColumn("({task.completed}/{task.total})"),
            console=console,
        )
        self.task_id = self.progress.add_task(description, total=total)
        self.recent_items: deque[str] = deque(maxlen=max_log_items)
        self.processed_count = 0
        self.log_panel = None
        self.live: Live | None = None

    def __enter__(self) -> ProgressTracker[T]:
        """Start the live display when entering context."""
        self.live = Live(
            console=console,
            refresh_per_second=2,
            auto_refresh=True,
            vertical_overflow="ellipsis",
        )
        self.live.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the live display when exiting context."""
        if self.live:
            self.live.__exit__(exc_type, exc_val, exc_tb)

    def update_description(self, description: str) -> None:
        """Update the progress bar description."""
        self.progress.update(self.task_id, description=description)

    def add_log_item(self, item: str) -> None:
        """Add an item to the rolling log.

        Args:
            item: Item text to add to the log

        """
        self.recent_items.append(item)
        self._update_display()

    def increment(self, advance: int = 1, description: str | None = None) -> None:
        """Increment the progress bar.

        Args:
            advance: Number of steps to advance
            description: New description (optional)

        """
        self.processed_count += advance
        if description:
            self.progress.update(
                self.task_id,
                completed=self.processed_count,
                description=description,
            )
        else:
            self.progress.update(self.task_id, completed=self.processed_count)
        self._update_display()

    def _update_display(self) -> None:
        """Update the live display with current progress and log."""
        if not self.live:
            return

        # Create the rolling log table
        log_table = Table.grid(padding=(0, 1))
        log_table.add_column()
        log_table.add_row(Text(f"{self.log_title}:", style="bold yellow"))

        # Add the recent items to the table
        for item in self.recent_items:
            log_table.add_row(f"  - {item}")

        # Update the live display with progress and panel
        if self.recent_items:
            content = self._create_combined_display(self.progress, log_table)
            panel = Panel.fit(content, title=self.description, border_style="blue")
            self.live.update(panel)
        else:
            self.live.update(self.progress)

    def _create_combined_display(self, progress: Progress, log_table: Table) -> Table:
        """Create a combined display with progress and log table."""
        combined = Table.grid(padding=1)
        combined.add_column()
        combined.add_row(progress)
        combined.add_row(log_table)
        return combined

    def track(self, iterable: Iterable[T]) -> Iterable[T]:
        """Track progress through an iterable.

        Args:
            iterable: The iterable to track

        Yields:
            Items from the iterable with progress tracking

        """
        for item in iterable:
            yield item
            self.increment()
            # Small delay to make the display visible
            time.sleep(0.05)
