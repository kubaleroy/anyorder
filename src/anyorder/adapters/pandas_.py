"""pandas: ties of a sort with the default, unstable algorithm.

Nearly everything else in pandas has a documented order (groupby, merge, unique, nlargest,
value_counts since 3.0) and is left alone. The docstrings of `sort_values`, `sort_index` and
`Series.argsort` say:

    `mergesort` and `stable` are the only stable algorithms, which preserve the relative order
    of equal keys.

The default is "quicksort". It happens to be stable for up to 16 rows, so a small test passes
where production data does not. The docstrings also say "The sort order is deterministic for a
given input", so the same keys always get the same permutation here.

Left alone: several sort columns and MultiIndex (the docs say `kind` is ignored there, and not
what happens instead), missing keys among each other, axis=1.
"""

from __future__ import annotations

import functools
import hashlib
import sys
import warnings
from typing import Any, Callable

from .._patch import Patcher
from ..core import Engine, Site, current

_KIND = "pandas.sort-ties"
_UNSTABLE = (None, "quicksort", "heapsort")


def install(patch: Patcher) -> None:
    patch.when_imported("pandas", lambda pd: _install(pd, patch))


def _install(pd: Any, patch: Patcher) -> None:
    def wrap(cls: Any, name: str, make: Callable[[Any, Any], Any]) -> None:
        original = getattr(cls, name)
        patch.setattr(cls, name, functools.wraps(original)(make(pd, original)))

    wrap(pd.DataFrame, "sort_values", _sorter)
    wrap(pd.Series, "sort_values", _sorter)
    wrap(pd.DataFrame, "sort_index", _sorter)
    wrap(pd.Series, "sort_index", _sorter)
    wrap(pd.Series, "argsort", _argsort)


def _enter(size: int) -> "tuple[Engine, Site] | None":
    engine = current()
    if engine is None or not 2 <= size <= engine.config.max_items or engine.config.kind_ignored(_KIND):
        return None
    # Frame 0 is this function, 1 the wrapper, 2 its caller. pandas sorts internally, too.
    caller = sys._getframe(2).f_globals.get("__name__") or ""
    if caller.partition(".")[0] in ("pandas", "anyorder"):
        return None
    site = engine.find_site(_KIND)
    return None if site is None else (engine, site)


class _Rows:
    """Rows in the given order as plain values, read only when asked for."""

    def __init__(self, data: Any, order: Any) -> None:
        self.data, self.order = data, order

    def __len__(self) -> int:
        return len(self.order)

    def __getitem__(self, i: int) -> Any:
        part = self.data.iloc[[self.order[i]]]
        return tuple(part.to_numpy(dtype=object)[0]) if part.ndim == 2 else (part.index[0], part.tolist()[0])


def _sorter(pd: Any, original: Any) -> Any:
    by_index = original.__name__ == "sort_index"

    def wrapper(data: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("kind") not in _UNSTABLE or kwargs.get("axis", 0) not in (0, "index", "rows"):
            return original(data, *args, **kwargs)
        found = _enter(len(data))
        if found is None or (by_index and (data.index.nlevels > 1 or kwargs.get("level") is not None)):
            return original(data, *args, **kwargs)
        by = args[0] if args else kwargs.get("by")
        if isinstance(by, list) and len(by) != 1:
            return original(data, *args, **kwargs)
        engine, site = found
        user_key = kwargs.get("key")
        keys: list[Any] = []

        def capture(values: Any) -> Any:
            keys.append(values if user_key is None else user_key(values))
            return keys[-1]

        try:
            # pandas resolves the key (a column, an index level, the result of `key`).
            probe = {k: v for k, v in kwargs.items() if k != "inplace"}
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # the real call below warns
                original(data, *args, **{**probe, "key": capture})
            (key,) = keys
            order, ties, salt = _stable_order(pd, key, kwargs)
        except Exception:
            return original(data, *args, **kwargs)
        name = by[0] if isinstance(by, list) else by
        perm = engine.order(
            _KIND, _Rows(data, order), ties=ties, salt=salt, site=site, fix=_fix(by_index, name)  # type: ignore[arg-type]
        )
        if perm is None:
            if user_key is not None:  # do not call it twice
                kwargs["key"] = lambda values: key
            return original(data, *args, **kwargs)
        # Let pandas do the move, so that inplace, ignore_index, attrs, ... work as ever.
        rank = _inverse(order[perm])
        make = pd.Index if by_index else functools.partial(pd.Series, index=data.index)
        kwargs.update(key=lambda values: make(rank), ascending=True, kind="stable")
        return original(data, *args, **kwargs)

    return wrapper


def _argsort(pd: Any, original: Any) -> Any:
    def argsort(series: Any, *args: Any, **kwargs: Any) -> Any:
        kind = args[1] if len(args) > 1 else kwargs.get("kind")
        found = None if kind not in _UNSTABLE or kwargs.get("stable") else _enter(len(series))
        result = original(series, *args, **kwargs)
        if found is None or len(args) > 2 or series.hasnans:
            return result
        engine, site = found
        try:
            _, ties, salt = _stable_order(pd, series, {})
        except Exception:
            return result
        order = result.to_numpy()
        perm = engine.order(
            _KIND, _Rows(series, order), ties=ties, salt=salt, site=site, fix='pass kind="stable"'  # type: ignore[arg-type]
        )
        if perm is not None:
            result = result.copy()
            result.iloc[:] = order[perm]
        return result

    return argsort


def _stable_order(pd: Any, key: Any, kwargs: dict) -> "tuple[Any, list[int], str]":
    """Row positions sorted by key, a number per position that is equal for equal keys, and a
    fingerprint of the input."""
    values = pd.Series(key).reset_index(drop=True)
    ascending = kwargs.get("ascending", True)
    ascending = bool(ascending[0] if isinstance(ascending, (list, tuple)) else ascending)
    na_position = kwargs.get("na_position", "last")
    ordered = values.sort_values(ascending=ascending, na_position=na_position, kind="stable")
    order = ordered.index.to_numpy()
    codes = pd.factorize(values)[0][order].tolist()
    # Missing keys (-1) are not equal to anything.
    ties = [code if code >= 0 else -1 - i for i, code in enumerate(codes)]
    digest = hashlib.sha1(pd.util.hash_pandas_object(values, index=False).to_numpy().tobytes())
    return order, ties, f"pandas:{digest.hexdigest()}:{ascending}:{na_position}"


def _inverse(order: Any) -> Any:
    rank = order.copy()
    rank[order] = range(len(order))
    return rank


def _fix(by_index: bool, name: Any) -> str:
    if by_index or not isinstance(name, str):
        return 'pass kind="stable"'
    return f'pass kind="stable", or add a unique column: .sort_values(["{name}", "<unique column>"])'
