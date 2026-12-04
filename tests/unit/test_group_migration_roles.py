# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Unit tests for GroupMigration role resolution helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from src.application.components.group_migration import GroupMigration

if TYPE_CHECKING:
    from src.display import ExtendedLogger

pytestmark = pytest.mark.unit


def _create_migration():
    migration = GroupMigration.__new__(GroupMigration)
    migration.logger = cast(
        "ExtendedLogger",
        SimpleNamespace(
            debug=lambda *args, **kwargs: None,
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
        ),
    )
    return migration


def test_resolve_role_ids_exact_match():
    migration = _create_migration()
    lookup = {"project admin": 10, "member": 20}

    assert migration._resolve_role_ids("Project Admin", lookup) == [10]


def test_resolve_role_ids_falls_back_to_member():
    migration = _create_migration()
    lookup = {"member": 20}

    assert migration._resolve_role_ids("QA Reviewer", lookup) == [20]
    assert migration._resolve_role_ids("Read Only", lookup) == [20]
