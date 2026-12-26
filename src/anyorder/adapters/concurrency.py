"""Results in order of completion: as_completed (threads and asyncio) and imap_unordered.

Which task finishes first is chance, but a task that takes a second longer really is later. So
only results that are ready at practically the same moment change places:
- threads and processes: what finishes within HOLD seconds of the first result. Results are never
  held longer, so a consumer that feeds or unblocks other tasks cannot deadlock.
- asyncio: tasks that finish in the same iteration of the event loop. A task woken by another one
  finishes at least one iteration later, so cause and effect are never swapped.
"""

from __future__ import annotations

import functools
import sys
import threading
import time
from typing import Any, Callable, Iterable, Iterator

from .. import core
from .._patch import Patcher

HOLD = 0.005

_FUTURES = "futures.as_completed"
_FUTURES_FIX = (
    "read the results in submission order: [f.result() for f in futures], or executor.map(fn, items)"
)
_ASYNCIO = "asyncio.as_completed"
_ASYNCIO_FIX = "use results = await asyncio.gather(*tasks), which keeps the order of the tasks"
_POOL = "multiprocessing.imap_unordered"
_POOL_FIX = "use pool.imap(fn, items), which is as lazy and keeps the order of the items"


def _source(kind: str) -> tuple[core.Engine, core.Site] | None:
    engine = core.current()
    if engine is None or engine.config.kind_ignored(kind):
        return None
    site = engine.find_site(kind)
    return None if site is None else (engine, site)


# -- concurrent.futures ----------------------------------------------------------------------


class _Finished:
    """Knows which futures have finished without asking each of them again and again."""

    def __init__(self, futures: Iterable[Any]) -> None:
        self.pending = set(futures)  # not yet handed out by as_completed
        self._left = len(self.pending)
        self._finished: set[Any] = set()
        self._lock = threading.Lock()
        self._all = threading.Event()
        for future in list(self.pending):
            future.add_done_callback(self._on_done)

    def _on_done(self, future: Any) -> None:
        with self._lock:
            self._left -= 1
            if future in self.pending:
                self._finished.add(future)
            if not self._left:
                self._all.set()

    def handed_out(self, future: Any) -> None:
        with self._lock:
            self.pending.discard(future)
            self._finished.discard(future)

    def wait(self, seconds: float) -> None:
        self._all.wait(seconds)

    def ready(self) -> int:
        """How many futures as_completed can hand out now without blocking."""
        with self._lock:
            return sum(map(_is_final, self._finished))


def _is_final(future: Any) -> bool:
    # A CANCELLED future that its executor has not noticed yet is done(), but not for as_completed.
    return future._state in ("CANCELLED_AND_NOTIFIED", "FINISHED")


def _reordered(
    original: Callable[..., Iterator[Any]],
    fs: Iterable[Any],
    timeout: float | None,
    engine: core.Engine,
    site: core.Site,
    timeout_error: type[Exception],
) -> Iterator[Any]:
    deadline = None if timeout is None else time.monotonic() + timeout
    fs = set(fs)
    done_before = {f for f in fs if _is_final(f)}
    tracker = _Finished(fs)
    source = original(fs, timeout)
    del fs
    batch: list[Any] = []

    def pull() -> None:
        batch.append(next(source))
        tracker.handed_out(batch[-1])
        done_before.discard(batch[-1])

    try:
        while tracker.pending:
            error = None
            # Futures that were done before the call come first, by contract.
            late: list[Any] = []
            before = set(done_before)
            pull()
            try:
                if before:
                    while done_before:
                        pull()
                    late = [f for f in batch if f not in before]
                    batch[:] = [f for f in batch if f in before]
                else:
                    tracker.wait(_hold(deadline))
                    for _ in range(tracker.ready()):
                        pull()
            except timeout_error as exc:
                error = exc
            before.clear()
            batch[:] = engine.apply(site.kind, batch, site=site, fix=_FUTURES_FIX) + late
            late.clear()
            batch.reverse()
            while batch:
                yield batch.pop()  # like the original, keep no reference to what was handed out
            if error is not None:
                raise error
    finally:
        source.close()  # type: ignore[attr-defined]


def _hold(deadline: float | None) -> float:
    if deadline is None:
        return HOLD
    return max(0.0, min(HOLD, (deadline - time.monotonic()) / 4))


def _patch_futures(patch: Patcher, futures: Any) -> None:
    original = futures.as_completed

    @functools.wraps(original)
    def as_completed(fs: Any, timeout: Any = None) -> Any:
        source = _source(_FUTURES)
        if source is None:
            return original(fs, timeout)
        return _reordered(original, fs, timeout, *source, futures.TimeoutError)

    patch.setattr(futures, "as_completed", as_completed)
    patch.setattr(futures._base, "as_completed", as_completed)


# -- asyncio ---------------------------------------------------------------------------------


class _SameTick:
    """Replaces put_nowait of the queue inside asyncio.as_completed."""

    def __init__(self, queue: Any, todo: Iterable[Any], engine: core.Engine, site: core.Site):
        self._put = queue.put_nowait
        asyncio = sys.modules["asyncio"]
        self._loop = asyncio.get_running_loop()
        self._engine, self._site = engine, site
        self._held: list[Any] = []
        self._tick: Any = None  # the loop iteration that reported what is held
        self._done_before = {f for f in todo if f.done()}
        self._racing = {f for f in todo if isinstance(f, asyncio.Task) or _from_executor(f)}

    def __call__(self, future: Any) -> None:
        if future is None:  # the timeout: everything that made it comes first
            self._flush()
            self._put(None)
            return
        tick = _loop_iteration()
        if self._held and (tick is None or tick is not self._tick):
            self._flush()
        if not self._held:
            self._tick = tick
            self._loop.call_soon(self._flush)
        self._held.append(future)

    def _flush(self) -> None:
        held, self._held = self._held, []
        self._tick = None
        run: list[Any] = []
        previous = None
        for future in held:
            # A bare future is resolved by code, one after the other: that order stays.
            group = 0 if future in self._done_before else 1 if future in self._racing else 2
            if group != previous or group == 2:
                self._release(run)
                run = []
            previous = group
            run.append(future)
        self._release(run)

    def _release(self, run: list[Any]) -> None:
        for future in self._engine.apply(_ASYNCIO, run, site=self._site, fix=_ASYNCIO_FIX):
            self._done_before.discard(future)
            self._racing.discard(future)
            self._put(future)


def _loop_iteration() -> Any:
    """An object that identifies the current iteration of asyncio's own event loops.

    None for others such as uvloop: their iterations cannot be told apart, so nothing is swapped.
    """
    frame: Any = sys._getframe(1)
    while frame is not None and frame.f_code.co_name != "_run_once":
        frame = frame.f_back
    return frame


def _from_executor(future: Any) -> bool:
    callbacks = getattr(future, "_callbacks", None) or ()
    return any("_chain_future" in getattr(c[0], "__qualname__", "") for c in callbacks)


def _started(source: Iterator[Any], engine: core.Engine, site: core.Site) -> Iterator[Any]:
    """Before Python 3.13 asyncio.as_completed is a generator that starts with the first next()."""
    try:
        first = next(source)
    except StopIteration:
        return
    variables = source.gi_frame.f_locals  # type: ignore[attr-defined]
    queue = variables["done"]
    queue.put_nowait = _SameTick(queue, variables["todo"], engine, site)
    yield first
    yield from source


def _patch_asyncio(patch: Patcher, asyncio: Any) -> None:
    original = asyncio.as_completed

    @functools.wraps(original)
    def as_completed(fs: Any, *, timeout: Any = None) -> Any:
        source = _source(_ASYNCIO)
        result = original(fs, timeout=timeout)
        if source is None or asyncio._get_running_loop() is None:
            return result
        if hasattr(result, "gi_frame"):
            return _started(result, *source)
        # Completions are reported by loop callbacks, so none can have arrived yet.
        result._done.put_nowait = _SameTick(result._done, result._todo, *source)
        return result

    patch.setattr(asyncio.tasks, "as_completed", as_completed)
    patch.setattr(asyncio, "as_completed", as_completed)


# -- multiprocessing.pool --------------------------------------------------------------------


def _patch_pool(patch: Patcher, module: Any) -> None:
    base = module.IMapUnorderedIterator

    class IMapUnorderedIterator(base):  # type: ignore[misc, valid-type]
        def __init__(self, pool: Any) -> None:
            super().__init__(pool)
            self._anyorder = _source(_POOL)
            self._settled = 0  # items at the head of the queue that have been shuffled

        def next(self, timeout: float | None = None) -> Any:
            if self._anyorder is not None:
                start = time.monotonic()
                self._settle(timeout, *self._anyorder)
                if timeout is not None:
                    timeout = max(0.0, timeout - (time.monotonic() - start))
            return super().next(timeout)

        __next__ = next

        def _settle(self, timeout: float | None, engine: core.Engine, site: core.Site) -> None:
            with self._cond:
                if self._settled:
                    self._settled -= 1
                    return
                self._cond.wait_for(lambda: self._items or self._complete(), timeout)
                if not self._items:
                    return
                hold = HOLD if timeout is None else min(HOLD, timeout / 4)
                self._cond.wait_for(self._complete, hold)
                items = list(self._items)
                perm = engine.order(site.kind, [v for _, v in items], site=site, fix=_POOL_FIX)
                if perm is not None:
                    self._items.clear()
                    self._items.extend(items[i] for i in perm)
                self._settled = len(items) - 1
                # Pass on wake-ups that were meant for other consumers of this iterator.
                self._cond.notify(len(items))

        def _complete(self) -> bool:
            return self._index == self._length

    patch.setattr(module, "IMapUnorderedIterator", IMapUnorderedIterator)


def install(patch: Patcher) -> None:
    patch.when_imported("concurrent.futures", functools.partial(_patch_futures, patch))
    patch.when_imported("asyncio", functools.partial(_patch_asyncio, patch))
    patch.when_imported("multiprocessing.pool", functools.partial(_patch_pool, patch))
