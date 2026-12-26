"""Adapters: each one intercepts one family of sources of unspecified order.

An adapter is a module in this package with one function:

    def install(patch: Patcher) -> None

It patches through `patch` only (so everything can be undone), and patches third-party
libraries through `patch.when_imported(...)`, never by importing them. Its wrappers call
`core.current()` on every use and behave exactly like the original when that is None.
"""

from __future__ import annotations

import importlib

from .._patch import Patcher

ADAPTERS = ("warn_level", "fs", "sets", "concurrency", "sqlite", "dbapi", "duckdb_", "polars_", "pandas_",
            "redis_", "mongo_")

_installed: Patcher | None = None


def install_all() -> None:
    global _installed
    if _installed is not None:
        return
    patch = Patcher()
    for name in ADAPTERS:
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except ModuleNotFoundError as exc:
            if exc.name == f"{__name__}.{name}":
                continue
            raise
        module.install(patch)
    _installed = patch


def uninstall_all() -> None:
    global _installed
    if _installed is not None:
        _installed.undo()
        _installed = None
