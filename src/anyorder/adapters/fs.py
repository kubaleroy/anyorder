"""Directory listings: os.listdir, os.scandir, and what is built on them.

Only the two lowest functions are patched. os.walk, glob and pathlib all call them, once per
directory, so shuffling there gives an order the real file system could have produced: paths of
one directory stay together, top-down stays top-down, and edits of `dirs` steer the walk. The
call stack tells which function the user's line really called.

A real file system repeats its order while a directory does not change, and programs may rely on
that (they pair two listings). So the permutation depends on the directory and its content, not
on how often or where it was listed.
"""

from __future__ import annotations

import glob
import hashlib
import os
import pathlib
import sys
import threading
import warnings
import weakref
from collections import deque
from dataclasses import replace
from itertools import islice
from typing import Any, Callable, Iterator, NamedTuple

from .. import core
from .._patch import Patcher

_FIXES = {
    "fs.listdir": "sort it: sorted(os.listdir(path))",
    "fs.scandir": "sort it: sorted(os.scandir(path), key=lambda entry: entry.name)",
    "fs.walk": "sort inside the loop, first thing: dirs.sort(); files.sort()",
    "fs.fwalk": "sort inside the loop, first thing: dirs.sort(); files.sort()",
    "fs.iterdir": "sort it: sorted(path.iterdir())",
    "fs.rglob": "sort it: sorted(path.rglob(pattern))",
    "fs.iglob": "sort it: sorted(glob.iglob(pattern))",
}
_GLOB_FIX = "sort it: sorted(glob.glob(pattern))"
_PATH_GLOB_FIX = "sort it: sorted(path.glob(pattern))"

_OS_CALLS = {"walk": "fs.walk", "_walk": "fs.walk", "fwalk": "fs.fwalk", "_fwalk": "fs.fwalk"}
_PATH_CALLS = {
    "iterdir": "fs.iterdir", "glob": "fs.glob", "rglob": "fs.rglob",
    "walk": "fs.walk", "_walk": "fs.walk",
}
# These list directories for their own housekeeping, never on behalf of the user's line.
_TEST_TOOLS = {"_pytest", "pytest", "xdist", "pluggy", "py"}


class _Request(NamedTuple):
    engine: core.Engine
    site: core.Site
    fix: str
    detail: str
    directory: str


# -- who is asking ---------------------------------------------------------------------------


def _request(name: str, path: Any) -> _Request | None:
    """Describe the call to os.<name>, or None if this listing is to be left alone."""
    engine = core.current()
    if engine is None:
        return None
    frame: Any = sys._getframe(3)  # past the replacement function
    outermost = None
    while frame is not None and _module(frame) in ("os", "glob", "pathlib"):
        outermost, frame = frame, frame.f_back
    if frame is None:
        return None
    named = (f"fs.{name}", _FIXES[f"fs.{name}"]) if outermost is None else _named(outermost)
    if named is None:
        return None
    kind, fix = named
    caller, detail = _module(frame), _show(path)
    if not engine.config.is_user_file(frame.f_code.co_filename):
        # shutil, tempfile, importlib, zipfile, ... use listings in ways that are their business.
        if caller in sys.stdlib_module_names or caller in _TEST_TOOLS or caller == "anyorder":
            return None
        detail = f"{detail} (listed inside {caller})"
    site = engine.find_site(kind)
    if site is None:
        return None
    if fix is _PATH_GLOB_FIX and "rglob(" in site.source:
        # From 3.13 on, Path.glob and Path.rglob leave the same frames behind.
        site, fix = replace(site, kind="fs.rglob"), _FIXES["fs.rglob"]
    return _Request(engine, site, fix, detail, _identity(path))


def _module(frame: Any) -> str:
    return str(frame.f_globals.get("__name__") or "").partition(".")[0]


def _named(frame: Any) -> tuple[str, str] | None:
    """Kind and fix for a stdlib frame that the user's line called."""
    module, func = _module(frame), frame.f_code.co_name
    if module == "glob":
        if func.startswith("select_"):
            return "fs.glob", _PATH_GLOB_FIX
        return ("fs.glob", _GLOB_FIX) if func == "glob" else ("fs.iglob", _FIXES["fs.iglob"])
    kind = (_OS_CALLS if module == "os" else _PATH_CALLS).get(func)
    if kind is None:
        return None
    return kind, _PATH_GLOB_FIX if kind == "fs.glob" else _FIXES[kind]


def _show(path: Any) -> str:
    if path is None:
        return "."
    if isinstance(path, int):
        return f"file descriptor {path}"
    try:
        return os.fsdecode(path)[:300]
    except (TypeError, ValueError):
        return ""


def _identity(path: Any) -> str:
    """The same text for every way to name a directory."""
    try:
        if isinstance(path, int):
            link = f"/proc/self/fd/{path}"
            if os.path.islink(link):
                return os.readlink(link)
            info = os.stat(path)
            return f"{info.st_dev}:{info.st_ino}"
        return os.path.realpath(os.fsdecode("." if path is None else path))
    except (OSError, TypeError, ValueError):
        return _show(path)


# -- the permutation -------------------------------------------------------------------------

_lock = threading.Lock()
_seen: "weakref.WeakKeyDictionary[core.Engine, dict[str, dict[str, int]]]" = (
    weakref.WeakKeyDictionary()
)


def _salt(request: _Request, names: list[Any]) -> str:
    """Content of the directory, plus a number that tells apart directories with equal content.

    The path itself stays out: temporary directories are named differently in every run, and a
    seed has to give the same order again.
    """
    text = b"\0".join(sorted(os.fsencode(n) for n in names))
    content = hashlib.sha256(text).hexdigest()[:16]
    with _lock:
        twins = _seen.setdefault(request.engine, {}).setdefault(content, {})
        number = twins.setdefault(request.directory, len(twins))
    return f"fs:{content}:{number}"


def _reorder(request: _Request, items: list[Any], names: list[Any]) -> list[Any]:
    engine, site, fix, detail, _ = request
    if not 2 <= len(items) <= engine.config.max_items:
        return items
    perm = engine.order(
        site.kind, names, site=site, fix=fix, detail=detail, salt=_salt(request, names)
    )
    return items if perm is None else [items[i] for i in perm]


class _ScandirIterator:
    """Stands in for os.scandir()'s iterator: same protocol, same warning when left open."""

    def __init__(self, raw: Any, request: _Request) -> None:
        self._raw = raw
        self._request: _Request | None = request
        self._items: deque[Any] = deque()
        self._error: OSError | None = None
        self._drained = False  # nothing left in _raw, which therefore no longer warns
        self._closed = False

    def __iter__(self) -> Iterator[Any]:
        return self

    def __next__(self) -> Any:
        if self._closed:
            raise StopIteration
        if self._request is not None:
            self._load()
        if self._items:
            return self._items.popleft()
        if self._error is not None:
            error, self._error = self._error, None
            raise error
        try:
            return next(self._raw)
        except StopIteration:
            self._closed = True
            raise

    def _load(self) -> None:
        request, self._request = self._request, None
        assert request is not None
        limit = request.engine.config.max_items
        entries: list[Any] = []
        try:
            entries.extend(islice(self._raw, limit + 1))
            self._drained = len(entries) <= limit
        except OSError as exc:
            self._error = exc
        self._items.extend(_reorder(request, entries, [entry.name for entry in entries]))

    def close(self) -> None:
        self._closed = True
        self._items.clear()
        self._raw.close()

    def __enter__(self) -> "_ScandirIterator":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def __del__(self, _warn: Any = warnings.warn) -> None:
        if self._drained and not self._closed:
            _warn(f"unclosed scandir iterator {self!r}", ResourceWarning, source=self)


# -- the patched functions -------------------------------------------------------------------


class _Function:
    """A replacement that behaves like the builtin function it replaces.

    A plain Python function would turn into a method where a class body says
    `scandir = os.scandir`, and would not be found in os.supports_fd.
    """

    def __init__(self, original: Callable[..., Any], call: Callable[..., Any]) -> None:
        self.__wrapped__ = original
        self.__name__ = self.__qualname__ = original.__name__
        self.__module__ = "os"
        self.__doc__ = original.__doc__
        self._call = call

    def __call__(self, path: Any = None) -> Any:
        return self._call(self.__wrapped__, path)

    def __eq__(self, other: object) -> bool:
        return other is self or other is self.__wrapped__

    def __hash__(self) -> int:
        return hash(self.__wrapped__)

    def __repr__(self) -> str:
        return repr(self.__wrapped__)

    def __reduce__(self) -> str:
        return self.__name__  # pickled by reference, like any function


def _listdir(original: Callable[..., Any], path: Any) -> Any:
    names = original(path)
    if len(names) < 2 or core._active is None:
        return names
    request = _request("listdir", path)
    return names if request is None else _reorder(request, names, names)


def _scandir(original: Callable[..., Any], path: Any) -> Any:
    raw = original(path)
    if core._active is None:
        return raw
    request = _request("scandir", path)
    return raw if request is None else _ScandirIterator(raw, request)


_CALLS = {"listdir": _listdir, "scandir": _scandir}
# Classes in the standard library that keep their own reference to os.listdir or os.scandir.
_HOLDERS = ((pathlib, "_NormalAccessor"), (glob, "_StringGlobber"))


def install(patch: Patcher) -> None:
    for name, call in _CALLS.items():
        original = getattr(os, name)
        function = _Function(original, call)
        patch.setattr(os, name, function)
        for module, class_name in _HOLDERS:
            holder = getattr(module, class_name, None)
            if getattr(holder, name, None) is original:
                patch.setattr(holder, name, function)
