"""Subclasses of psycopg2's connection and cursor that can permute rows.

psycopg2 keeps the whole result in the client and can scroll in it, so a permuted fetch is a
scroll to the row that is due. Named (server-side) cursors are left alone.
"""

from __future__ import annotations

from typing import Any

import psycopg2.extensions as ext

from .. import core
from . import _sql

_NUMERIC = 1700  # often cast to float by the user
_END = object()
_connections: dict[type, type] = {}
_cursors: dict[type, type] = {}


def connection_class(factory: Any) -> Any:
    if factory is None:
        factory = ext.connection
    if isinstance(factory, type) and issubclass(factory, ext.connection):
        return _sql.subclass(factory, _Connection, ext.connection, _connections)
    return factory


def _cursor_class(factory: Any) -> Any:
    if isinstance(factory, type) and issubclass(factory, ext.cursor):
        return _sql.subclass(factory, _Cursor, ext.cursor, _cursors)
    return factory


class _Connection(ext.connection):
    __slots__ = ()

    def cursor(self, name: Any = None, cursor_factory: Any = None, *args: Any, **kwargs: Any) -> Any:
        factory = _cursor_class(cursor_factory or self.cursor_factory or ext.cursor)
        return super().cursor(name, factory, *args, **kwargs)


class _Cursor(ext.cursor):
    __slots__ = ()
    _ao_plan: "_sql.Plan | None" = None
    _ao_perm: "list[int] | None" = None
    _ao_query: "bytes | None" = None

    def execute(self, query: Any, vars: Any = None) -> Any:
        self._ao_plan = self._ao_perm = None
        result = super().execute(query, vars)
        engine = core.current()
        if engine is not None and self.name is None and self.description:
            text = query if isinstance(query, str) else (self.query or b"").decode("utf-8", "replace")
            self._ao_plan = _sql.plan(engine, text, "postgres")
            self._ao_query = self.query
        return result

    def fetchone(self) -> Any:
        if not self._ao_ready():
            return super().fetchone()
        row = self._ao_step()
        return None if row is _END else row

    def __next__(self) -> Any:
        if not self._ao_ready():
            return super().__next__()
        row = self._ao_step()
        if row is _END:
            raise StopIteration
        return row

    def fetchmany(self, size: Any = None) -> list[Any]:
        if not self._ao_ready():
            return super().fetchmany() if size is None else super().fetchmany(size)
        return self._ao_take(self.arraysize if size is None else size)

    def fetchall(self) -> list[Any]:
        if not self._ao_ready():
            return super().fetchall()
        return self._ao_take(self.rowcount)

    def _ao_ready(self) -> bool:
        plan = self._ao_plan
        if plan is not None:
            self._ao_plan = None
            if core.current() is plan.engine and not self.closed and self.rowcount > 1 and self.rownumber == 0:
                self._ao_perm = self._ao_order(plan)
        if self._ao_perm is None or self.closed:
            return False
        # callproc(), executemany() and COPY replace the result without passing through execute().
        return self.query is self._ao_query or self.query == self._ao_query

    def _ao_order(self, plan: "_sql.Plan") -> "list[int] | None":
        if self.rowcount > plan.engine.config.max_items:
            return None
        factory, self.row_factory = self.row_factory, None
        try:
            rows = super().fetchall()
        except Exception:
            return None  # a value that cannot be cast: the user meets the error at its row
        finally:
            self.row_factory = factory
            super().scroll(0, "absolute")
        assert self.description is not None
        lossy = [i for i, column in enumerate(self.description) if column[1] == _NUMERIC]
        return plan.order(rows, [column[0] for column in self.description], lossy=lossy)

    def _ao_take(self, size: int) -> list[Any]:
        rows: list[Any] = []
        while len(rows) < size and (row := self._ao_step()) is not _END:
            rows.append(row)
        return rows

    def _ao_step(self) -> Any:
        perm, at = self._ao_perm, self.rownumber
        assert perm is not None
        if at >= len(perm):
            return _END
        super().scroll(perm[at], "absolute")
        try:
            return super().fetchone()
        finally:
            if at + 1 < len(perm):
                super().scroll(at + 1, "absolute")
            else:  # the end is not a legal target: go to the last row and pass over it
                super().scroll(at, "absolute")
                factory, self.row_factory = self.row_factory, None
                super().fetchone()
                self.row_factory = factory
