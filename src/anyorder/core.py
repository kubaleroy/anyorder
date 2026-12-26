"""The engine: decides whether and how a result of unspecified order is permuted.

Adapters intercept a source (a cursor, a directory listing, ...) and ask the engine for a
permutation. The engine attributes the event to the user's source line, keeps statistics,
and answers with a deterministic permutation or with None ("leave it alone").
"""

from __future__ import annotations

import hashlib
import linecache
import os
import random
import re
import site as _site
import sys
import sysconfig
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Hashable, Iterator, Sequence

_PKG_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_IGNORE_RE = re.compile(r"#\s*anyorder:\s*ignore\b", re.I)
MAX_SAMPLE = 6
MAX_SALTS = 50
MAX_ALSO = 3


def _library_dirs() -> tuple[str, ...]:
    dirs = {sysconfig.get_path(k) for k in ("stdlib", "platstdlib", "purelib", "platlib")}
    try:
        dirs.update(_site.getsitepackages())
        dirs.add(_site.getusersitepackages())
    except Exception:
        pass
    return tuple(sorted({os.path.abspath(d) + os.sep for d in dirs if d}))


LIBRARY_DIRS = _library_dirs()


@contextmanager
def own_io() -> Iterator[None]:
    """Hide the running event loop while Anyorder reads files for itself.

    Tools like blockbuster fail a test that does blocking calls inside a loop. Ours are not the
    program's fault.
    """
    asyncio = sys.modules.get("asyncio")
    # The attribute is missing while asyncio is still being imported.
    loop = asyncio._get_running_loop() if hasattr(asyncio, "_set_running_loop") else None
    if loop is None:
        yield
        return
    asyncio._set_running_loop(None)
    try:
        yield
    finally:
        asyncio._set_running_loop(loop)


@dataclass(frozen=True)
class Site:
    """A line of user code that received a result of unspecified order."""

    kind: str  # "fs.listdir", "sql.no-order-by", "polars.group_by", "set.iter", ...
    file: str  # absolute path
    line: int
    func: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}@{self.file}:{self.line}"

    @property
    def source(self) -> str:
        return linecache.getline(self.file, self.line).strip()


@dataclass
class SiteStats:
    site: Site
    events: int = 0  # times this site produced >= 2 reorderable items
    permuted: int = 0  # times the engine really changed the order
    max_items: int = 0
    detail: str = ""  # e.g. the SQL text
    fix: str = ""  # suggested change, one line
    before: list[str] = field(default_factory=list)  # first items of the first permuted event
    after: list[str] = field(default_factory=list)
    salts: list[str] = field(default_factory=list)  # hashed; sites that share one belong together
    also: list[str] = field(default_factory=list)  # other SQL texts met at the same line
    readers: list[str] = field(default_factory=list)  # keys of lines that read the same set later

    def to_dict(self) -> dict[str, Any]:
        s = self.site
        return {
            "key": s.key, "kind": s.kind.rstrip("!"), "file": s.file, "line": s.line, "func": s.func,
            "source": s.source, "events": self.events, "permuted": self.permuted,
            "max_items": self.max_items, "detail": self.detail, "fix": self.fix,
            "before": list(self.before), "after": list(self.after),
            "salts": list(self.salts), "also": list(self.also), "readers": list(self.readers),
        }


@dataclass
class Config:
    # Files under one of these roots are the user's code. Everything else is a library.
    roots: tuple[str, ...] = ()
    # Kinds switched off, by exact kind or prefix ("set", "fs.listdir").
    ignore_kinds: tuple[str, ...] = ()
    # fnmatch patterns on file paths relative to a root.
    ignore_files: tuple[str, ...] = ()
    # Results longer than this are left alone rather than buffered.
    max_items: int = 100_000

    def __post_init__(self) -> None:
        self.roots = tuple(os.path.abspath(r) for r in (self.roots or (os.getcwd(),)))
        self._user: dict[str, bool] = {}

    def is_user_file(self, filename: str) -> bool:
        hit = self._user.get(filename)
        if hit is None:
            with own_io():
                hit = self._user[filename] = self._classify(filename)
        return hit

    def _classify(self, filename: str) -> bool:
        if not filename or filename.startswith("<"):
            return False
        path = os.path.abspath(filename)
        if path.startswith(_PKG_DIR):
            return False
        root = next((r for r in self.roots if path.startswith(r.rstrip(os.sep) + os.sep)), None)
        if root is None:
            return False
        # A virtualenv inside the project is still library code, unless the root itself is in it.
        for lib in LIBRARY_DIRS:
            if path.startswith(lib) and not (root + os.sep).startswith(lib):
                return False
        rel = os.path.relpath(path, root)
        if "site-packages" in rel.split(os.sep):
            return False
        import fnmatch

        return not any(fnmatch.fnmatch(rel, p) for p in self.ignore_files)

    def kind_ignored(self, kind: str) -> bool:
        return any(kind == k or kind.startswith(k + ".") for k in self.ignore_kinds)


class Engine:
    """One run of the program under test.

    mode "record": change nothing, only note which sites produce results of unspecified order.
    mode "shuffle": permute. `only` limits permutation to the given site keys.
    strategy "reverse" gives the largest disturbance; "random" is seeded per event.
    """

    def __init__(
        self,
        config: Config | None = None,
        mode: str = "record",
        seed: int = 0,
        strategy: str = "random",
        only: "set[str] | frozenset[str] | None" = None,
    ) -> None:
        if mode not in ("record", "shuffle"):
            raise ValueError(f"unknown mode {mode!r}")
        if strategy not in ("random", "reverse"):
            raise ValueError(f"unknown strategy {strategy!r}")
        self.config = config or Config()
        self.mode = mode
        self.seed = seed
        self.strategy = strategy
        self.only = None if only is None else frozenset(only)
        self.sites: dict[str, SiteStats] = {}
        # Set by an adapter when shuffling showed in something other than an order, such as a
        # query plan the program printed. A failure of this run then proves nothing.
        self.spoiled = ""
        self._lock = threading.RLock()

    # -- adapters call these -------------------------------------------------------------

    def order(
        self,
        kind: str,
        items: Sequence[Any],
        *,
        detail: str = "",
        fix: str = "",
        ties: "Sequence[Hashable] | None" = None,
        site: Site | None = None,
        salt: "str | None" = None,
    ) -> "list[int] | None":
        """Return a permutation of range(len(items)), or None to leave the result alone.

        ties: one key per item. Only items in a run of consecutive equal keys may swap. Use it
        for sorts whose key has duplicates: the sort order is promised, the tie order is not.
        site: pass it when the source line is already known; otherwise the stack is walked.
        salt: identifies the source and its content. Events with the same salt and length get the
        same permutation at every line, for sources that repeat their order (a directory listed
        twice). Without it each event is permuted differently.
        """
        n = len(items)
        if n < 2 or n > self.config.max_items or self.config.kind_ignored(kind):
            return None
        runs = [(0, n)] if ties is None else _tie_runs(ties)
        if not runs:
            return None
        site = site or self.find_site(kind)
        if site is None:
            return None
        nth, stats = self._note(site, n, detail, fix, salt)
        if not self._enabled(site):
            return None
        perm = list(range(n))
        for start, stop in runs:
            event = f"{site.key}#{nth}" if salt is None else f"salt:{salt}"
            perm[start:stop] = self._permute(perm[start:stop], f"{event}#{start}")
        with self._lock:
            stats.permuted += 1
            if not stats.before:
                lo = runs[0][0]
                hi = min(runs[0][1], lo + MAX_SAMPLE)
                stats.before = [_short(items[i]) for i in range(lo, hi)]
                stats.after = [_short(items[perm[i]]) for i in range(lo, hi)]
        return perm

    def apply(self, kind: str, items: Sequence[Any], **kw: Any) -> list[Any]:
        """Like order(), but return the (possibly permuted) items as a list."""
        perm = self.order(kind, items, **kw)
        return list(items) if perm is None else [items[i] for i in perm]

    def event_seed(
        self,
        kind: str,
        *,
        detail: str = "",
        fix: str = "",
        site: Site | None = None,
        salt: "str | None" = None,
    ) -> "int | None":
        """For lazy sources whose length is unknown: a seed to shuffle with, or None.

        salt: as in order().
        """
        if self.config.kind_ignored(kind):
            return None
        site = site or self.find_site(kind)
        if site is None:
            return None
        nth, stats = self._note(site, 0, detail, fix, salt)
        if not self._enabled(site):
            return None
        with self._lock:
            stats.permuted += 1
        event = f"{site.key}#{nth}" if salt is None else f"salt:{salt}"
        return random.Random(f"{self.seed}|{event}").getrandbits(32)

    def find_site(self, kind: str) -> Site | None:
        """The nearest stack frame that is user code, or None if there is none."""
        frame = sys._getframe(1)
        is_user = self.config.is_user_file
        while frame is not None:
            code = frame.f_code
            if is_user(code.co_filename):
                with own_io():
                    path = os.path.abspath(code.co_filename)
                    site = Site(kind, path, frame.f_lineno, code.co_name)
                    return None if _IGNORE_RE.search(site.source) else site
            frame = frame.f_back
        return None

    # -- internals -----------------------------------------------------------------------

    def _enabled(self, site: Site) -> bool:
        return self.mode == "shuffle" and (self.only is None or site.key in self.only)

    def _note(self, site: Site, n: int, detail: str, fix: str, salt: "str | None") -> tuple[int, SiteStats]:
        with self._lock:
            stats = self.sites.get(site.key)
            if stats is None:
                stats = self.sites[site.key] = SiteStats(site, detail=detail, fix=fix)
            elif site.kind.startswith("sql.") and detail != stats.detail and len(stats.also) < MAX_ALSO:
                if detail not in stats.also:
                    stats.also.append(detail)
            nth = stats.events
            stats.events += 1
            stats.max_items = max(stats.max_items, n)
            if salt is not None and len(stats.salts) < MAX_SALTS:
                short = hashlib.blake2b(salt.encode("utf-8", "replace"), digest_size=6).hexdigest()
                if short not in stats.salts:
                    stats.salts.append(short)
            return nth, stats

    def _permute(self, idx: list[int], salt: str) -> list[int]:
        if self.strategy == "reverse":
            return idx[::-1]
        rng = random.Random(f"{self.seed}|{salt}")
        out = idx[:]
        rng.shuffle(out)
        # An unchanged order would test nothing.
        return out if out != idx else out[1:] + out[:1]


def _tie_runs(ties: Sequence[Hashable]) -> list[tuple[int, int]]:
    runs, start = [], 0
    for i in range(1, len(ties) + 1):
        if i == len(ties) or ties[i] != ties[start]:
            if i - start > 1:
                runs.append((start, i))
            start = i
    return runs


def _short(item: Any, width: int = 60) -> str:
    try:
        text = repr(item)
    except Exception:
        text = f"<{type(item).__name__}>"
    return text if len(text) <= width else text[: width - 3] + "..."


# -- the active engine ---------------------------------------------------------------------

_active: Engine | None = None
_paused = threading.local()


def current() -> Engine | None:
    """The engine in charge right now, or None. Adapters must pass through when None."""
    if _active is None or getattr(_paused, "depth", 0):
        return None
    return _active


@contextmanager
def activate(engine: Engine) -> Iterator[Engine]:
    """Make `engine` the active one, for all threads, until the block ends."""
    global _active
    previous, _active = _active, engine
    try:
        yield engine
    finally:
        _active = previous


@contextmanager
def paused() -> Iterator[None]:
    """Switch Anyorder off in this thread. Adapters use it around their own work."""
    _paused.depth = getattr(_paused, "depth", 0) + 1
    try:
        yield
    finally:
        _paused.depth -= 1
