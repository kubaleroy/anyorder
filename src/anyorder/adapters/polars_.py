"""polars: rows whose order the documentation leaves open.

docs/polars.md lists every operation with its promise and the source of that claim. In short,
these are shuffled: group_by, unique, join and lazy pivot without `maintain_order`; join_where,
unpivot, top_k/bottom_k, value_counts, mode, pl.union, partition_by(maintain_order=False);
SQL whose top level joins, groups or deduplicates without ORDER BY; and the ties of a sort.

How it works:
- Calls made by polars itself are passed through, so an eager method that is built on a lazy one
  is shuffled once. Callbacks of the user that run inside polars are still seen.
- While shuffling, the original runs with `maintain_order=True`. That is one of the orders it may
  return anyway, and it makes the permutation reproducible: polars' own order varies between runs.
- Eager results are permuted with `Engine.order`. Lazy results get a sort on a shuffled row
  number, a native plan node that keeps schema, column pairing and optimizations.
"""

from __future__ import annotations

import copy
import functools
import inspect
import re
import sys
import weakref
from typing import Any, Callable, Iterable, NamedTuple, Sequence

from .._patch import Patcher
from ..core import Engine, Site, current

_TMP = "__anyorder_"
_PLAN_READ = "the program reads a query plan, which Anyorder's own sort nodes change"
# These show plans and expressions in messages: polars itself, and pytest in a failure report.
_PLAN_SHOWERS = ("polars", "_pytest", "pytest", "reprlib", "pprint", "traceback", "anyorder")
_SORT_FIX = 'sort the result: .sort("key")'


def install(patch: Patcher) -> None:
    patch.when_imported("polars", lambda pl: _Adapter(pl, patch).install())


class _Call(NamedTuple):
    engine: Engine
    site: Site

    @property
    def shuffling(self) -> bool:
        return self.engine.mode == "shuffle"


class _LazyGroups(NamedTuple):
    """What a LazyGroupBy was made from; the object itself does not tell."""

    site: Site
    fix: str
    frame: Any  # None when its rows cannot be regrouped safely
    keys: list[str]


class _Rows:
    """Rows of a frame as tuples, read only when asked for."""

    def __init__(self, frame: Any) -> None:
        self.frame = frame

    def __len__(self) -> int:
        return self.frame.height

    def __getitem__(self, i: int) -> Any:
        return self.frame.row(i)


class _Blocks:
    """Consecutive rows that belong together, shown by their first row."""

    def __init__(self, frame: Any, sizes: list[int]) -> None:
        self.frame = frame
        self.blocks: list[range] = []
        start = 0
        for size in sizes:
            if size:
                self.blocks.append(range(start, start + size))
            start += size
        self.total = start

    def __len__(self) -> int:
        return len(self.blocks)

    def __getitem__(self, i: int) -> Any:
        return self.frame.row(self.blocks[i][0])


def _enter(kind: str) -> _Call | None:
    """The engine and source line for a call by the program, or None to pass through."""
    engine = current()
    if engine is None:
        return None
    # Frame 0 is this function, 1 the wrapper, 2 its caller.
    caller = sys._getframe(2).f_globals.get("__name__") or ""
    if caller.partition(".")[0] in ("polars", "anyorder") or engine.config.kind_ignored(kind):
        return None
    site = engine.find_site(kind)
    return None if site is None else _Call(engine, site)


def _default(func: Any, name: str) -> Any:
    param = inspect.signature(func).parameters.get(name)
    return inspect.Parameter.empty if param is None else param.default


def _stable_fix(keys: Iterable[Any]) -> str:
    return f"pass maintain_order=True, or sort the result: .sort({_quoted(keys)})"


def _quoted(keys: Iterable[Any]) -> str:
    names = list(keys)
    if not names or len(names) > 4 or not all(isinstance(k, str) for k in names):
        return '"key"'
    return ", ".join(f'"{k}"' for k in names)


class _Adapter:
    def __init__(self, pl: Any, patch: Patcher) -> None:
        self.pl = pl
        self.patch = patch
        self.planned: weakref.WeakSet[Engine] = weakref.WeakSet()  # they changed a lazy plan or an Expr

    def install(self) -> None:
        pl = self.pl
        for cls in (pl.DataFrame, pl.LazyFrame):
            self._frame_methods(cls)
        self._eager_groups()
        self._lazy_groups()
        self._partition_by()
        for name in ("unique", "mode", "value_counts", "top_k", "top_k_by", "bottom_k",
                     "bottom_k_by"):
            self._wrap(pl.Series, name, self._series_method(name))
            self._wrap(pl.Expr, name, self._expr_method(name))
        self._wrap(pl.Expr, "sort_by", self._expr_sort_by)
        self._wrap(pl, "union", self._union)
        for owner in (pl, pl.SQLContext, pl.DataFrame, pl.LazyFrame, pl.Series):
            self._wrap(owner, "execute" if owner is pl.SQLContext else "sql", self._sql)
        self._wrap_classmethod(pl.SQLContext, "execute_global", self._sql)
        for name in ("explain", "show_graph", "serialize", "__str__"):
            self._wrap(pl.LazyFrame, name, self._plan_reader)
        for name in ("__str__", "__repr__"):
            self._wrap(pl.Expr, name, self._plan_reader)
        meta = _return_class("polars.expr.meta", "ExprMetaNameSpace")
        for name in ("__eq__", "__ne__", "eq", "ne", "serialize", "tree_format", "show_graph", "pop"):
            if meta is not None:
                self._wrap(meta, name, self._plan_reader)

    # -- patching ----------------------------------------------------------------------------

    def _wrap(self, owner: Any, name: str, make: Callable[[Any], Any]) -> None:
        original = getattr(owner, name, None)
        wrapper = None if original is None else make(original)
        if wrapper is not None and wrapper is not original:
            self.patch.setattr(owner, name, functools.wraps(original)(wrapper))

    def _wrap_classmethod(self, owner: Any, name: str, make: Callable[[Any], Any]) -> None:
        raw = vars(owner).get(name)
        if isinstance(raw, classmethod):
            wrapper = functools.wraps(raw.__func__)(make(raw.__func__))
            self.patch.setattr(owner, name, classmethod(wrapper))

    def _plans(self, engine: Engine) -> None:
        """Note that a lazy plan or an expression is not what the program wrote."""
        if engine.mode == "shuffle":
            self.planned.add(engine)

    def _plan_reader(self, original: Any) -> Any:
        """For what shows a plan instead of running it: the program would see our changes."""

        def reader(*args: Any, **kwargs: Any) -> Any:
            engine = current()
            if engine is not None and engine in self.planned and not engine.spoiled:
                caller = sys._getframe(1).f_globals.get("__name__") or ""
                if caller.partition(".")[0] not in _PLAN_SHOWERS:
                    engine.spoiled = _PLAN_READ
            return original(*args, **kwargs)

        return reader

    # -- shuffling ---------------------------------------------------------------------------

    def _shuffled(self, call: _Call, kind: str, result: Any, fix: str, detail: str = "") -> Any:
        """Permute all rows of a frame or Series."""
        pl, engine = self.pl, call.engine
        if isinstance(result, pl.LazyFrame):
            self._plans(engine)
            seed = engine.event_seed(kind, fix=fix, detail=detail, site=call.site)
            # Not LazyFrame.reverse() for "reverse": it can lose the inner type of a List column.
            return result if seed is None else result.sort(self._random_key(engine, seed))
        if isinstance(result, pl.DataFrame):
            perm = engine.order(kind, _Rows(result), fix=fix, detail=detail, site=call.site)  # type: ignore[arg-type]
            return result if perm is None else result[perm]
        if isinstance(result, pl.Series):
            perm = engine.order(kind, result, fix=fix, detail=detail, site=call.site)  # type: ignore[arg-type]
            return result if perm is None else result.gather(perm)
        return result

    def _random_key(self, engine: Engine, seed: int, length: Any = None) -> Any:
        """Distinct numbers, one per row: sorting by them permutes the rows."""
        pl = self.pl
        length = pl.len() if length is None else length
        if engine.strategy == "reverse":
            return pl.int_range(length, 0, -1)
        return pl.int_range(length).shuffle(seed)

    def _shuffled_blocks(self, call: _Call, kind: str, frame: Any, sizes: list[int], fix: str) -> Any:
        """Permute groups of consecutive rows; the order inside a group is promised."""
        blocks = _Blocks(frame, sizes)
        if blocks.total != frame.height:
            return frame
        perm = call.engine.order(kind, blocks, fix=fix, site=call.site)  # type: ignore[arg-type]
        return frame if perm is None else frame[[row for i in perm for row in blocks.blocks[i]]]

    # -- methods that exist on both DataFrame and LazyFrame ----------------------------------

    def _frame_methods(self, cls: Any) -> None:
        def join_fix(args: tuple, kwargs: dict) -> str:
            on = kwargs.get("on", args[1] if len(args) > 1 else None)
            keys = [on] if isinstance(on, str) else on if isinstance(on, (list, tuple)) else []
            return f'pass maintain_order="left_right", or sort the result: .sort({_quoted(keys)})'

        def unique_fix(args: tuple, kwargs: dict) -> str:
            subset = kwargs.get("subset", args[0] if args else None)
            keys = [subset] if isinstance(subset, str) else subset
            return _stable_fix(keys if isinstance(keys, (list, tuple)) else [])

        def pivot_fix(args: tuple, kwargs: dict) -> str:
            index = kwargs.get("index")
            keys = [index] if isinstance(index, str) else index
            return _stable_fix(keys if isinstance(keys, (list, tuple)) else [])

        self._wrap(cls, "unique", self._frame_method("polars.unique", unique_fix, True))
        self._wrap(cls, "pivot", self._frame_method("polars.pivot", pivot_fix, True))
        self._wrap(cls, "join", self._frame_method("polars.join", join_fix, "left_right"))
        for name in ("join_where", "unpivot", "top_k", "bottom_k"):
            kind = "polars.top_k" if name == "bottom_k" else f"polars.{name}"
            self._wrap(cls, name, self._frame_method(kind, lambda a, k: _SORT_FIX, None))
        self._wrap(cls, "sort", self._lazy_sort if cls is self.pl.LazyFrame else self._eager_sort)

    def _frame_method(self, kind: str, fix: Callable[[tuple, dict], str], stable: Any) -> Any:
        """`stable` is the maintain_order value that promises an order, None if there is none."""

        def make(original: Any) -> Any:
            default = None if stable is None else _default(original, "maintain_order")
            if default is inspect.Parameter.empty:  # an old version that kept the order
                return original

            def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                if kwargs.get("maintain_order", default) not in (None, False, "none"):
                    return original(self, *args, **kwargs)
                call = _enter(kind)
                if call is None:
                    return original(self, *args, **kwargs)
                if stable is not None and call.shuffling:
                    result = _run_stable(original, stable, self, args, kwargs)
                else:
                    result = original(self, *args, **kwargs)
                return adapter._shuffled(call, kind, result, fix(args, kwargs))

            return wrapper

        adapter = self
        return make

    # -- sort: only rows with equal keys may move --------------------------------------------

    def _lazy_sort(self, original: Any) -> Any:
        kind = "polars.sort-ties"

        def wrapper(frame: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("maintain_order"):
                return original(frame, *args, **kwargs)
            call = _enter(kind)
            if call is None:
                return original(frame, *args, **kwargs)
            by, kwargs = _sort_args(self.pl, args, kwargs)
            flags = _sort_flags(kwargs, len(by))
            if flags is None:
                return original(frame, *by, **kwargs)
            engine, site = call
            self._plans(engine)
            seed = engine.event_seed(kind, site=site, fix=_tie_fix(by))
            if seed is None:
                return original(frame, *by, **kwargs)
            kwargs.update(descending=[*flags[0], False], nulls_last=[*flags[1], False])
            return original(frame, *by, self._random_key(engine, seed), **kwargs)

        return wrapper

    def _eager_sort(self, original: Any) -> Any:
        kind = "polars.sort-ties"

        def wrapper(frame: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("maintain_order"):
                return original(frame, *args, **kwargs)
            call = _enter(kind)
            if call is None:
                return original(frame, *args, **kwargs)
            by, kwargs = _sort_args(self.pl, args, kwargs)
            flags = _sort_flags(kwargs, len(by))
            covers_row = all(isinstance(b, str) for b in by) and set(frame.columns) <= set(by)
            if flags is None or covers_row or not 2 <= frame.height <= call.engine.config.max_items:
                return original(frame, *by, **kwargs)
            try:
                found = self._sorted_with_ties(original, frame, by, flags, kwargs, call.shuffling)
            except Exception:
                found = None
            if found is None:
                return original(frame, *by, **kwargs)
            result, ties = found
            perm = call.engine.order(
                kind, _Rows(result), ties=ties, fix=_tie_fix(by), site=call.site  # type: ignore[arg-type]
            )
            return result if perm is None else result[perm]

        return wrapper

    def _sorted_with_ties(
        self, sort: Any, frame: Any, by: list, flags: tuple, kwargs: dict, stable: bool
    ) -> "tuple[Any, list[int]] | None":
        """The sorted frame and one number per row, equal for neighbours with equal keys.

        The keys are evaluated once and first, on the original rows: they may be random or
        depend on the row number.
        """
        keys: list[Any] = []
        descending: list[bool] = []
        nulls_last: list[bool] = []
        for i, expr in enumerate(by):
            values = frame.select(expr)
            if values.height != frame.height:
                return None
            for column in values.get_columns():
                keys.append(column.alias(f"{_TMP}{len(keys)}"))
                descending.append(flags[0][i])
                nulls_last.append(flags[1][i])
        if not keys:
            return None
        names = [k.name for k in keys]
        options = {**kwargs, "descending": descending, "nulls_last": nulls_last}
        options["maintain_order"] = stable
        result = sort(frame.with_columns(keys), *names, **options)
        ties = result.select(self.pl.struct(names).rle_id()).to_series().to_list()
        return result.drop(names), ties

    def _expr_sort_by(self, original: Any) -> Any:
        kind = "polars.sort-ties"

        def wrapper(expr: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("maintain_order"):
                return original(expr, *args, **kwargs)
            call = _enter(kind)
            if call is None:
                return original(expr, *args, **kwargs)
            by, kwargs = _sort_args(self.pl, args, kwargs)
            flags = _sort_flags(kwargs, len(by))
            if flags is None:
                return original(expr, *by, **kwargs)
            engine, site = call
            self._plans(engine)
            seed = engine.event_seed(kind, site=site, fix=_tie_fix(by))
            if seed is None:
                return original(expr, *by, **kwargs)
            # Not pl.len(): the sorted expression may be filtered. A str key names one column.
            first = self.pl.col(by[0]) if isinstance(by[0], str) else by[0]
            if not isinstance(first, self.pl.Expr) or first.meta.has_multiple_outputs():
                return original(expr, *by, **kwargs)
            kwargs.update(descending=[*flags[0], False], nulls_last=[*flags[1], False])
            key = self._random_key(engine, seed, first.len())
            return original(expr, *by, key, **kwargs)

        return wrapper

    # -- group_by ----------------------------------------------------------------------------

    def _eager_groups(self) -> None:
        kind = "polars.group_by"
        cls = _return_class("polars.dataframe.group_by", "GroupBy")
        if cls is None:
            return
        adapter = self

        def make_group_by(original: Any) -> Any:
            def group_by(frame: Any, *by: Any, **kwargs: Any) -> Any:
                call = None if kwargs.get("maintain_order") else _enter(kind)
                if call is None:
                    return original(frame, *by, **kwargs)
                by = _reusable(by)
                groups = original(frame, *by, **kwargs)
                groups._anyorder = (call.site, _stable_fix(_flat(by)), adapter._plain_keys(by, kwargs))
                return groups

            return group_by

        def entered(groups: Any) -> "tuple[_Call, str, list[str], Any] | None":
            engine, tag = current(), getattr(groups, "_anyorder", None)
            if engine is None or tag is None:
                return None
            call = _Call(engine, tag[0])
            source = copy.copy(groups)
            source._anyorder = None
            source.maintain_order = call.shuffling
            return call, tag[1], tag[2], source

        def make_agg(original: Any) -> Any:
            def agg(groups: Any, *args: Any, **kwargs: Any) -> Any:
                found = entered(groups)
                if found is None:
                    return original(groups, *args, **kwargs)
                call, fix, _, source = found
                return adapter._shuffled(call, kind, original(source, *args, **kwargs), fix)

            return agg

        def make_head(original: Any) -> Any:
            def head(groups: Any, *args: Any, **kwargs: Any) -> Any:
                found = entered(groups)
                if found is None or not found[2]:
                    return original(groups, *args, **kwargs)
                call, fix, keys, source = found
                result = original(source, *args, **kwargs)
                sizes = adapter._run_lengths(result, keys)
                if sizes is None:
                    return result
                return adapter._shuffled_blocks(call, kind, result, sizes, fix)

            return head

        def make_map_groups(original: Any) -> Any:
            def map_groups(groups: Any, function: Any) -> Any:
                found = entered(groups)
                if found is None:
                    return original(groups, function)
                call, fix, _, source = found
                sizes: list[int] = []

                @functools.wraps(function, updated=())
                def measured(group: Any) -> Any:
                    out = function(group)
                    sizes.append(getattr(out, "height", 0))
                    return out

                result = original(source, measured)
                return adapter._shuffled_blocks(call, kind, result, sizes, fix)

            return map_groups

        def make_iter(original: Any) -> Any:
            def __iter__(groups: Any) -> Any:
                found = entered(groups)
                if found is None:
                    return original(groups)
                call, fix, _, source = found
                result = original(source)
                if len(result._group_indices) > call.engine.config.max_items:
                    return result
                names = list(result._group_names)
                perm = call.engine.order(kind, names, fix=fix, site=call.site)
                if perm is not None:
                    names = [names[i] for i in perm]
                    result._group_indices = result._group_indices.gather(perm)
                result._group_names = iter(names)
                return result

            return __iter__

        def make_having(original: Any) -> Any:
            def having(groups: Any, *args: Any, **kwargs: Any) -> Any:
                result = original(groups, *args, **kwargs)
                if result is not groups and hasattr(groups, "_anyorder"):
                    result._anyorder = groups._anyorder
                return result

            return having

        self._wrap(self.pl.DataFrame, "group_by", make_group_by)
        self._wrap(cls, "agg", make_agg)
        self._wrap(cls, "head", make_head)
        self._wrap(cls, "tail", make_head)
        self._wrap(cls, "map_groups", make_map_groups)
        self._wrap(cls, "__iter__", make_iter)
        self._wrap(cls, "having", make_having)

    def _lazy_groups(self) -> None:
        kind = "polars.group_by"
        cls = _return_class("polars.lazyframe.group_by", "LazyGroupBy")
        if cls is None:
            return
        adapter = self
        plain_group_by = self.pl.LazyFrame.group_by

        def make_group_by(original: Any) -> Any:
            def group_by(frame: Any, *by: Any, **kwargs: Any) -> Any:
                call = None if kwargs.get("maintain_order") else _enter(kind)
                if call is None:
                    return original(frame, *by, **kwargs)
                by = _reusable(by)
                keys = adapter._plain_keys(by, kwargs)
                adapter._plans(call.engine)
                if call.shuffling:
                    kwargs["maintain_order"] = True
                groups = original(frame, *by, **kwargs)
                fix = _stable_fix(_flat(by))
                groups._anyorder = _LazyGroups(call.site, fix, frame if keys else None, keys)
                return groups

            return group_by

        def make_agg(original: Any) -> Any:
            def agg(groups: Any, *args: Any, **kwargs: Any) -> Any:
                result = original(groups, *args, **kwargs)
                engine, tag = current(), getattr(groups, "_anyorder", None)
                if engine is None or tag is None:
                    return result
                return adapter._shuffled(_Call(engine, tag.site), kind, result, tag.fix)

            return agg

        def make_blockwise(original: Any) -> Any:
            """head, tail, map_groups: several rows per group, whose order is promised.

            Moves the rows of the input so that the groups are discovered in another order.
            """

            def blockwise(groups: Any, *args: Any, **kwargs: Any) -> Any:
                engine, tag = current(), getattr(groups, "_anyorder", None)
                if engine is None or tag is None or tag.frame is None:
                    return original(groups, *args, **kwargs)
                seed = engine.event_seed(kind, fix=tag.fix, site=tag.site)
                if seed is None:
                    return original(groups, *args, **kwargs)
                pl, rank = adapter.pl, _TMP + "rank"
                frame = (
                    tag.frame.with_columns(adapter._random_key(engine, seed).alias(rank))
                    .sort(pl.col(rank).min().over(tag.keys), maintain_order=True)
                    .drop(rank)
                )
                return original(plain_group_by(frame, tag.keys, maintain_order=True), *args, **kwargs)

            return blockwise

        def make_having(original: Any) -> Any:
            def having(groups: Any, *args: Any, **kwargs: Any) -> Any:
                result = original(groups, *args, **kwargs)
                tag = getattr(groups, "_anyorder", None)
                if tag is not None:
                    # The filter lives in the engine's object and cannot be carried over.
                    result._anyorder = tag._replace(frame=None, keys=[])
                return result

            return having

        self._wrap(self.pl.LazyFrame, "group_by", make_group_by)
        self._wrap(cls, "agg", make_agg)
        for name in ("head", "tail", "map_groups"):
            self._wrap(cls, name, make_blockwise)
        self._wrap(cls, "having", make_having)

    def _plain_keys(self, by: tuple, kwargs: dict) -> list[str]:
        """The key names if all keys are plain columns, else []."""
        keys = _flat(by)
        named = any(k != "maintain_order" for k in kwargs)
        plain = all(isinstance(k, str) and not k.startswith("^") for k in keys)
        return keys if plain and not named else []

    def _run_lengths(self, frame: Any, keys: list[str]) -> "list[int] | None":
        """Rows per group, if the rows of every group are consecutive."""
        try:
            key = self.pl.struct(keys)
            runs = frame.select(key.rle_id()).to_series()
            if frame.height and runs[-1] + 1 != frame.select(key.n_unique()).item():
                return None
            return runs.rle().struct.field("len").to_list()
        except Exception:
            return None

    def _partition_by(self) -> None:
        kind = "polars.partition_by"

        def make(original: Any) -> Any:
            def partition_by(frame: Any, *args: Any, **kwargs: Any) -> Any:
                if kwargs.get("maintain_order", True):
                    return original(frame, *args, **kwargs)
                call = _enter(kind)
                # Without the key in the parts, polars refuses as_dict for an unknown order.
                if call is None or (kwargs.get("as_dict") and not kwargs.get("include_key", True)):
                    return original(frame, *args, **kwargs)
                result = original(frame, *args, **{**kwargs, "maintain_order": call.shuffling})
                fix = "leave maintain_order at its default True"
                items = list(result.items()) if isinstance(result, dict) else result
                perm = call.engine.order(kind, items, fix=fix, site=call.site)
                if perm is None:
                    return result
                items = [items[i] for i in perm]
                return dict(items) if isinstance(result, dict) else items

            return partition_by

        self._wrap(self.pl.DataFrame, "partition_by", make)

    # -- Series and Expr ---------------------------------------------------------------------

    def _series_method(self, name: str) -> Any:
        kind, fix = _column_kind(name), _column_fix(name)

        def make(original: Any) -> Any:
            stable = _default(original, "maintain_order") is False

            def wrapper(series: Any, *args: Any, **kwargs: Any) -> Any:
                call = None if kwargs.get("maintain_order") else _enter(kind)
                if call is None:
                    return original(series, *args, **kwargs)
                if stable and call.shuffling:
                    result = _run_stable(original, True, series, args, kwargs)
                else:
                    result = original(series, *args, **kwargs)
                if name == "value_counts":
                    return self._value_counts(call, result, bool(kwargs.get("sort")), fix)
                return self._shuffled(call, kind, result, fix)

            return wrapper

        return make

    def _value_counts(self, call: _Call, result: Any, by_count: bool, fix: str) -> Any:
        """One row per value; with sort=True only equal counts may swap."""
        kind = "polars.value_counts"
        if result.height > call.engine.config.max_items:
            return result
        value, count = result.columns
        if call.shuffling:
            # There is no maintain_order here, and polars' own order varies between runs.
            try:
                keys = [count, value] if by_count else [value]
                descending = [True, False] if by_count else [False]
                result = result.sort(keys, descending=descending, maintain_order=True)
            except Exception:
                pass  # a value type that cannot be sorted
        if not by_count:
            return self._shuffled(call, kind, result, fix)
        ties = result[count].to_list()
        fix = f'break ties between equal counts: .sort("{count}", "{value}", descending=[True, False])'
        perm = call.engine.order(kind, _Rows(result), ties=ties, fix=fix, site=call.site)  # type: ignore[arg-type]
        return result if perm is None else result[perm]

    def _expr_method(self, name: str) -> Any:
        kind, fix = _column_kind(name), _column_fix(name)

        def make(original: Any) -> Any:
            stable = _default(original, "maintain_order") is False

            def wrapper(expr: Any, *args: Any, **kwargs: Any) -> Any:
                if kwargs.get("maintain_order") or (name == "value_counts" and kwargs.get("sort")):
                    return original(expr, *args, **kwargs)
                call = _enter(kind)
                if call is None:
                    return original(expr, *args, **kwargs)
                if stable and call.shuffling:
                    kwargs["maintain_order"] = True
                result = original(expr, *args, **kwargs)
                self._plans(call.engine)
                seed = call.engine.event_seed(kind, fix=fix, site=call.site)
                if seed is None:
                    return result
                if name in ("top_k", "bottom_k", "value_counts"):  # polars varies between runs
                    result = result.sort(descending=name == "top_k")
                return result.reverse() if call.engine.strategy == "reverse" else result.shuffle(seed)

            return wrapper

        return make

    # -- functions and SQL -------------------------------------------------------------------

    def _union(self, original: Any) -> Any:
        kind = "polars.union"

        def union(*args: Any, **kwargs: Any) -> Any:
            call = _enter(kind)
            how = kwargs.get("how", "vertical")
            if call is None or not str(how).startswith(("vertical", "diagonal")):
                return original(*args, **kwargs)
            if args and hasattr(args[0], "__next__"):
                args = (list(args[0]), *args[1:])
            try:
                # The same rows in a fixed order, so that the permutation is reproducible.
                result = (self.pl.concat if call.shuffling else original)(*args, **kwargs)
            except Exception:
                result = original(*args, **kwargs)
            return self._shuffled(call, kind, result, "use pl.concat, which keeps the order of its inputs")

        return union

    def _sql(self, original: Any) -> Any:
        kind = "polars.sql"
        parameters = list(inspect.signature(original).parameters)
        position = parameters.index("query")

        def sql(*args: Any, **kwargs: Any) -> Any:
            call = _enter(kind)
            if call is None:
                return original(*args, **kwargs)
            query = kwargs.get("query", args[position] if len(args) > position else None)
            result = original(*args, **kwargs)
            if not isinstance(query, str) or not sql_is_unordered(query):
                return result
            detail = " ".join(query.split())[:300]
            return self._shuffled(call, kind, result, "add ORDER BY to the query", detail)

        return sql


def _run_stable(original: Any, stable: Any, self: Any, args: tuple, kwargs: dict) -> Any:
    try:
        return original(self, *args, **{**kwargs, "maintain_order": stable})
    except Exception:
        return original(self, *args, **kwargs)  # raises what the program would have seen


def _column_kind(name: str) -> str:
    return "polars.top_k" if "_k" in name else f"polars.{name}"


def _column_fix(name: str) -> str:
    if name in ("unique", "mode"):
        return "pass maintain_order=True, or add .sort()"
    if name == "value_counts":
        return "sort the result by the value column"
    return "add .sort(descending=True)" if name.startswith("top") else "add .sort()"


def _return_class(module: str, name: str) -> Any:
    return getattr(sys.modules.get(module), name, None)


def _flat(by: tuple) -> list:
    return list(by[0]) if len(by) == 1 and isinstance(by[0], (list, tuple)) else list(by)


def _reusable(by: tuple) -> tuple:
    """The keys, with one-shot iterators read into lists."""
    return tuple(list(b) if hasattr(b, "__next__") else b for b in by)


def _sort_args(pl: Any, args: tuple, kwargs: dict) -> tuple[list, dict]:
    kwargs = dict(kwargs)
    by = [kwargs.pop("by"), *args] if "by" in kwargs else list(args)
    if len(by) == 1 and not isinstance(by[0], (str, bytes, pl.Expr, pl.Series)):
        try:
            by = list(by[0])
        except TypeError:
            pass
    return by, kwargs


def _sort_flags(kwargs: dict, n: int) -> "tuple[list[bool], list[bool]] | None":
    """descending and nulls_last, one per key; None if the call is odd or invalid."""
    flags = []
    for name in ("descending", "nulls_last"):
        value = kwargs.get(name, False)
        value = [value] * n if isinstance(value, bool) else value
        if not isinstance(value, Sequence) or len(value) != n:
            return None
        flags.append(list(value))
    return (flags[0], flags[1]) if n else None


def _tie_fix(by: list) -> str:
    keys = by if len(by) <= 3 and all(isinstance(b, str) for b in by) else ["key"]
    return f'break ties: .sort({_quoted(keys)}, "<unique column>"), or pass maintain_order=True'


# -- SQL: is the order of the result left open? ------------------------------------------------

_SQL_SKIP = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\$\$.*?\$\$", re.S
)
_SQL_TOKEN = re.compile(r"\w+|[^\w\s]")


def sql_is_unordered(query: str) -> bool:
    """True if the outermost SELECT has no ORDER BY and joins, groups or deduplicates.

    A plain SELECT ... WHERE is left alone: LazyFrame.filter promises to keep the order. So is
    UNION ALL, whose parts are concatenated, and ASOF JOIN, where polars says nothing.
    """
    depth, words = 0, []
    for token in _SQL_TOKEN.findall(_SQL_SKIP.sub(" x ", query)):
        if token in "([{":
            depth += 1
        elif token in ")]}":
            depth -= 1
        elif depth == 0:
            words.append(token.upper())
    while words and words[-1] == ";":
        words.pop()
    if not words or words[0] not in ("SELECT", "WITH", "FROM") or ";" in words:
        return False
    pairs = set(zip(words, words[1:]))
    if {("ORDER", "BY"), ("UNION", "ALL"), ("ASOF", "JOIN")} & pairs:
        return False
    operators = {"JOIN", "UNION", "INTERSECT", "EXCEPT"} & set(words)
    # EXCEPT/EXCLUDE after a star lists columns: SELECT * EXCEPT (a).
    if operators == {"EXCEPT"} and ("*", "EXCEPT") in pairs:
        operators = set()
    return bool(operators or {("GROUP", "BY"), ("SELECT", "DISTINCT")} & pairs)
