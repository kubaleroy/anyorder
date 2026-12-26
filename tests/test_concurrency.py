import asyncio
import concurrent.futures
import contextlib
import gc
import multiprocessing
import os
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor
from multiprocessing.pool import ThreadPool

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import concurrency

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    concurrency.install(patch)
    yield
    patch.undo()


@contextlib.contextmanager
def engine(**kw):
    kw.setdefault("mode", "shuffle")
    kw.setdefault("strategy", "reverse")
    with core.activate(core.Engine(core.Config(roots=(HERE,)), **kw)) as e:
        yield e


def only_site(e):
    (stats,) = e.sites.values()
    return stats


# -- concurrent.futures ----------------------------------------------------------------------


def test_futures_done_before_the_call():
    futures = [Future() for _ in range(6)]
    for i, f in enumerate(futures):
        f.set_result(i)
    plain = list(concurrent.futures.as_completed(futures))
    with engine() as e:
        got = list(concurrent.futures.as_completed(futures + futures[:2]))
    assert len(got) == 6 and set(got) == set(plain)
    assert only_site(e).permuted and only_site(e).before != only_site(e).after
    assert only_site(e).site.kind == "futures.as_completed"
    assert "executor.map" in only_site(e).fix
    with engine(mode="record") as e:
        assert set(concurrent.futures.as_completed(futures)) == set(plain)
    assert not only_site(e).permuted
    assert only_site(e).events == 1


def test_futures_finishing_together_are_reversed():
    gate = threading.Event()
    futures = [Future() for _ in range(5)]

    def finish():
        gate.wait()
        for f in futures:
            f.set_result(None)

    worker = threading.Thread(target=finish)
    worker.start()
    with engine():
        threading.Timer(0.05, gate.set).start()
        got = list(concurrent.futures.as_completed(futures))
    worker.join()
    assert got == futures[::-1]


def test_futures_finishing_apart_keep_their_order():
    with ThreadPoolExecutor(3) as pool, engine():
        futures = {pool.submit(time.sleep, s): s for s in (0.3, 0.02, 0.15)}
        got = [futures[f] for f in concurrent.futures.as_completed(futures)]
    assert got == [0.02, 0.15, 0.3]


def test_done_futures_come_before_later_ones():
    done, late = [Future() for _ in range(3)], [Future() for _ in range(3)]
    for f in done:
        f.set_result(None)
    with engine():
        it = concurrent.futures.as_completed(done + late)
        first = [next(it)]
        for f in late:
            f.set_result(None)
        got = first + list(it)
    assert set(got[:3]) == set(done)
    assert set(got[3:]) == set(late)


def test_consumer_that_unblocks_the_next_task():
    """Each task waits until the consumer has seen the one before."""
    seen = [threading.Event() for _ in range(6)]

    def task(i):
        if i:
            assert seen[i - 1].wait(10)
        return i

    with ThreadPoolExecutor(6) as pool, engine():
        got = []
        for f in concurrent.futures.as_completed([pool.submit(task, i) for i in range(6)]):
            got.append(f.result())
            seen[f.result()].set()
    assert got == list(range(6))


def test_consumer_that_submits_more_work():
    with ThreadPoolExecutor(2) as pool, engine():
        waiting = {pool.submit(int, i) for i in range(20)}
        results = []
        while waiting:
            for f in concurrent.futures.as_completed(waiting):
                waiting = waiting - {f}
                results.append(f.result())
                if f.result() < 20:
                    waiting.add(pool.submit(int, f.result() + 20))
    assert sorted(results) == list(range(40))


def test_futures_timeout_yields_what_is_done_first():
    futures = [Future() for _ in range(3)]
    futures[0].set_result(1)
    futures[1].set_result(2)
    for active in (contextlib.nullcontext(), engine()):
        got = []
        start = time.monotonic()
        with active, pytest.raises(concurrent.futures.TimeoutError, match=r"1 \(of 3\)"):
            for f in concurrent.futures.as_completed(futures, timeout=0.1):
                got.append(f.result())
        assert sorted(got) == [1, 2]
        assert 0.09 < time.monotonic() - start < 2


def test_futures_errors_and_cancellation():
    failed, cancelled, unnoticed = Future(), Future(), Future()
    failed.set_exception(ValueError())
    cancelled.cancel()
    cancelled.set_running_or_notify_cancel()
    unnoticed.cancel()  # as_completed does not report it before the executor has seen it
    with engine():
        it = concurrent.futures.as_completed([failed, cancelled, unnoticed], timeout=0.05)
        assert {next(it), next(it)} == {failed, cancelled}
        with pytest.raises(concurrent.futures.TimeoutError):
            next(it)
        assert list(concurrent.futures.as_completed([])) == []


def test_no_reference_is_kept_to_a_future_that_was_handed_out():
    futures = [Future() for _ in range(3)]
    for f in futures:
        f.set_result(None)
    with engine():
        it = concurrent.futures.as_completed(futures)
        del futures, f
        ref = weakref.ref(next(it))
        gc.collect()
        assert ref() is None
        it.close()


def test_many_futures():
    with ThreadPoolExecutor(8) as pool, engine(strategy="random"):
        futures = [pool.submit(int, i) for i in range(5000)]
        got = [f.result() for f in concurrent.futures.as_completed(futures)]
    assert sorted(got) == list(range(5000))


def test_map_and_gather_keep_their_order():
    async def main():
        return await asyncio.gather(*(asyncio.sleep(0, i) for i in range(9)))

    with ThreadPoolExecutor(4) as pool, ThreadPool(4) as other, engine() as e:
        assert list(pool.map(int, range(9))) == list(range(9))
        assert asyncio.run(main()) == list(range(9))
        assert list(other.imap(int, range(9))) == other.map(int, range(9)) == list(range(9))
    assert not e.sites


# -- asyncio ---------------------------------------------------------------------------------


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


async def collect(aws, timeout=None):
    return [await c for c in asyncio.as_completed(aws, timeout=timeout)]


def test_tasks_finishing_in_the_same_tick():
    async def main():
        return await collect([asyncio.create_task(asyncio.sleep(0, i)) for i in range(5)])

    assert run(main()) == [0, 1, 2, 3, 4]
    with engine() as e:
        assert run(main()) == [4, 3, 2, 1, 0]
    assert only_site(e).site.kind == "asyncio.as_completed"
    assert "gather" in only_site(e).fix
    with engine(mode="record") as e:
        assert run(main()) == [0, 1, 2, 3, 4]
    assert only_site(e).events == 1


def test_tasks_that_were_done_before():
    async def main():
        tasks = [asyncio.create_task(asyncio.sleep(0, i)) for i in range(4)]
        await asyncio.wait(tasks)
        order = []
        for c in asyncio.as_completed(tasks):
            order.append(await c)
        return order

    with engine() as e:
        assert sorted(run(main())) == [0, 1, 2, 3]
    assert only_site(e).permuted


def test_executor_futures_race():
    async def main():
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(1) as pool:
            gate = threading.Event()
            pool.submit(gate.wait)
            futures = [loop.run_in_executor(pool, int, i) for i in range(5)]
            iterator = iter(asyncio.as_completed(futures))
            first = next(iterator)
            gate.set()
            time.sleep(0.1)  # all of them report while the loop is busy
            return [await first] + [await c for c in iterator]

    assert run(main()) == [0, 1, 2, 3, 4]
    with engine():
        assert run(main()) == [4, 3, 2, 1, 0]


def test_woken_tasks_come_after_the_task_that_woke_them():
    async def main():
        event = asyncio.Event()

        async def waiter(name):
            await event.wait()
            return name

        waiters = [asyncio.create_task(waiter(name)) for name in "ab"]
        await asyncio.sleep(0)

        async def setter():
            event.set()
            return "setter"

        return await collect([*waiters, setter()])

    with engine():
        result = run(main())
    assert result[0] == "setter"
    assert sorted(result[1:]) == ["a", "b"]


def test_plain_futures_keep_the_order_they_were_resolved_in():
    async def main():
        futures = [asyncio.get_running_loop().create_future() for _ in range(4)]
        coroutines = list(asyncio.as_completed(futures))
        for i in (2, 0, 3, 1):
            futures[i].set_result(i)
        return [await c for c in coroutines]

    with engine():
        assert run(main()) == [2, 0, 3, 1]


def test_consumer_that_unblocks_the_next_asyncio_task():
    async def main():
        seen = [asyncio.Event() for _ in range(6)]

        async def task(i):
            if i:
                await seen[i - 1].wait()
            return i

        got = []
        for c in asyncio.as_completed([task(i) for i in range(6)]):
            got.append(await c)
            seen[got[-1]].set()
        return got

    with engine():
        assert run(main()) == list(range(6))


def test_asyncio_timeout_and_exceptions():
    async def fail():
        raise ValueError("x")

    async def main():
        slow = asyncio.create_task(asyncio.sleep(30))
        outcomes = []
        for c in asyncio.as_completed([fail(), asyncio.sleep(0, "ok"), slow], timeout=0.05):
            try:
                outcomes.append(await c)
            except Exception as exc:
                outcomes.append(type(exc).__name__)
        assert not slow.done()
        slow.cancel()
        return outcomes

    with engine():
        result = run(main())
    assert sorted(result[:2]) == ["ValueError", "ok"]
    assert result[2:] == ["TimeoutError"]


def test_asyncio_wrong_arguments():
    async def main():
        with pytest.raises(TypeError):
            list(asyncio.as_completed(asyncio.get_running_loop().create_future()))
        assert await collect([]) == []

    with engine():
        run(main())


@pytest.mark.skipif(sys.version_info < (3, 13), reason="async iteration is new in 3.13")
def test_async_iteration_yields_the_original_tasks():
    async def main():
        tasks = [asyncio.create_task(asyncio.sleep(0, i)) for i in range(5)]
        got = [t async for t in asyncio.as_completed(tasks)]
        assert all(t.done() for t in got)
        return [tasks.index(t) for t in got]

    assert run(main()) == [0, 1, 2, 3, 4]
    with engine():
        assert run(main()) == [4, 3, 2, 1, 0]


# -- multiprocessing.pool --------------------------------------------------------------------


@pytest.mark.parametrize("chunksize", [1, 3])
def test_imap_unordered(chunksize):
    with ThreadPool(1) as pool:
        assert list(pool.imap_unordered(int, range(30), chunksize)) == list(range(30))
        with engine() as e:
            got = list(pool.imap_unordered(int, range(30), chunksize))
        assert got != list(range(30)) and sorted(got) == list(range(30))
        chunks = [got[i : i + chunksize] for i in range(0, 30, chunksize)]
        assert all(c == sorted(c) for c in chunks)
        assert only_site(e).site.kind == "multiprocessing.imap_unordered"
        assert "pool.imap(" in only_site(e).fix
        with engine(mode="record") as e:
            assert list(pool.imap_unordered(int, range(30), chunksize)) == list(range(30))
        assert only_site(e).events


def test_imap_unordered_with_processes():
    with multiprocessing.get_context("spawn").Pool(2) as pool, engine(strategy="random"):
        assert sorted(pool.imap_unordered(abs, range(-20, 0))) == list(range(1, 21))


def test_imap_unordered_apart():
    with ThreadPool(3) as pool, engine():
        got = list(pool.imap_unordered(lambda s: time.sleep(s) or s, (0.3, 0.02, 0.15)))
    assert got == [0.02, 0.15, 0.3]


def test_imap_unordered_errors_and_timeout():
    release = threading.Event()

    def work(i):
        if i == 3:
            release.wait(20)
        return 1 // i

    with ThreadPool(2) as pool, engine():
        it = pool.imap_unordered(work, [1, 0, 3])
        outcomes = []
        for _ in range(2):
            try:
                outcomes.append(it.next(timeout=5))
            except ZeroDivisionError:
                outcomes.append("error")
        assert sorted(map(str, outcomes)) == ["1", "error"]
        with pytest.raises(multiprocessing.TimeoutError):
            it.next(timeout=0.02)
        release.set()
        assert list(it) == [0]
        with pytest.raises(StopIteration):
            next(it)


def test_imap_unordered_feeding_consumer():
    """The input waits for the consumer: holding results back for longer would deadlock."""
    slots = threading.Semaphore(2)

    def feed():
        for i in range(12):
            slots.acquire()
            yield i

    with ThreadPool(4) as pool, engine():
        got = []
        for value in pool.imap_unordered(int, feed()):
            got.append(value)
            slots.release()
    assert sorted(got) == list(range(12))


def test_imap_unordered_with_several_consumers():
    with ThreadPool(4) as pool, engine():
        it = pool.imap_unordered(int, range(500))
        got = []

        def consume():
            # A plain `for` can miss the end when several threads share the iterator.
            with contextlib.suppress(multiprocessing.TimeoutError, StopIteration):
                while True:
                    got.append(it.next(timeout=1))

        consumers = [threading.Thread(target=consume) for _ in range(4)]
        for t in consumers:
            t.start()
        for t in consumers:
            t.join(20)
        assert not any(t.is_alive() for t in consumers)
    assert sorted(got) == list(range(500))


# -- general ---------------------------------------------------------------------------------


def test_nothing_is_imported_and_late_imports_are_patched():
    code = """
import sys
from anyorder._patch import Patcher
from anyorder.adapters import concurrency
patch = Patcher()
concurrency.install(patch)
assert not {"asyncio", "multiprocessing.pool", "concurrent.futures"} & set(sys.modules)
import asyncio, concurrent.futures, multiprocessing.pool
patched = [asyncio.as_completed, concurrent.futures.as_completed,
           multiprocessing.pool.IMapUnorderedIterator]
assert all(p.__module__ != "anyorder" for p in patched)
assert asyncio.as_completed.__wrapped__ and concurrent.futures.as_completed.__wrapped__
patch.undo()
assert asyncio.as_completed is not patched[0]
assert concurrent.futures.as_completed is not patched[1]
assert multiprocessing.pool.IMapUnorderedIterator is not patched[2]
"""
    subprocess.run([sys.executable, "-c", code], check=True)
