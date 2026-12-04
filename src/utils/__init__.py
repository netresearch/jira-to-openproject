# Copyright (c) 2024-2026 Lufox Digital GmbH
# SPDX-License-Identifier: MIT

"""Utility modules for Jira to OpenProject migration tool.

Delay heavy imports to avoid test-time dependency on optional libraries.
"""

import importlib

__all__ = ["error_recovery"]


def __getattr__(name: str) -> object:  # pragma: no cover - lazy shim
    if name == "error_recovery":
        return importlib.import_module(f"{__name__}.error_recovery")
    raise AttributeError(name)
