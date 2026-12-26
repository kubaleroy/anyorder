"""sqlite3: its connections and cursors are C types, so connect() hands out subclasses instead.

aiosqlite runs sqlite3 in a thread of its own, where the user's line is not on the stack. The
statement is planned before it goes there.
"""

from __future__ import annotations

import functools
from typing import Any

from .._patch import Patcher
from . import _sql

_FACTORY = 5  # position of `factory` in the signature of connect()


def install(patch: Patcher) -> None:
    patch.when_imported("sqlite3", lambda module: _patch(patch, module))
    patch.when_imported("aiosqlite", lambda module: _patch_aiosqlite(patch, module))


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


def _patch_aiosqlite(patch: Patcher, aiosqlite: Any) -> None:
    # Where the coroutine is made: the user's line, also for gather() and create_task().
    for cls, names in (
        (aiosqlite.Connection, ("execute", "execute_fetchall", "execute_insert")),
        (aiosqlite.Cursor, ("execute",)),
    ):
        for name in names:
            patch.setattr(cls, name, _planning(getattr(cls, name)))

    # SQLAlchemy makes it in a greenlet that hides the user's line, which is there when it runs.
    original = aiosqlite.Connection._execute

    @functools.wraps(original)
    async def _execute(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if args and getattr(fn, "__name__", "") == "execute":
            args = (_sql.carry(args[0], "sqlite"), *args[1:])
        return await original(self, fn, *args, **kwargs)

    patch.setattr(aiosqlite.Connection, "_execute", _execute)


def _planning(original: Any) -> Any:
    @functools.wraps(original)
    def method(self: Any, sql: Any, *args: Any, **kwargs: Any) -> Any:
        return original(self, _sql.carry(sql, "sqlite"), *args, **kwargs)

    return method
