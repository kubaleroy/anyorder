"""sqlite3: its connections and cursors are C types, so connect() hands out subclasses instead."""

from __future__ import annotations

import functools
from typing import Any

from .._patch import Patcher

_FACTORY = 5  # position of `factory` in the signature of connect()


def install(patch: Patcher) -> None:
    patch.when_imported("sqlite3", lambda module: _patch(patch, module))


def _patch(patch: Patcher, sqlite3: Any) -> None:
    from ._sqlite_types import connection_class

    original = sqlite3.connect

    @functools.wraps(original)
    def connect(*args: Any, **kwargs: Any) -> Any:
        if len(args) > _FACTORY:
            args = (*args[:_FACTORY], connection_class(args[_FACTORY]), *args[_FACTORY + 1 :])
        else:
            kwargs["factory"] = connection_class(kwargs.get("factory", sqlite3.Connection))
        return original(*args, **kwargs)

    patch.setattr(sqlite3, "connect", connect)
    patch.setattr(sqlite3.dbapi2, "connect", connect)
