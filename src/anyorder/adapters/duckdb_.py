"""DuckDB: connections, relations and the functions of the module.

DuckDB promises to keep the insertion order through scans, filters and UNION ALL, so only
GROUP BY, DISTINCT, joins, set operations, window functions and ties in ORDER BY count here
(the analyser knows). Results are fetched as the user asked and then permuted in that format.
"""

from __future__ import annotations

import functools
import weakref
from collections import deque
from itertools import chain, islice
from typing import Any, Callable, Sequence

from .. import core
from .._patch import Patcher
from . import _sql

_TABLES = ("df", "fetchdf", "fetch_df", "to_df", "pl", "arrow", "fetch_arrow_table", "to_arrow_table", "fetchnumpy")
_BATCHES = ("fetch_df_chunk", "fetch_record_batch", "to_arrow_reader", "torch", "tf")

_INTEGERS = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT")
_SIMPLE = (*_INTEGERS, "BOOLEAN", "VARCHAR")
_FLOATS = ("FLOAT", "DOUBLE")
_TIMES = ("DATE", "TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS", "TIMESTAMP WITH TIME ZONE")


class _State:
    """The result an execute() left on a connection, or a half-read relation."""

    __slots__ = ("plan", "rows", "drained", "read_out", "owner")

    def __init__(self, plan: "_sql.Plan | None") -> None:
        self.plan = plan
        self.rows: "deque[Any]" = deque()  # permuted, still to be delivered
        self.drained = False
        self.read_out = False  # DuckDB 1: fetchall() has ended a half-read relation, the next fetch runs it again
        self.owner: Any = None  # keeps the wrapper of the default connection, and so this state, alive


_states: "weakref.WeakKeyDictionary[Any, _State]" = weakref.WeakKeyDictionary()


def install(patch: Patcher) -> None:
    patch.when_imported("duckdb", functools.partial(_patch, patch))


def _patch(patch: Patcher, duckdb: Any) -> None:
    connection, relation = duckdb.DuckDBPyConnection, duckdb.DuckDBPyRelation
    keeps_rest = not duckdb.__version__.startswith(("0.", "1."))
    _patch_execute(patch, connection)
    _patch_rows(patch, connection, _connection_state, _connection_columns)
    if hasattr(relation, "fetchone"):  # gone in DuckDB 2
        _patch_rows(patch, relation, _relation_state, _relation_columns)
    else:
        patch.setattr(relation, "fetchall", _relation_table(relation.fetchall))
    for name in _TABLES:
        if hasattr(connection, name):
            patch.setattr(connection, name, _connection_table(getattr(connection, name), keeps_rest))
        if name in vars(relation):
            patch.setattr(relation, name, _relation_table(getattr(relation, name)))
    for name in _BATCHES:
        if hasattr(connection, name):
            patch.setattr(connection, name, _connection_batch(getattr(connection, name), keeps_rest))
    if "to_dicts" in vars(relation):
        patch.setattr(relation, "to_dicts", _relation_table(relation.to_dicts))
    if "iter_rows" in vars(relation):
        patch.setattr(relation, "iter_rows", _relation_iter(relation.iter_rows))
    for name in ("execute", "executemany", "fetchone", "fetchmany", "fetchall", *_TABLES, *_BATCHES):
        if hasattr(duckdb, name) and hasattr(connection, name):
            patch.setattr(duckdb, name, _module_function(duckdb, name))


def _module_function(duckdb: Any, name: str) -> Callable[..., Any]:
    """duckdb.execute() and friends go straight to C++; take the way over the patched methods."""
    original = getattr(duckdb, name)

    @functools.wraps(original)
    def function(*args: Any, connection: Any = None, **kwargs: Any) -> Any:
        con = duckdb.default_connection() if connection is None else connection
        result = getattr(con, name)(*args, **kwargs)
        if (state := _states.get(con)) is not None:
            state.owner = con
        return result

    return function


# -- plans -----------------------------------------------------------------------------------------


def _patch_execute(patch: Patcher, connection: Any) -> None:
    execute = connection.execute

    @functools.wraps(execute)
    def new_execute(self: Any, *args: Any, **kwargs: Any) -> Any:
        _states.pop(self, None)
        result = execute(self, *args, **kwargs)
        engine = core.current()
        if engine is not None:
            query = args[0] if args else kwargs.get("query")
            sql = query if isinstance(query, str) else getattr(query, "query", None)
            plan = _sql.plan(engine, sql, "duckdb") if isinstance(sql, str) else None
            if plan is not None:
                _states[self] = _State(plan)
        return result

    patch.setattr(connection, "execute", new_execute)
    for name in ("executemany", "begin", "commit", "rollback", "checkpoint", "close", "abort", "complete"):
        if hasattr(connection, name):
            patch.setattr(connection, name, _forgetting(getattr(connection, name)))


def _forgetting(original: Any) -> Callable[..., Any]:
    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        _states.pop(self, None)
        return original(self, *args, **kwargs)

    return method


def _connection_state(connection: Any) -> "_State | None":
    return _states.get(connection)


def _relation_state(relation: Any) -> "_State | None":
    _run_again_if_read_out(relation)
    state = _states.get(relation)
    if state is None:
        plan = _relation_plan(relation)
        if plan is not None:
            state = _states[relation] = _State(plan)
    return state


def _run_again_if_read_out(relation: Any) -> None:
    state = _states.get(relation)
    if state is not None and state.read_out:
        del _states[relation]
        relation.execute()


def _relation_plan(relation: Any) -> "_sql.Plan | None":
    engine = core.current()
    if engine is None:
        return None
    try:
        sql = relation.sql_query()
    except Exception:
        return None
    if "ColumnDataCollection" in sql:  # DuckDB 1 forgets the text of a query with parameters
        return None
    return _sql.plan(engine, sql, "duckdb")


def _connection_columns(connection: Any) -> list[tuple[str, str]]:
    return [(column[0], str(column[1])) for column in connection.description or ()]


def _relation_columns(relation: Any) -> list[tuple[str, str]]:
    return list(zip(relation.columns, map(str, relation.types)))


def _taken(state: "_State") -> "_sql.Plan | None":
    """The plan, once, and only while its engine is still in charge."""
    plan, state.plan = state.plan, None
    return plan if plan is not None and core.current() is plan.engine else None


# -- rows --------------------------------------------------------------------------------------------


def _patch_rows(patch: Patcher, cls: Any, find: Callable[[Any], "_State | None"], columns: Callable[[Any], Any]) -> None:
    fetchone, fetchmany, fetchall = cls.fetchone, cls.fetchmany, cls.fetchall

    def ready(self: Any) -> "_State | None":
        state = find(self)
        if state is not None and state.plan is not None:
            plan = _taken(state)
            if plan is not None:
                described = columns(self)
                limit = plan.engine.config.max_items
                rows = fetchmany(self, limit + 1)
                state.drained = len(rows) <= limit
                state.rows = deque(_permute(plan, rows, described) if state.drained else rows)
        return state

    @functools.wraps(fetchone)
    def new_fetchone(self: Any) -> Any:
        state = ready(self)
        if state is None or not state.rows:
            return fetchone(self)
        if state.drained:
            fetchone(self)  # nothing left there, but it raises if the connection was closed
        return state.rows.popleft()

    @functools.wraps(fetchmany)
    def new_fetchmany(self: Any, size: Any = 1) -> Any:
        state = ready(self)
        if state is None or not state.rows:
            return fetchmany(self, size)
        rows = fetchmany(self, 0 if not state.drained else size)
        while state.rows and len(rows) < size:
            rows.append(state.rows.popleft())
        return rows + fetchmany(self, size - len(rows)) if len(rows) < size else rows

    @functools.wraps(fetchall)
    def new_fetchall(self: Any) -> Any:
        state = find(self)
        if state is None:
            return fetchall(self)
        _states.pop(self, None)
        plan = _taken(state)
        if plan is None:
            rows = list(state.rows)
            if rows and state.drained and find is _relation_state:
                ended = _states[self] = _State(None)
                ended.read_out = True
                return rows
            return rows + fetchall(self)
        described = columns(self)
        return _permute(plan, fetchall(self), described)

    patch.setattr(cls, "fetchone", new_fetchone)
    patch.setattr(cls, "fetchmany", new_fetchmany)
    patch.setattr(cls, "fetchall", new_fetchall)


# -- tables --------------------------------------------------------------------------------------------


def _relation_table(original: Any) -> Callable[..., Any]:
    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        _run_again_if_read_out(self)
        if _states.pop(self, None) is not None:
            return original(self, *args, **kwargs)  # the rest of a relation read by fetchone()
        plan = _relation_plan(self)
        if plan is None:
            return original(self, *args, **kwargs)
        with core.paused():  # some of these methods call each other
            described = _relation_columns(self)
            result = original(self, *args, **kwargs)
        return _permute(plan, result, described)

    return method


def _relation_iter(original: Any) -> Callable[..., Any]:
    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        rows = original(self, *args, **kwargs)
        plan = _relation_plan(self)
        return rows if plan is None else _iterate(plan, rows, _relation_columns(self))

    return method


def _iterate(plan: "_sql.Plan", rows: Any, described: Any) -> Any:
    limit = plan.engine.config.max_items
    head = list(islice(rows, limit + 1))
    yield from chain(head, rows) if len(head) > limit else _permute(plan, head, described)


def _connection_table(original: Any, keeps_rest: bool) -> Callable[..., Any]:
    batch = _connection_batch(original, keeps_rest)

    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        state = _states.get(self)
        if state is None or state.plan is None:
            return batch(self, *args, **kwargs)
        del _states[self]
        plan, described = _taken(state), _connection_columns(self)
        result = original(self, *args, **kwargs)
        return result if plan is None else _permute(plan, result, described)

    return method


def _connection_batch(original: Any, keeps_rest: bool) -> Callable[..., Any]:
    """After fetchone(), DuckDB 2 gives the other rows to df(); hand it those that we hold."""

    @functools.wraps(original)
    def method(self: Any, *args: Any, **kwargs: Any) -> Any:
        state = _states.pop(self, None)
        if state is not None and state.rows and keeps_rest:
            _put_back(self, state)
        return original(self, *args, **kwargs)

    return method


def _put_back(connection: Any, state: "_State") -> None:
    described = _connection_columns(connection)
    rows = [*state.rows, *([] if state.drained else connection.fetchall())]
    names = ", ".join('"{}"'.format(name.replace('"', '""')) for name, _ in described)
    row = "({})".format(", ".join(f"?::{kind}" for _, kind in described))
    with core.paused():
        sql = f"SELECT * FROM (VALUES {', '.join([row] * len(rows))}) AS rest({names})"
        connection.execute(sql, [value for r in rows for value in r])


# -- permuting a result in its own format ------------------------------------------------------------------


class _Preview:
    """A table as a sequence of rows, made only when looked at."""

    def __init__(self, count: int, row: Callable[[int], Any]) -> None:
        self.count, self.row = count, row

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, i: int) -> Any:
        return self.row(i)


def _permute(plan: "_sql.Plan", result: Any, described: Sequence[tuple[str, str]]) -> Any:
    library, kind = type(result).__module__.split(".")[0], type(result).__name__
    if kind == "list":
        return _permute_rows(plan, result, described)
    if library == "pandas" and kind == "DataFrame":
        return _permute_pandas(plan, result, described)
    if library == "polars" and kind == "DataFrame":
        preview = _Preview(result.height, result.row)
        perm = _order(plan, preview, described, lambda c, t: _polars_codes(result.to_series(c), t))
        return result if perm is None else result[perm]
    if library == "pyarrow" and kind == "Table":
        preview = _Preview(result.num_rows, lambda i: tuple(c[i].as_py() for c in result.columns))
        perm = _order(plan, preview, described, lambda c, t: _arrow_codes(result.column(c), t))
        return result if perm is None else result.take(perm)
    if kind == "dict" and result:
        columns = list(result.values())
        preview = _Preview(len(columns[0]), lambda i: tuple(c[i] for c in columns))
        perm = _order(plan, preview, described, lambda c, t: _numpy_codes(columns[c], t))
        return result if perm is None else {name: column[perm] for name, column in result.items()}
    return result


def _permute_rows(plan: "_sql.Plan", rows: list[Any], described: Sequence[tuple[str, str]]) -> list[Any]:
    # Python's datetime cannot hold nanoseconds.
    lossy = [i for i, (_, kind) in enumerate(described) if kind.endswith("_NS")]
    values = [tuple(row.values()) for row in rows] if rows and type(rows[0]) is dict else rows
    if rows and len(values[0]) != len(described):
        return rows
    perm = plan.order(values, [name for name, _ in described], lossy=lossy)
    return rows if perm is None else [rows[i] for i in perm]


def _permute_pandas(plan: "_sql.Plan", df: Any, described: Sequence[tuple[str, str]]) -> Any:
    if type(df.index).__name__ != "RangeIndex":
        return df
    preview = _Preview(len(df), lambda i: tuple(df.iloc[i]))
    perm = _order(plan, preview, described, lambda c, t: _pandas_codes(df.iloc[:, c], t))
    if perm is None:
        return df
    index = df.index
    df = df.take(perm)
    df.index = index
    return df


def _order(
    plan: "_sql.Plan", preview: _Preview, described: Sequence[tuple[str, str]], codes: Callable[[int, str], Any]
) -> "list[int] | None":
    """Compare sort keys by codes(column, type): equal codes only for equal database values."""
    names = [name for name, _ in described]
    keys: dict[int, Any] = {}
    if len(preview) > plan.engine.config.max_items:
        return None
    for position in plan.verdict.positions(names) or ():
        keys[position] = codes(position, described[position][1])
        if keys[position] is None:
            return None
    return plan.order(preview, names, key=lambda row, column: keys[column][row])


def _pandas_codes(column: Any, kind: str) -> Any:
    exact = kind in ("BOOLEAN", "VARCHAR", *_TIMES)
    if kind in _INTEGERS:  # a NULL turns the column into floats
        exact = column.dtype.kind in "iu" or kind not in ("BIGINT", "UBIGINT")
    if kind in _FLOATS:  # NULL and NaN look the same
        exact = not column.isna().any()
    return column.factorize()[0].tolist() if exact else None


def _polars_codes(column: Any, kind: str) -> Any:
    if kind not in (*_SIMPLE, *_FLOATS, *_TIMES):
        return None
    return column.to_physical().rank("dense").to_list()


def _arrow_codes(column: Any, kind: str) -> Any:
    if kind not in (*_SIMPLE, *_FLOATS, *_TIMES):
        return None
    encoded = column.dictionary_encode().unify_dictionaries()
    return [code for chunk in encoded.chunks for code in chunk.indices.to_pylist()]


def _numpy_codes(column: Any, kind: str) -> Any:
    return column.tolist() if kind in _SIMPLE else None
