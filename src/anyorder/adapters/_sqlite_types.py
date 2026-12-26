"""Subclasses of sqlite3.Connection and sqlite3.Cursor that can permute rows.

A SELECT is planned in execute() and read completely at its first fetch. SQLite leaves it
undefined whether a running SELECT sees later changes on the same connection, so rows read
early are legal. Rows, errors and calls of the row factory reach the user as before.
"""

from __future__ import annotations

import operator
import sqlite3
import sys
from collections import deque
from functools import lru_cache
from typing import Any

from .. import core
from . import _sql

_END = object()
_ROW_FACTORY = sqlite3.Cursor.row_factory
_connections: dict[type, type] = {}
_cursors: dict[type, type] = {}


def connection_class(factory: Any) -> Any:
    if isinstance(factory, type) and issubclass(factory, sqlite3.Connection):
        return _sql.subclass(factory, _Connection, sqlite3.Connection, _connections)
    return factory


def cursor_class(factory: Any) -> Any:
    if isinstance(factory, type) and issubclass(factory, sqlite3.Cursor):
        return _sql.subclass(factory, _Cursor, sqlite3.Cursor, _cursors)
    return factory


class _Connection(sqlite3.Connection):
    __slots__ = ()
    _ao_detect_types: Any = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._ao_detect_types = args[2] if len(args) > 2 else kwargs.get("detect_types", 0)

    def cursor(self, factory: Any = sqlite3.Cursor) -> Any:
        return super().cursor(cursor_class(factory))

    # The C methods make their cursor without calling cursor(), except in Python 3.10.
    def execute(self, *args: Any) -> Any:
        return self._ao_cursor().execute(*args)

    def executemany(self, *args: Any) -> Any:
        return self._ao_cursor().executemany(*args)

    def executescript(self, *args: Any) -> Any:
        return self._ao_cursor().executescript(*args)

    def _ao_cursor(self) -> Any:
        return self.cursor() if sys.version_info < (3, 11) else _Connection.cursor(self)


class _Cursor(sqlite3.Cursor):
    __slots__ = ()
    _ao_plan: "_sql.Plan | None" = None
    _ao_rows: "deque[Any] | None" = None
    _ao_error: "Exception | None" = None
    _ao_drained = False

    def execute(self, *args: Any) -> Any:
        self._ao_forget()
        carried = None
        if args and isinstance(args[0], _sql.Planned):
            carried, args = args[0].plan, (str(args[0]), *args[1:])
        result = super().execute(*args)
        engine = core.current()
        if carried is not None:
            self._ao_plan = carried
        elif engine is not None and isinstance(args[0], str):
            self._ao_plan = _sql.plan(engine, args[0], "sqlite")
        return result

    def executemany(self, *args: Any) -> Any:
        self._ao_forget()
        return super().executemany(*args)

    def executescript(self, *args: Any) -> Any:
        self._ao_forget()
        return super().executescript(*args)

    def close(self) -> None:
        self._ao_forget()
        super().close()

    def __next__(self) -> Any:
        if self._ao_plan is None and self._ao_rows is None:
            return super().__next__()
        row = self._ao_step()
        if row is _END:
            raise StopIteration
        return row

    def fetchone(self) -> Any:
        if self._ao_plan is None and self._ao_rows is None:
            return super().fetchone()
        row = self._ao_step()
        return None if row is _END else row

    def fetchall(self) -> list[Any]:
        if self._ao_plan is None and self._ao_rows is None:
            return super().fetchall()
        return self._ao_take(-1)

    def fetchmany(self, *args: Any, **kwargs: Any) -> list[Any]:
        if self._ao_plan is not None:
            self._ao_fill()
        if self._ao_rows is None:
            return super().fetchmany(*args, **kwargs)
        if self._ao_drained:
            super().fetchmany(*args, **kwargs)  # nothing left there, but it checks the arguments
        size = operator.index(args[0] if args else kwargs.get("size", self.arraysize))
        if size == 0 and not _zero_means_all():
            return []
        return self._ao_take(size)

    # -- buffered rows -----------------------------------------------------------------------

    def _ao_forget(self) -> None:
        if self._ao_plan is not None or self._ao_rows is not None:
            self._ao_plan = self._ao_rows = self._ao_error = None

    def _ao_take(self, size: int) -> list[Any]:
        rows: list[Any] = []
        while len(rows) != size or size < 1:
            row = self._ao_step()
            if row is _END:
                break
            rows.append(row)
        return rows

    def _ao_step(self) -> Any:
        """The next row, from the buffer and then from SQLite."""
        if self._ao_plan is not None:
            self._ao_fill()
        rows = self._ao_rows
        if rows is None:
            return self._ao_direct()
        if self._ao_drained:
            super().fetchone()  # nothing left there, but it raises if the connection was closed
        else:
            self.connection.total_changes
        if rows:
            row = rows.popleft()
            factory = _ROW_FACTORY.__get__(self)
            return row if factory is None else factory(self, row)
        error = self._ao_error
        self._ao_forget()
        if error is not None:
            raise error
        return self._ao_direct()

    def _ao_direct(self) -> Any:
        try:
            return super().__next__()
        except StopIteration:
            return _END

    def _ao_fill(self) -> None:
        plan, self._ao_plan = self._ao_plan, None
        if plan is None or core.current() is not plan.engine:
            return
        rows: deque[Any] = deque()
        self._ao_rows, self._ao_error, self._ao_drained = rows, None, False
        limit = plan.engine.config.max_items
        fetch = super().fetchone
        factory = _ROW_FACTORY.__get__(self)
        _ROW_FACTORY.__set__(self, None)
        try:
            while len(rows) <= limit:
                row = fetch()
                if row is None:
                    self._ao_drained = True
                    break
                rows.append(row)
        except Exception as exc:
            self._ao_error = exc  # raised when the rows before it have been delivered
            return
        finally:
            _ROW_FACTORY.__set__(self, factory)
        if not self._ao_drained:
            return
        lossy = range(len(self.description)) if _may_lose_detail(self.connection) else ()
        perm = plan.order(list(rows), [d[0] for d in self.description], lossy=lossy)
        if perm is not None:
            self._ao_rows = deque([rows[i] for i in perm])


def _may_lose_detail(connection: Any) -> bool:
    """May a text factory or a converter of the user make different values equal?"""
    if connection.text_factory not in (str, bytes, bytearray):
        return True
    if not getattr(connection, "_ao_detect_types", 1):
        return False
    converters = getattr(sqlite3, "converters", None) or getattr(sqlite3.dbapi2, "converters", None)
    if converters is None:
        return True
    return any(
        name != "BOOL" and not (getattr(func, "__module__", None) or "").startswith(("sqlite3", "django.db."))
        for name, func in converters.items()
    )


@lru_cache(maxsize=None)
def _zero_means_all() -> bool:
    """fetchmany(0) used to return every row; newer Python versions return none."""
    connection = sqlite3.Connection(":memory:")
    try:
        return len(connection.execute("SELECT 1 UNION ALL SELECT 2").fetchmany(0)) == 2
    finally:
        connection.close()
