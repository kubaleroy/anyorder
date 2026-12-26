"""PyMongo 4.9 and later: find() without a sort, and aggregate() whose last order is nobody's.

Documents change places only within a batch the server sent, so cursors stay as lazy as before.
Capped collections promise insertion order, and a view may end in a sort: before anything is
shuffled the server is asked what kind of collection this is.
"""

from __future__ import annotations

import functools
from collections import deque
from typing import Any

from .. import core
from .._patch import Patcher

_FIND_FIX = 'add a sort on a unique field: .find(...).sort("_id")'
_AGGREGATE_FIX = 'add a sort as the last stage: {"$sort": {"_id": 1}}'

_TAILABLE = 2
_NEAR = {"$near", "$nearSphere", "$geoNear"}
# Stages that neither define an order nor (like $unwind) yield documents that belong in sequence.
_ORDER_FREE = {
    "$match", "$project", "$addFields", "$set", "$unset", "$replaceRoot", "$replaceWith", "$lookup",
    "$group", "$sample",
}


def _mentions_near(query: Any) -> bool:
    if isinstance(query, dict):
        return any(k in _NEAR or _mentions_near(v) for k, v in query.items())
    if isinstance(query, (list, tuple)):
        return any(map(_mentions_near, query))
    return False


def _find_has_no_order(cursor: Any) -> bool:
    return not (
        cursor._ordering
        or cursor._hint  # index order, or {"$natural": 1}: asked for
        or cursor._query_flags & _TAILABLE
        or _mentions_near(cursor._spec)
        or "$orderby" in cursor._spec
    )


def _pipeline_has_no_order(pipeline: Any) -> bool:
    if not isinstance(pipeline, (list, tuple)):
        return False
    stages = [next(iter(stage), "") if isinstance(stage, dict) else "" for stage in pipeline]
    if "$group" in stages:  # whatever came before, the groups come out in any order
        stages = stages[len(stages) - 1 - stages[::-1].index("$group"):]
    return all(s in _ORDER_FREE for s in stages) and not _mentions_near(pipeline)


def _plain(options: dict[str, Any]) -> bool:
    return not options.get("capped") and "viewOn" not in options


def _reorder(
    engine: core.Engine, site: core.Site, cursor: Any, query: Any, fix: str, offset: int
) -> None:
    collection = cursor._collection.full_name
    text = " ".join(repr(query).split())
    documents = engine.apply(
        site.kind,
        list(cursor._data),
        site=site,
        fix=fix,
        detail=f"{collection} {text}"[:300],
        salt=f"mongo:{collection}:{text}:{offset}",  # an unchanged collection repeats its order
    )
    cursor._data = deque(documents)


def _active(kind: str) -> tuple[core.Engine, core.Site] | None:
    engine = core.current()
    site = None if engine is None else engine.find_site(kind)
    return None if engine is None or site is None else (engine, site)


def _patch_cursor(patch: Patcher, module: Any) -> None:
    cls = module.Cursor
    original = cls._refresh

    @functools.wraps(original)
    def _refresh(self: Any) -> int:
        fetched = 0 if self._data else original(self)
        source = _active("mongo.find") if fetched > 1 and _find_has_no_order(self) else None
        if source and _is_plain(self._collection):
            _reorder(*source, self, self._spec, _FIND_FIX, self._retrieved)
        return len(self._data)

    patch.setattr(cls, "_refresh", _refresh)


def _patch_async_cursor(patch: Patcher, module: Any) -> None:
    cls = module.AsyncCursor
    original = cls._refresh

    @functools.wraps(original)
    async def _refresh(self: Any) -> int:
        fetched = 0 if self._data else await original(self)
        source = _active("mongo.find") if fetched > 1 and _find_has_no_order(self) else None
        if source and await _is_plain_async(self._collection):
            _reorder(*source, self, self._spec, _FIND_FIX, self._retrieved)
        return len(self._data)

    patch.setattr(cls, "_refresh", _refresh)


def _patch_collection(patch: Patcher, module: Any) -> None:
    original = module.Collection.aggregate

    @functools.wraps(original)
    def aggregate(self: Any, pipeline: Any, *args: Any, **kwargs: Any) -> Any:
        cursor = original(self, pipeline, *args, **kwargs)
        source = _active("mongo.aggregate") if _reorderable(cursor, pipeline) else None
        if source and _is_plain(self):
            _reorder(*source, cursor, pipeline, _AGGREGATE_FIX, 0)
        return cursor

    patch.setattr(module.Collection, "aggregate", aggregate)


def _patch_async_collection(patch: Patcher, module: Any) -> None:
    original = module.AsyncCollection.aggregate

    @functools.wraps(original)
    async def aggregate(self: Any, pipeline: Any, *args: Any, **kwargs: Any) -> Any:
        cursor = await original(self, pipeline, *args, **kwargs)
        source = _active("mongo.aggregate") if _reorderable(cursor, pipeline) else None
        if source and await _is_plain_async(self):
            _reorder(*source, cursor, pipeline, _AGGREGATE_FIX, 0)
        return cursor

    patch.setattr(module.AsyncCollection, "aggregate", aggregate)


def _reorderable(cursor: Any, pipeline: Any) -> bool:
    return len(cursor._data) > 1 and _pipeline_has_no_order(pipeline)


def _is_plain(collection: Any) -> bool:
    try:
        return _plain(collection.options())
    except Exception:  # not allowed to ask: do not shuffle
        return False


async def _is_plain_async(collection: Any) -> bool:
    try:
        return _plain(await collection.options())
    except Exception:
        return False


def install(patch: Patcher) -> None:
    for module, func in (
        ("pymongo.synchronous.cursor", _patch_cursor),
        ("pymongo.asynchronous.cursor", _patch_async_cursor),
        ("pymongo.synchronous.collection", _patch_collection),
        ("pymongo.asynchronous.collection", _patch_async_collection),
    ):
        patch.when_imported(module, functools.partial(func, patch))
