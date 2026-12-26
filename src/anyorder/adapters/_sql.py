"""What the SQL adapters share: which statement may be shuffled, who asked for it, and how."""

from __future__ import annotations

import datetime as dt
import decimal
import sys
import types
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Sequence

from .. import core
from ..sqlorder import ORDERED_BY, UNORDERED, Verdict, analyse

NO_ORDER = "sql.no-order-by"
TIES = "sql.ties"

_EXACT = (int, float, bool, str, bytes, type(None), decimal.Decimal, dt.date, dt.datetime, dt.time, dt.timedelta)


@dataclass
class Plan:
    """A statement whose rows may be permuted, and the line that executed it."""

    engine: core.Engine
    verdict: Verdict
    site: core.Site
    detail: str
    fix: str

    def order(
        self,
        rows: Sequence[Any],
        names: Sequence[str],
        *,
        key: Callable[[int, int], Any] | None = None,
        lossy: Sequence[int] = (),
    ) -> list[int] | None:
        """A permutation of the rows, or None.

        key(row, column) gives a value to compare sort keys with; by default rows[row][column].
        lossy: columns whose Python value may be equal although the values in the database differ.
        """
        ties = None
        if self.verdict.status == ORDERED_BY:
            positions = self.verdict.positions(names)
            if positions is None or len(rows) < 2 or len(rows) > self.engine.config.max_items:
                return None
            if key is None:
                if any(p in lossy for p in positions):
                    return None
                key = lambda row, column: _comparable(rows[row][column])  # noqa: E731
            try:
                ties = [tuple(key(i, p) for p in positions) for i in range(len(rows))]
            except _Lossy:
                return None
        return self.engine.order(
            self.site.kind, rows, detail=self.detail, fix=self.fix, ties=ties, site=self.site
        )


class _Lossy(Exception):
    pass


def _comparable(value: Any) -> Any:
    """The value, if equal Python values mean equal database values."""
    if type(value) not in _EXACT and not isinstance(value, uuid.UUID):
        raise _Lossy
    if type(value) in (dt.datetime, dt.time) and value.tzinfo is not None:
        return value, value.fold  # 01:30 before and after the clock change
    return value


class Planned(str):
    """A statement that carries its plan to the thread that will execute it."""

    plan: Plan | None = None


def carry(sql: Any, dialect: str) -> Any:
    """The statement with its plan attached if the user's line is on the stack, else as it was."""
    engine = core.current()
    if engine is None or not isinstance(sql, str) or isinstance(sql, Planned):
        return sql
    found = plan(engine, sql, dialect)
    if found is None:
        return sql
    planned = Planned(sql)
    planned.plan = found
    return planned


def plan(engine: core.Engine, sql: str, dialect: str) -> Plan | None:
    """The plan for a statement just executed by the code up the stack, or None to leave it alone."""
    verdict = analyse(sql, dialect)
    if verdict.status == UNORDERED:
        kind = NO_ORDER
    elif verdict.status == ORDERED_BY:
        kind = TIES
    else:
        return None
    if engine.config.kind_ignored(kind):
        return None
    site = engine.find_site(kind)
    if site is None:
        return None
    between = list(_library_frames(engine))
    modules = [f.f_globals.get("__name__") or "" for f in between]
    if verdict.catalog and between:
        return None  # a library that reads the catalog; the user cannot change its query
    if "sqlite3.dump" in modules:
        return None
    if verdict.verb == "insert" and "django.db.models.sql.compiler" in modules:
        return None  # bulk_create() pairs the returned keys with its objects by position
    return Plan(engine, verdict, site, " ".join(sql.split())[:300], _fix(verdict, between, modules))


def _library_frames(engine: core.Engine) -> Iterator[types.FrameType]:
    """The frames between the driver and the user's code, innermost first."""
    frame: types.FrameType | None = sys._getframe(1)
    while frame is not None and not engine.config.is_user_file(frame.f_code.co_filename):
        if not frame.f_code.co_filename.startswith(core._PKG_DIR):
            yield frame
        frame = frame.f_back


def _fix(verdict: Verdict, frames: list[types.FrameType], modules: list[str]) -> str:
    django = any(m.startswith("django.db.models") for m in modules)
    text = _is_text(frames) if any(m.startswith("sqlalchemy.") for m in modules) else True
    alchemy = text is False
    if verdict.status == ORDERED_BY:
        if django:
            return 'add a unique tie-breaker: .order_by(..., "pk")'
        if alchemy:
            return "add a unique tie-breaker: .order_by(..., Model.id)"
        return f"add a unique tie-breaker, e.g. ORDER BY {_shorten(verdict.order_text)}, id"
    if verdict.verb != "select":
        return "match RETURNING rows by key, not by position"
    if django:
        return "add .order_by(...) to the queryset"
    if alchemy:
        return "add .order_by(...) to the query"
    if text is None:
        return "add .order_by(...) or ORDER BY to the query"
    return "add ORDER BY to the query"


def _is_text(frames: list[types.FrameType]) -> bool | None:
    """Did the user hand SQLAlchemy plain SQL? None if unknown: its asyncio layer hides the frames."""
    for frame in frames:
        name = frame.f_code.co_name
        if name == "exec_driver_sql":
            return True
        if name == "_execute_clauseelement":
            return type(frame.f_locals.get("elem")).__name__ == "TextClause"
    return None


def _shorten(text: str, width: int = 80) -> str:
    return text if len(text) <= width else "..."


def subclass(base: type, low: type, driver: type, cache: "dict[type, type]") -> type:
    """A class that behaves as `base`, with `low` between it and the driver's own class.

    `low` comes after the user's class in the MRO, so it sees what really reaches the driver.
    """
    if issubclass(base, low):
        return base
    made = cache.get(base)
    if made is None:
        names = {"__module__": base.__module__, "__qualname__": base.__qualname__, "__doc__": base.__doc__}
        bases = (low,) if base is driver else (base, low)
        try:
            made = types.new_class(base.__name__, bases, {}, lambda ns: ns.update(names))
        except TypeError:  # a class that refuses to be subclassed
            made = base
        cache[base] = made
    return made
