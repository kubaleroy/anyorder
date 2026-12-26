import asyncio
import contextlib
import importlib
import os
import shutil
import subprocess
import time

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import redis_

HERE = os.path.dirname(os.path.abspath(__file__))
FIELDS = {f"f{i}": f"v{i}" for i in range(8)}
SERVER = shutil.which("redis-server")

pytestmark = pytest.mark.skipif(SERVER is None, reason="needs redis-server")


@pytest.fixture(scope="module")
def socket(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("redis") / "s")
    server = subprocess.Popen(
        [SERVER, "--port", "0", "--unixsocket", path, "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
    )
    for _ in range(500):
        if os.path.exists(path):
            break
        time.sleep(0.02)
    yield path
    server.terminate()
    server.wait()


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    redis_.install(patch)
    yield
    patch.undo()


@pytest.fixture(params=[("redis", 2), ("redis", 3), ("valkey", 2)], ids=str)
def connect(request, socket):
    """Returns connect(asynchronous=False); the server holds one key of each type."""
    package, protocol = request.param
    pytest.importorskip(package)
    name = package.capitalize()

    def connect(asynchronous=False):
        module = importlib.import_module(f"{package}.asyncio" if asynchronous else package)
        return getattr(module, name)(
            unix_socket_path=socket, protocol=protocol, decode_responses=True
        )

    r = connect()
    r.flushall()
    r.hset("hash", mapping=FIELDS)
    r.sadd("set", *FIELDS)
    r.rpush("list", *FIELDS)
    r.zadd("zset", {f: 0 for f in FIELDS})
    for f in FIELDS:
        r.set(f"key:{f}", f)
        r.xadd("stream", {"f": f})
    yield connect
    r.close()


@pytest.fixture
def r(connect):
    with contextlib.closing(connect()) as client:
        yield client


@contextlib.contextmanager
def engine(**kw):
    kw.setdefault("mode", "shuffle")
    kw.setdefault("strategy", "reverse")
    with core.activate(core.Engine(core.Config(roots=(HERE,)), **kw)) as e:
        yield e


UNORDERED = {
    "keys": lambda r: r.keys("key:*"),
    "scan": lambda r: r.scan(match="key:*", count=1000)[1],
    "scan_iter": lambda r: list(r.scan_iter(match="key:*", count=1000)),
    "sscan": lambda r: list(r.sscan_iter("set")),
    "hscan": lambda r: list(r.hscan_iter("hash")),
    "hgetall": lambda r: list(r.hgetall("hash").items()),
    "hkeys": lambda r: r.hkeys("hash"),
    "hvals": lambda r: r.hvals("hash"),
}


@pytest.mark.parametrize("name", UNORDERED)
def test_unordered_replies(r, name):
    call = UNORDERED[name]
    plain = call(r)
    with engine() as e:
        assert call(r) == plain[::-1]
    (stats,) = e.sites.values()
    assert stats.site.kind == "redis." + name.replace("_iter", "")
    assert "r." in stats.fix
    assert stats.detail.startswith(stats.site.kind[6:].upper())
    with engine(mode="record") as e:
        assert call(r) == plain
    assert len(e.sites) == 1
    assert call(r) == plain


def test_ordered_replies_and_sets_are_left_alone(r):
    def read():
        return [
            r.lrange("list", 0, -1), r.zrange("zset", 0, -1), r.zrange("zset", 0, -1, withscores=True),
            list(r.zscan_iter("zset")), r.xrange("stream"), r.hmget("hash", list(FIELDS)),
            r.mget([f"key:{f}" for f in FIELDS]), r.sort("set", alpha=True),
            set(r.smembers("set")), r.keys("list"), r.hgetall("missing"),
        ]

    plain = read()
    with engine() as e:
        assert read() == plain
    # valkey-py returns set members as a list
    assert {s.site.kind for s in e.sites.values()} <= {"redis.smembers"}


@pytest.mark.parametrize("command", ["smembers", "sinter", "sunion", "sdiff"])
def test_set_commands(r, command):
    call = getattr(r, command)
    plain = call("set")
    with engine() as e:
        got = call("set")
    assert got == (plain if isinstance(plain, set) else plain[::-1])
    assert bool(e.sites) == isinstance(plain, list)


def test_replies_about_one_hash_agree(r):
    for seed in range(5):
        with engine(strategy="random", seed=seed):
            assert dict(zip(r.hkeys("hash"), r.hvals("hash"))) == FIELDS
            assert r.hkeys("hash") == list(r.hgetall("hash")) == [k for k, _ in r.hscan_iter("hash")]


def test_scan_visits_every_key_once(r):
    with r.pipeline() as pipe:
        for i in range(500):
            pipe.set(f"many:{i}", i)
        pipe.execute()
    with engine(strategy="random") as e:
        keys = list(r.scan_iter(match="many:*", count=50))
    assert sorted(keys) == sorted(f"many:{i}" for i in range(500))
    (stats,) = e.sites.values()
    assert stats.events > 5


@pytest.mark.parametrize("transaction", [True, False])
def test_pipeline(r, transaction):
    def read():
        with r.pipeline(transaction=transaction) as pipe:
            pipe.lrange("list", 0, -1).keys("key:*").get("key:f0").hkeys("hash")
            return pipe.execute()

    plain = read()
    with engine() as e:
        got = read()
    assert got == [plain[0], plain[1][::-1], plain[2], plain[3][::-1]]
    assert {s.site.kind for s in e.sites.values()} == {"redis.keys", "redis.hkeys"}


def test_errors_pass_through(r):
    with engine():
        with pytest.raises(Exception, match="WRONGTYPE"):
            r.hgetall("list")


def test_async_client(connect):
    async def read():
        r = connect(asynchronous=True)
        try:
            async with r.pipeline() as pipe:
                pipe.hkeys("hash")
                pipe.lrange("list", 0, -1)
                piped = await pipe.execute()
            scanned = [k async for k in r.scan_iter(match="key:*", count=1000)]
            return [await r.keys("key:*"), await r.hvals("hash"), scanned, piped[0]], piped[1]
        finally:
            await r.aclose()

    plain, ordered = asyncio.run(read())
    with engine() as e:
        got, still_ordered = asyncio.run(read())
    assert got == [p[::-1] for p in plain]
    assert still_ordered == ordered
    assert len(e.sites) == 4
