"""Notices when a test changes state that other tests can see.

Such a test must not run again in this process: a second run would append to the same list or
insert the same rows, and a later, correct test would fail because of us. Only plain and cheap
places are watched: globals of the test's module, attributes of its class, and the values of its
class, module and session fixtures.
"""

from __future__ import annotations

import collections
import sys
from typing import Any, Callable

import pytest

_MAX_ITEMS = {2: 200, 1: 20}  # by depth; of longer ones only the length is compared
_SCALARS = (int, float, complex, bool, str, bytes, type(None))
_MAPPINGS = (dict, collections.defaultdict, collections.OrderedDict, collections.Counter)
# Django's test case sets these on the class anew before every test.
_DJANGO_RESETS = {"client", "async_client", "atomics"}
_SEQUENCES = (list, set, bytearray, collections.deque)


class SharedState:
    """Compares state before a test's first run with the state after it."""

    def __init__(self, item: pytest.Item, is_user_file: Callable[[str], bool]) -> None:
        self._item = item
        self._is_user_file = is_user_file
        self._before = self._look()

    def add_fixtures(self) -> None:
        """Call it after setup, which may have created some of the wider fixtures.

        These may set globals and class attributes, like setUpClass does.
        """
        now = self._look()
        if now.keys() == self._before.keys():
            return
        self._before = {k: v if k[0] == "names" else self._before.get(k, v) for k, v in now.items()}

    def changed(self) -> bool:
        now = self._look()
        return any(key in now and now[key] != state for key, state in self._before.items())

    def _look(self) -> dict[tuple[str, Any], Any]:
        found: dict[tuple[str, Any], Any] = {}
        for owner in (getattr(self._item, "module", None), getattr(self._item, "cls", None)):
            if owner is not None:
                found["names", id(owner)] = self._names(owner)
        info = getattr(self._item, "_fixtureinfo", None)
        for defs in getattr(info, "name2fixturedefs", {}).values():
            for fixture in defs:
                result = getattr(fixture, "cached_result", None)
                if fixture.scope != "function" and result is not None:
                    found["fixture", id(fixture)] = self._state(result[0], 2)
        return found

    def _names(self, owner: Any) -> dict[str, Any]:
        reset = _DJANGO_RESETS if hasattr(owner, "_pre_setup") else ()
        return {
            k: self._state(v, 2)
            for k, v in list(vars(owner).items())
            if k not in reset and not k.startswith(("__", "@"))
        }

    def _state(self, value: Any, depth: int) -> Any:
        """Something that differs if the value was changed. It keeps no reference to objects.

        It asks type(value), never value.__class__: proxies such as Flask's current_app raise there.
        """
        cls = type(value)
        if cls in _SCALARS:
            return value if value == value else "nan"
        try:
            if depth and cls in _MAPPINGS:
                items = [x for pair in value.items() for x in pair] if len(value) <= _MAX_ITEMS[depth] else ()
                return id(value), len(value), [self._state(x, depth - 1) for x in items]
            if depth and cls in _SEQUENCES:
                items = value if len(value) <= _MAX_ITEMS[depth] else ()
                return id(value), len(value), [self._state(x, depth - 1) for x in items]
            if depth and self._is_user_class(cls):
                return id(value), [(k, self._state(v, depth - 1)) for k, v in list(vars(value).items())]
            sqlite3 = sys.modules.get("sqlite3")
            if sqlite3 is not None and issubclass(cls, sqlite3.Connection):
                return id(value), value.total_changes
        except Exception:  # no __dict__, changed by another thread just now, a closed connection
            pass
        return id(value)

    def _is_user_class(self, cls: type) -> bool:
        module = sys.modules.get(cls.__module__)
        return self._is_user_file(getattr(module, "__file__", None) or "")
