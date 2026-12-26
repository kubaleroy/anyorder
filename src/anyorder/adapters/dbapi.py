"""PostgreSQL and MySQL drivers: psycopg, psycopg2, asyncpg and PyMySQL.

All of them hold the complete result in the client after execute(), so nothing has to be
buffered here. Server-side cursors, COPY and streaming are left alone.
"""

from __future__ import annotations

import functools
import weakref
from typing import Any

from .. import core
from .._patch import Patcher
from . import _sql


def install(patch: Patcher) -> None:
    for module, function in (
        ("psycopg", _patch_psycopg),
        ("psycopg2", _patch_psycopg2),
        ("asyncpg", _patch_asyncpg),
        ("pymysql", _patch_pymysql),
    ):
        patch.when_imported(module, functools.partial(function, patch))


def _plan(sql: Any, dialect: str) -> "_sql.Plan | None":
    engine = core.current()
    if engine is None:
        return None
    if isinstance(sql, (bytes, bytearray)):
        sql = sql.decode("utf-8", "replace")
    return _sql.plan(engine, sql, dialect) if isinstance(sql, str) else None


# -- psycopg 3 ---------------------------------------------------------------------------------


class _Result:
    """The planned order of one PGresult."""

    __slots__ = ("plan", "pgresult", "perm")

    def __init__(self, plan: "_sql.Plan") -> None:
        self.plan: "_sql.Plan | None" = plan
        self.pgresult: Any = None
        self.perm: "list[int] | None" = None


class _Rows:
    """The rows of a psycopg cursor as tuples, loaded only when looked at."""

    def __init__(self, cursor: Any, count: int) -> None:
        self.cursor, self.count = cursor, count

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, i: int) -> Any:
        return self.cursor._tx.load_row(i, tuple)


_results: "weakref.WeakKeyDictionary[Any, _Result]" = weakref.WeakKeyDictionary()


def _executed(cursor: Any) -> None:
    _results.pop(cursor, None)
    if core.current() is None or cursor._query is None:
        return
    plan = _plan(cursor._query.query, "postgres")
    if plan is not None:
        result = _results[cursor] = _Result(plan)
        result.pgresult = cursor.pgresult  # still None in pipeline mode


def _permutation(cursor: Any) -> "list[int] | None":
    """The order in which to deliver the current result, or None for its own order."""
    result = _results[cursor]
    current = cursor._check_result_for_fetch()
    if result.pgresult is None:
        result.pgresult = current
    if result.pgresult is not current:
        return None  # another result set of the same cursor
    plan, result.plan = result.plan, None
    if plan is not None and core.current() is plan.engine and cursor._pos == 0:
        names = [(current.fname(i) or b"").decode("utf-8", "replace") for i in range(current.nfields)]
        # Comparing what the server sent is stricter than comparing the loaded values.
        result.perm = plan.order(_Rows(cursor, current.ntuples), names, key=current.get_value)
    return result.perm


def _load(cursor: Any, perm: list[int], count: int) -> list[Any]:
    rows = []
    for _ in range(min(count, len(perm) - cursor._pos)):
        rows.append(cursor._tx.load_row(perm[cursor._pos], cursor._make_row))
        cursor._pos += 1
    return rows


def _patch_psycopg(patch: Patcher, psycopg: Any) -> None:
    _patch_psycopg_sync(patch, psycopg.Cursor)
    _patch_psycopg_async(patch, psycopg.AsyncCursor)


def _patch_psycopg_sync(patch: Patcher, cls: Any) -> None:
    execute, fetchone, fetchmany, fetchall, step = (
        cls.execute, cls.fetchone, cls.fetchmany, cls.fetchall, cls.__next__,
    )  # fmt: skip

    def planned(self: Any) -> "list[int] | None":
        if self not in _results:
            return None
        self._fetch_pipeline()
        return _permutation(self)

    @functools.wraps(execute)
    def new_execute(self: Any, *args: Any, **kwargs: Any) -> Any:
        _results.pop(self, None)
        result = execute(self, *args, **kwargs)
        _executed(self)
        return result

    @functools.wraps(fetchone)
    def new_fetchone(self: Any) -> Any:
        perm = planned(self)
        if perm is None:
            return fetchone(self)
        return next(iter(_load(self, perm, 1)), None)

    @functools.wraps(fetchmany)
    def new_fetchmany(self: Any, size: int = 0) -> Any:
        perm = planned(self)
        return fetchmany(self, size) if perm is None else _load(self, perm, size or self.arraysize)

    @functools.wraps(fetchall)
    def new_fetchall(self: Any) -> Any:
        perm = planned(self)
        return fetchall(self) if perm is None else _load(self, perm, len(perm))

    @functools.wraps(step)
    def new_next(self: Any) -> Any:
        perm = planned(self)
        rows = _load(self, perm, 1) if perm is not None else None
        return rows[0] if rows else step(self)

    for name, function in (
        ("execute", new_execute), ("fetchone", new_fetchone), ("fetchmany", new_fetchmany),
        ("fetchall", new_fetchall), ("__next__", new_next),
    ):  # fmt: skip
        patch.setattr(cls, name, function)
    _forget_after(patch, cls, "executemany")


def _patch_psycopg_async(patch: Patcher, cls: Any) -> None:
    execute, fetchone, fetchmany, fetchall, step = (
        cls.execute, cls.fetchone, cls.fetchmany, cls.fetchall, getattr(cls, "__anext__", None),
    )  # fmt: skip

    async def planned(self: Any) -> "list[int] | None":
        if self not in _results:
            return None
        await self._fetch_pipeline()
        return _permutation(self)

    @functools.wraps(execute)
    async def new_execute(self: Any, *args: Any, **kwargs: Any) -> Any:
        _results.pop(self, None)
        result = await execute(self, *args, **kwargs)
        _executed(self)
        return result

    @functools.wraps(fetchone)
    async def new_fetchone(self: Any) -> Any:
        perm = await planned(self)
        if perm is None:
            return await fetchone(self)
        return next(iter(_load(self, perm, 1)), None)

    @functools.wraps(fetchmany)
    async def new_fetchmany(self: Any, size: int = 0) -> Any:
        perm = await planned(self)
        return await fetchmany(self, size) if perm is None else _load(self, perm, size or self.arraysize)

    @functools.wraps(fetchall)
    async def new_fetchall(self: Any) -> Any:
        perm = await planned(self)
        return await fetchall(self) if perm is None else _load(self, perm, len(perm))

    async def new_anext(self: Any) -> Any:
        perm = await planned(self)
        rows = _load(self, perm, 1) if perm is not None else None
        return rows[0] if rows else await step(self)  # type: ignore[misc]

    functions = [("execute", new_execute), ("fetchone", new_fetchone), ("fetchmany", new_fetchmany),
                 ("fetchall", new_fetchall)]  # fmt: skip
    if step is not None:
        functions.append(("__anext__", functools.wraps(step)(new_anext)))
    for name, function in functions:
        patch.setattr(cls, name, function)
    _forget_after(patch, cls, "executemany")


def _forget_after(patch: Patcher, cls: Any, name: str) -> None:
    original = getattr(cls, name)

    @functools.wraps(original)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        _results.pop(self, None)
        return original(self, *args, **kwargs)

    patch.setattr(cls, name, wrapper)


# -- psycopg2 ------------------------------------------------------------------------------------


def _patch_psycopg2(patch: Patcher, psycopg2: Any) -> None:
    from ._psycopg2_types import connection_class

    original = psycopg2.connect

    @functools.wraps(original)
    def connect(dsn: Any = None, connection_factory: Any = None, *args: Any, **kwargs: Any) -> Any:
        return original(dsn, connection_class(connection_factory), *args, **kwargs)

    patch.setattr(psycopg2, "connect", connect)


# -- asyncpg ---------------------------------------------------------------------------------------


def _patch_asyncpg(patch: Patcher, asyncpg: Any) -> None:
    # Pools copy the public methods when asyncpg is imported, so patch below them.
    connection, statement = asyncpg.connection.Connection, asyncpg.prepared_stmt.PreparedStatement
    execute, fetch = connection._execute, statement.fetch

    @functools.wraps(execute)
    async def new_execute(self: Any, query: Any, args: Any, limit: Any, *rest: Any, **kwargs: Any) -> Any:
        rows = await execute(self, query, args, limit, *rest, **kwargs)
        return _reorder_records(query, rows) if limit == 0 and type(rows) is list else rows

    @functools.wraps(fetch)
    async def new_fetch(self: Any, *args: Any, **kwargs: Any) -> Any:
        return _reorder_records(self.get_query(), await fetch(self, *args, **kwargs))

    patch.setattr(connection, "_execute", new_execute)
    patch.setattr(statement, "fetch", new_fetch)


def _reorder_records(query: Any, rows: list[Any]) -> list[Any]:
    if len(rows) < 2:
        return rows
    plan = _plan(query, "postgres")
    if plan is None:
        return rows
    # A codec of the user may turn numeric into float, and different values into one.
    lossy = [i for i, value in enumerate(rows[0].values()) if type(value) is float]
    perm = plan.order(rows, list(rows[0].keys()), lossy=lossy)
    return rows if perm is None else [rows[i] for i in perm]


# -- PyMySQL ---------------------------------------------------------------------------------------

_MYSQL_FLOAT = 4  # field type whose text form is rounded by the server


def _patch_pymysql(patch: Patcher, pymysql: Any) -> None:
    cls, unbuffered = pymysql.cursors.Cursor, pymysql.cursors.SSCursor
    original = cls.execute

    @functools.wraps(original)
    def execute(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        count = original(self, query, *args, **kwargs)
        if core.current() is not None and not isinstance(self, unbuffered) and self._rows:
            _reorder_mysql(self, query)
        return count

    patch.setattr(cls, "execute", execute)


def _reorder_mysql(cursor: Any, query: Any) -> None:
    raw = cursor._result.rows if cursor._result is not None else None
    if raw is None or len(raw) != len(cursor._rows) or cursor._result.has_next:
        return
    plan = _plan(query, _mysql_dialect(cursor.connection.get_server_info()))
    if plan is None:
        return
    lossy = [i for i, column in enumerate(cursor.description) if column[1] == _MYSQL_FLOAT]
    perm = plan.order(raw, [column[0] for column in cursor.description], lossy=lossy)
    if perm is not None:
        rows = [cursor._rows[i] for i in perm]
        cursor._rows = tuple(rows) if isinstance(cursor._rows, tuple) else rows


def _mysql_dialect(version: str) -> str:
    """GROUP BY sorts in MariaDB and before MySQL 8.0, and people were told so."""
    major = version.split(".")[0]
    old = "mariadb" in version.lower() or not major.isdigit() or int(major) < 8
    return "mysql-sorted" if old else "mysql"
