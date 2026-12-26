"""Sets: the order in which set and frozenset give out their items.

That order comes from C, so user code is rewritten on import (see `_rewrite`) and calls the
helpers below: `it`, `arg`, `fn`, `added` and `shown`. With no active engine they hand back
their argument. Otherwise a set is replaced, for that one use, by an iterable that yields its
items in the permuted order.

One order per set: while a set is unmodified, all reads give the same order, because CPython
does so and code that pairs `list(s)` with `[f(x) for x in s]` relies on it. The line that reads
a set first therefore decides for it, also when a search enables only some lines: a mix of
natural and shuffled reads of one set would break correct code. `refine` finds the guilty
reader afterwards. Sets with equal content get the same permutation, see `_content`.
"""

from __future__ import annotations

import ast
import builtins
import collections
import copy
import functools
import hashlib
import heapq
import importlib.util
import itertools
import marshal
import os
import sys
import tempfile
import types
import weakref
import zlib
from importlib.machinery import SourceFileLoader
from typing import Any, Callable, Iterable, Iterator, Sequence

from .. import _rewrite, core
from .._patch import Patcher

KIND, POP, REPR = "set.iter", "set.pop", "set.repr"
EXACT = "!"  # "set.iter!@file:line": shuffle at this line only, whichever line read the set first
MAX_READERS = 20
MAX_CONTENT = 1000
# Numbers hash to the same value in every process, so a set of numbers built the same way always
# iterates the same way in CPython. Reporting those lines is mostly noise.
_NUMBERS = {int, float, complex, bool}
NUMBERS_TOO = bool(os.environ.get("ANYORDER_NUMBER_SETS"))
_PLAIN = {int, str, bytes, bool, type(None)}

_ITERATING = {
    id(f)
    for f in (
        list, tuple, dict, enumerate, sum, iter, zip, map, filter, sorted, min, max,
        collections.deque, collections.Counter, collections.OrderedDict, functools.reduce,
        heapq.nlargest, heapq.nsmallest,
        *(getattr(itertools, n) for n in vars(itertools) if not n.startswith("_") and n not in ("repeat", "count")),
    )
}  # fmt: skip
# The arguments that these iterate, from and up to. The others may be sets that are kept as they are.
_ONLY = {
    **{id(f): (0, 1) for f in (list, tuple, dict, enumerate, sum, iter, itertools.islice,
                               itertools.accumulate, collections.deque, collections.Counter)},
    **{id(f): (1, 2) for f in (functools.reduce, filter, itertools.starmap, itertools.takewhile,
                               itertools.dropwhile, itertools.filterfalse, heapq.nlargest, heapq.nsmallest)},
}  # fmt: skip
_SHOWING = {id(f) for f in (str, repr, ascii, print, format)}
_JOINERS = (str, bytes, bytearray)
_POOLS = {
    "concurrent.futures._base", "concurrent.futures.thread", "concurrent.futures.process",
    "concurrent.futures.interpreter", "multiprocessing.pool",
}  # fmt: skip


# -- one order per set -----------------------------------------------------------------------


class _Order:
    """The decision made for one set with its present content."""

    __slots__ = ("ref", "ids", "perm", "site", "salt")

    def __init__(self, ref: Any, ids: list[int], site: "core.Site | None", salt: str) -> None:
        self.ref, self.ids, self.site, self.salt = ref, ids, site, salt
        self.perm: "list[int] | None" = None


class _Pops:
    """Items still to be popped from a set, last one first, or how many natural pops to allow.

    Without it every pop would cost a scan of the whole set. It keeps items alive that the
    program discards in between, until the set dies or pops reach them.
    """

    __slots__ = ("ref", "queue", "natural")

    def __init__(self, ref: Any, queue: list[Any], natural: int) -> None:
        self.ref, self.queue, self.natural = ref, queue, natural


class _State:
    """What the adapter remembers during one engine's run."""

    def __init__(self, engine: core.Engine) -> None:
        self.orders: dict[int, _Order] = {}
        self.pops: dict[int, _Pops] = {}
        self.counts: collections.Counter[str] = collections.Counter()
        self.exact = {k.replace(EXACT + "@", "@", 1) for k in engine.only or () if EXACT + "@" in k}


def _state(engine: core.Engine) -> _State:
    state = engine.__dict__.get("_sets")
    return state or engine.__dict__.setdefault("_sets", _State(engine))


def _remember(table: dict[int, Any], owner: Any, make: Callable[[Any], Any]) -> Any:
    """Keep an entry for as long as `owner` lives, without keeping it alive."""
    key = id(owner)

    def forget(ref: Any) -> None:
        entry = table.get(key)
        if entry is not None and entry.ref is ref:
            del table[key]

    entry = table[key] = make(weakref.ref(owner, forget))
    return entry


class _Read:
    """One place in the source at which a set is read."""

    __slots__ = ("site", "fix", "wary")

    def __init__(self, site: core.Site, fix: str, wary: bool) -> None:
        self.site, self.fix, self.wary = site, fix, wary


def _content(items: list[Any]) -> "str | None":
    """Names the content of a set of plain values, for a salt that equal sets share.

    Two sets with equal content nearly always iterate alike in CPython, a copy above all, and
    code that numbers the parts of both in parallel works. None: the items could run user code.
    """
    if len(items) > MAX_CONTENT or not all(type(x) in _PLAIN for x in items):
        return None
    text = "\0".join(sorted(map(repr, items)))
    return f"set:{hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()[:16]}"


def _permutation(engine: core.Engine, s: Any, raw: list[Any], read: _Read) -> "list[int] | None":
    state, site = _state(engine), read.site
    ids = [id(x) for x in raw]
    order = state.orders.get(id(s))
    if order is None or order.ref() is not s or order.ids != ids:
        state.counts[site.key] += 1
        salt = _content(raw) or f"{site.key}#{state.counts[site.key]}"
        decider = None if read.wary else site
        order = _remember(state.orders, s, lambda ref: _Order(ref, ids, decider, salt))
        if not read.wary:
            with core.paused():  # the engine may call repr() of the items, which is user code
                order.perm = engine.order(site.kind, raw, site=site, fix=read.fix, salt=salt)
    elif order.site is not None and order.site.key != site.key:
        _note_reader(engine, order.site, site)
    if site.key in state.exact:
        exact = core.Site(site.kind + EXACT, site.file, site.line, site.func)
        with core.paused():
            return engine.order(exact.kind, raw, site=exact, fix=read.fix, salt=order.salt)
    return order.perm


def _note_reader(engine: core.Engine, decider: core.Site, reader: core.Site) -> None:
    stats = engine.sites.get(decider.key)
    if stats is None:
        return
    readers = stats.__dict__.setdefault("readers", [])
    if reader.key in readers or len(readers) >= MAX_READERS:
        return
    readers.append(reader.key)
    places = [key.split("@", 1)[1] for key in readers[:3]]
    here = decider.file + ":"
    places = [f"line {p[len(here):]}" if p.startswith(here) else p for p in places]
    stats.detail = f"the same set is read again at {', '.join(places)}{', ...' if len(readers) > 3 else ''}"


def refine(only: Iterable[str], readers: Sequence[str], fails: Callable[[frozenset[str]], bool]) -> frozenset[str]:
    """Find which line depends on the order of a set that several lines read.

    only: the culprits found, all needed to make the target fail. readers: for one set.* key in
    it, that key followed by SiteStats.readers. fails(keys) reruns the target. Returns `only`
    with that key replaced by an exact one ("set.iter!@file:line"), if precisely one reader makes
    the target fail by itself. Otherwise the readers depend on each other and `only` is returned.
    """
    only = frozenset(only)
    rest = only - {readers[0]}
    guilty = [r for r in (rest | {k.replace("@", EXACT + "@", 1)} for k in readers) if fails(frozenset(r))]
    return frozenset(guilty[0]) if len(guilty) == 1 else only


# -- stand-ins for a set during one use --------------------------------------------------------


class _Shuffled:
    """Iterable over a set. The order is chosen when iteration starts, as for a real set."""

    __slots__ = ("_set", "_read")

    def __init__(self, s: Any, read: _Read) -> None:
        self._set, self._read = s, read

    def __iter__(self) -> Iterator[Any]:
        s = self._set
        items = _permuted(s, self._read)
        if items is None:
            return iter(s)
        return iter(items) if type(s) is frozenset else _SetIterator(s, items)


def _permuted(s: Any, read: _Read) -> "list[Any] | None":
    engine = core.current()
    if engine is None or not 2 <= len(s) <= engine.config.max_items:
        return None
    raw = list(s)
    if not NUMBERS_TOO and all(type(x) in _NUMBERS for x in raw):
        return None
    perm = _permutation(engine, s, raw, read)
    return None if perm is None else [raw[i] for i in perm]


class _SetIterator:
    """Behaves like the built-in iterator when the set changes during iteration."""

    __slots__ = ("_set", "_items", "_size")

    def __init__(self, s: "set[Any]", items: list[Any]) -> None:
        self._set: "set[Any] | None" = s
        self._items = iter(items)
        self._size = len(s)

    def __iter__(self) -> "_SetIterator":
        return self

    def __next__(self) -> Any:
        s = self._set
        if s is None:
            raise StopIteration
        if len(s) != self._size:
            self._size = -1  # and it keeps failing, like the original
            raise RuntimeError("Set changed size during iteration")
        for item in self._items:
            if _contains(s, item):  # it may have been swapped for another one
                return item
        self._set = None
        raise StopIteration

    def __length_hint__(self) -> int:
        s = self._set
        return self._items.__length_hint__() if s is not None and len(s) == self._size else 0

    def __reduce__(self) -> Any:
        return iter, (list(copy.copy(self._items)),)


def _contains(s: "set[Any]", item: Any) -> bool:
    try:
        if item in s:
            return True
    except Exception:
        pass
    return any(x is item for x in s)  # its hash changed after it was added


class _Shown:
    """Formats like the set, in the permuted order."""

    __slots__ = ("_set", "_read")

    def __init__(self, s: Any, read: _Read) -> None:
        self._set, self._read = s, read

    def __repr__(self) -> str:
        items = _permuted(self._set, self._read)
        if items is None:
            return repr(self._set)
        text = "{" + ", ".join([repr(x) for x in items]) + "}"
        return text if type(self._set) is set else f"frozenset({text})"


def _pop(s: "set[Any]", read: _Read) -> Any:
    engine = core.current()
    if engine is None or len(s) < 2:
        return s.pop()
    pops = _state(engine).pops.get(id(s))
    if pops is None or pops.ref() is not s or not (pops.queue or pops.natural):
        pops = _plan_pops(engine, s, read)
    while pops.queue:
        item = pops.queue.pop()
        try:
            s.remove(item)
        except Exception:  # discarded since, or its hash changed
            continue
        return item
    pops.natural = max(0, pops.natural - 1)
    return s.pop()


def _plan_pops(engine: core.Engine, s: "set[Any]", read: _Read) -> _Pops:
    items = _permuted(s, read)
    queue = items[::-1] if items is not None else []
    natural = 0 if queue else len(s)
    return _remember(_state(engine).pops, s, lambda ref: _Pops(ref, queue, natural))


# -- helpers that rewritten code calls ---------------------------------------------------------


def it(x: Any, info: Any) -> Any:
    """An expression that is iterated right here."""
    t = type(x)
    if (t is not set and t is not frozenset) or core._active is None:
        return x
    return _stand_in(_Shuffled, x, KIND, info)


def arg(f: Any, x: Any, info: Any) -> Any:
    """An argument of a call to a name that looks like a builtin; f is what the name means."""
    t = type(x)
    if (t is not set and t is not frozenset) or core._active is None:
        return x
    if id(f) in _ITERATING:
        return _stand_in(_Shuffled, x, KIND, info)
    return _stand_in(_Shown, x, REPR, info) if id(f) in _SHOWING else x


def added(target: Any, x: Any, info: Any) -> Any:
    """The right side of `target += x`."""
    t = type(x)
    if (t is not set and t is not frozenset) or core._active is None:
        return x
    return _stand_in(_Shuffled, x, KIND, info) if type(target) in (list, collections.deque) else x


def shown(x: Any, info: Any) -> Any:
    """An expression that is formatted right here."""
    t = type(x)
    if (t is not set and t is not frozenset) or core._active is None:
        return x
    return _stand_in(_Shown, x, REPR, info)


def fn(f: Any, info: Any) -> Any:
    """The function part of a call whose arguments are not evaluated yet."""
    if core._active is None:
        return f
    t = type(f)
    if t is types.BuiltinMethodType:
        owner, name = f.__self__, f.__name__
        if name == "pop":
            if type(owner) is not set or len(owner) < 2:
                return f
            read = _read(POP, info, sys._getframe(1))
            return f if read is None else functools.partial(_pop, owner, read)
        if name == "join":
            start = 0 if isinstance(owner, _JOINERS) else None
        elif name == "extend" or name == "extendleft":
            start = 0 if isinstance(owner, (list, collections.deque)) else None
        elif name == "fromkeys":
            start = 0 if isinstance(owner, type) and issubclass(owner, dict) else None
        elif name == "from_iterable" and owner is itertools.chain:
            return functools.partial(_chained, f, info, sys._getframe(1))
        else:
            start = 0 if id(f) in _ITERATING else None
    elif t is types.MethodType:
        start = 1 if getattr(f.__func__, "__module__", None) in _POOLS else None
    else:
        start = 0 if id(f) in _ITERATING else None
    if start is None:
        return f
    start, stop = _ONLY.get(id(f), (start, None))
    frame = sys._getframe(1)

    def call(*args: Any, **kwargs: Any) -> Any:
        read = [
            _stand_in(_Shuffled, a, KIND, info, frame) if type(a) in (set, frozenset) else a for a in args[start:stop]
        ]
        return f(*args[:start], *read, *(() if stop is None else args[stop:]), **kwargs)

    return call


def _chained(f: Any, info: Any, frame: Any, *args: Any) -> Any:
    """chain.from_iterable(sets): reads what it is given and also each item of it."""
    if len(args) != 1:
        return f(*args)

    def read(x: Any) -> Any:
        return _stand_in(_Shuffled, x, KIND, info, frame) if type(x) in (set, frozenset) else x

    return f(map(read, read(args[0])))


def _stand_in(cls: Any, x: Any, kind: str, info: Any, frame: Any = None) -> Any:
    if len(x) < 2 or core.current() is None:
        return x
    read = _read(kind, info, frame or sys._getframe(2))
    return x if read is None else cls(x, read)


def _read(kind: str, info: Any, frame: Any) -> "_Read | None":
    engine = core.current()
    code = frame.f_code
    if engine is None or not engine.config.is_user_file(code.co_filename):
        return None
    line, fix, passed = info
    with core.own_io():
        path = os.path.abspath(code.co_filename)
    site = core.Site(kind, path, line, code.co_name)
    wary = passed is not None and not all(_is_rewritten(name, frame, engine) for name in passed)
    return _Read(site, fix, wary)


def _is_rewritten(name: str, frame: Any, engine: core.Engine) -> bool:
    """Whether the function that a dotted name means is user code, so its reads were seen."""
    root, *attrs = name.split(".")
    obj = frame.f_locals.get(root, frame.f_globals.get(root))
    for attr in attrs:
        if isinstance(obj, types.ModuleType):
            obj = vars(obj).get(attr)
        else:
            cls = obj if isinstance(obj, type) else type(obj)
            obj = next((vars(c)[attr] for c in cls.__mro__ if attr in vars(c)), None)
    obj = getattr(obj, "__func__", obj)
    if not isinstance(obj, (types.FunctionType, type)):
        return False
    module = sys.modules.get(obj.__module__)
    return engine.config.is_user_file(getattr(module, "__file__", None) or "")


# -- rewriting on import -----------------------------------------------------------------------


def _stamp() -> str:
    """Changes with the rewriter, so that a stale cache is never read."""
    try:
        with open(_rewrite.__file__, "rb") as file:
            return f"{zlib.crc32(file.read()):08x}"
    except OSError:
        return "0"


_STAMP = _stamp()
_config: "core.Config | None" = None
_pytest_rewrite: Any = None  # _pytest.assertion.rewrite, while patched
_pytest_tail = ""


def set_roots(roots: Iterable[str] = (), ignore_files: Iterable[str] = ()) -> None:
    """Say which files to rewrite: those that a Config with the same arguments calls user files.

    Call it before user code is imported. The default is the working directory at install time.
    """
    global _config
    _config = core.Config(roots=tuple(roots), ignore_files=tuple(ignore_files))
    _set_pytest_tail()


def compile_source(source: Any, filename: str) -> types.CodeType:
    """Like compile(source, filename, "exec"), rewritten. For code that is run, not imported."""
    try:
        tree = ast.parse(source, filename)
        text = source if isinstance(source, str) else importlib.util.decode_source(source)
        if _rewrite.transform(tree, text):
            return compile(tree, filename, "exec", dont_inherit=True)
    except Exception:
        pass
    return compile(source, filename, "exec", dont_inherit=True)


def install(patch: Patcher) -> None:
    if _config is None:
        set_roots()
    # A fallback for functions that something runs with other globals than their module's.
    setattr(builtins, _rewrite.HELPER, sys.modules[__name__])
    original = SourceFileLoader.get_code

    @functools.wraps(original)
    def get_code(self: Any, fullname: str) -> Any:
        # Loaders that compile in their own way (typeguard, beartype, ...) are left alone.
        if type(self) is SourceFileLoader and not _importing_asyncio():
            path = self.get_filename(fullname)
            if _config is not None and _config.is_user_file(path):
                with core.own_io():
                    code = _load(self, path)
                if code is not None:
                    return code
        return original(self, fullname)

    patch.setattr(SourceFileLoader, "get_code", get_code)
    patch.when_imported("_pytest.assertion.rewrite", lambda module: _patch_pytest(patch, module))
    patch.when_imported("runpy", lambda module: _patch_runpy(patch, module))


def _importing_asyncio() -> bool:
    """core.own_io needs all of asyncio. What asyncio itself imports is library code anyway."""
    asyncio = sys.modules.get("asyncio")
    return asyncio is not None and not hasattr(asyncio, "_set_running_loop")


def _patch_runpy(patch: Patcher, module: Any) -> None:
    """runpy.run_path("script.py") compiles by itself."""
    original = getattr(module, "_get_code_from_file", None)
    if original is None:
        return

    @functools.wraps(original)
    def get_code(*args: Any) -> Any:  # returns (code, path), since 3.12 only code
        result = original(*args)
        code = result[0] if isinstance(result, tuple) else result
        path = code.co_filename
        is_pyc = any(str(a).endswith(".pyc") for a in args)
        if is_pyc or _config is None or not _config.is_user_file(path):
            return result
        with core.own_io(), open(path, "rb") as file:
            code = compile_source(file.read(), path)
        return (code, *result[1:]) if isinstance(result, tuple) else code

    patch.setattr(module, "_get_code_from_file", get_code)


def _load(loader: SourceFileLoader, path: str) -> "types.CodeType | None":
    """The rewritten code, from our own cache if possible. None: let Python load the module."""
    try:
        source = loader.get_data(path)
        stats = os.stat(path)
        header = importlib.util.MAGIC_NUMBER + bytes(4)
        header += (int(stats.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
        header += (len(source) & 0xFFFFFFFF).to_bytes(4, "little")
        cache = _cache_path(path)
        code = _read_cache(cache, header)
        if code is None or code.co_filename != path:
            code = compile_source(source, path)
            _write_cache(cache, header, code)
        return code
    except Exception:  # above all SyntaxError: Python reports it with the right traceback
        return None


def _cache_path(path: str) -> "str | None":
    try:
        return f"{os.path.splitext(importlib.util.cache_from_source(path))[0]}.anyorder-{_STAMP}.pyc"
    except NotImplementedError:
        return None


def _read_cache(cache: "str | None", header: bytes) -> "types.CodeType | None":
    try:
        with open(cache or "", "rb") as file:
            data = file.read()
        return marshal.loads(memoryview(data)[16:]) if data[:16] == header else None
    except Exception:
        return None


def _write_cache(cache: "str | None", header: bytes, code: types.CodeType) -> None:
    if cache is None or sys.dont_write_bytecode:
        return
    temporary = ""
    try:
        folder = os.path.dirname(cache)
        os.makedirs(folder, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=folder, prefix=".anyorder-")
        with os.fdopen(fd, "wb") as file:
            file.write(header + marshal.dumps(code))
        os.replace(temporary, cache)
    except OSError:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _patch_pytest(patch: Patcher, module: Any) -> None:
    """Rewrite test modules and conftests after pytest rewrote their asserts.

    After, so that the explanations of failed asserts show the original source. pytest caches
    the result under a name of its own, which gets a suffix here.
    """
    global _pytest_rewrite, _pytest_tail
    original = module.rewrite_asserts

    @functools.wraps(original)
    def rewrite_asserts(mod: ast.Module, source: Any, module_path: "str | None" = None, *args: Any, **kw: Any) -> None:
        original(mod, source, module_path, *args, **kw)
        if module_path and _config is not None and _config.is_user_file(module_path):
            text = source if isinstance(source, str) else importlib.util.decode_source(source)
            _rewrite.transform(mod, text)

    _pytest_rewrite, _pytest_tail = module, module.PYC_TAIL
    patch.setattr(module, "rewrite_asserts", rewrite_asserts)
    patch.setattr(module, "PYC_TAIL", _pytest_tail)  # so that undo restores it
    _set_pytest_tail()


def _set_pytest_tail() -> None:
    module = _pytest_rewrite
    if module is None or _config is None or not hasattr(module.rewrite_asserts, "__wrapped__"):
        return
    # pytest's cache is looked up before our decision, so the name must depend on the config.
    scope = zlib.crc32(repr((_config.roots, _config.ignore_files)).encode("utf-8", "surrogatepass"))
    base, ext = os.path.splitext(_pytest_tail)
    module.PYC_TAIL = f"{base}-anyorder-{_STAMP}-{scope:08x}{ext}"
