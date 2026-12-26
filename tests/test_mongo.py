"""Runs against a real mongod: $ANYORDER_MONGOD, or the one on PATH; skipped without."""

import asyncio
import contextlib
import os
import shutil
import subprocess
import time
from urllib.parse import quote_plus

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import mongo_

pymongo = pytest.importorskip("pymongo", minversion="4.9")

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.environ.get("ANYORDER_MONGOD") or shutil.which("mongod")

pytestmark = pytest.mark.skipif(SERVER is None, reason="needs mongod")


@pytest.fixture(scope="module")
def uri(tmp_path_factory):
    path = tmp_path_factory.mktemp("mongo")
    server = subprocess.Popen(
        [SERVER, "--dbpath", str(path), "--port", "0", "--bind_ip", "127.0.0.1",
         "--unixSocketPrefix", str(path), "--logpath", str(path / "log")],
        stdout=subprocess.DEVNULL,
    )
    for _ in range(600):
        found = list(path.glob("mongodb-*.sock"))
        if found:
            break
        time.sleep(0.05)
    assert found, "mongod did not start"
    yield f"mongodb://{quote_plus(str(found[0]))}"
    server.terminate()
    server.wait()


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    mongo_.install(patch)
    yield
    patch.undo()


@pytest.fixture
def db(uri):
    with pymongo.MongoClient(uri) as client:
        client.drop_database("t")
        database = client.t
        database.c.insert_many([{"_id": i, "g": i % 5, "p": [i, 0]} for i in range(20)])
        yield database


@contextlib.contextmanager
def engine(**kw):
    kw.setdefault("mode", "shuffle")
    kw.setdefault("strategy", "reverse")
    with core.activate(core.Engine(core.Config(roots=(HERE,)), **kw)) as e:
        yield e


def ids(cursor):
    return [d["_id"] for d in cursor]


def test_find(db):
    with engine() as e:
        assert ids(db.c.find()) == list(range(20))[::-1]
        assert ids(db.c.find({"_id": {"$gt": 9}}).limit(3)) == [12, 11, 10]
        assert ids(db.c.find().to_list()) == list(range(20))[::-1]
        assert db.c.find_one({"_id": 3})["_id"] == 3
    assert {s.site.kind for s in e.sites.values()} == {"mongo.find"}
    stats = next(iter(e.sites.values()))
    assert '.sort("_id")' in stats.fix and stats.detail == "t.c {}"
    with engine(mode="record") as e:
        assert ids(db.c.find()) == list(range(20))
    assert len(e.sites) == 1


def test_batches_stay_batches(db):
    with engine():
        assert ids(db.c.find(batch_size=8)) == [*range(7, -1, -1), *range(15, 7, -1), *range(19, 15, -1)]


def test_repeated_find_agrees(db):
    with engine(strategy="random"):
        assert ids(db.c.find()) == ids(db.c.find())


def test_finds_with_an_order_are_left_alone(db):
    db.c.create_index([("p", "2d")])
    db.create_collection("capped", capped=True, size=10_000)
    db.capped.insert_many([{"_id": i} for i in range(9)])
    db.create_collection("view", viewOn="c", pipeline=[{"$sort": {"_id": -1}}])

    def read():
        return [
            ids(db.c.find().sort("_id", -1)), ids(db.c.find().hint([("$natural", 1)])),
            ids(db.c.find().hint("_id_")), ids(db.c.find({"p": {"$near": [7, 0]}})),
            ids(db.capped.find()), ids(db.view.find()), ids(db.capped.aggregate([])),
            ids(db.capped.find(cursor_type=pymongo.CursorType.TAILABLE)),
            ids(db.c.find({"_id": 1})), db.c.find()[4], sorted(db.c.distinct("_id")),
        ]

    plain = read()
    with engine() as e:
        assert read() == plain
    assert not e.sites


def test_aggregate(db):
    group = {"$group": {"_id": "$g", "n": {"$sum": 1}}}
    for pipeline in ([group], [{"$sort": {"_id": 1}}, group, {"$project": {"n": 1}}], [{"$match": {}}]):
        plain = ids(db.c.aggregate([*pipeline, {"$sort": {"_id": 1}}]))
        with engine() as e:
            got = ids(db.c.aggregate(pipeline))
        assert sorted(got) == plain
        (stats,) = e.sites.values()
        assert stats.site.kind == "mongo.aggregate" and stats.permuted and "$sort" in stats.fix


def test_aggregates_with_an_order_are_left_alone(db):
    with engine() as e:
        ordered = ids(db.c.aggregate([{"$sort": {"_id": -1}}, {"$project": {"g": 1}}]))
        assert ordered == list(range(20))[::-1]
        assert len(list(db.c.aggregate([{"$match": {"_id": 1}}, {"$unwind": "$p"}]))) == 2
        assert len(list(db.c.aggregate([{"$sortByCount": "$g"}]))) == 5
    assert not e.sites


def test_async_client(db, uri):
    async def read():
        async with pymongo.AsyncMongoClient(uri) as client:
            c = client.t.c
            found = [d["_id"] async for d in c.find()]
            grouped = [d["_id"] async for d in await c.aggregate([{"$group": {"_id": "$_id"}}])]
            ordered = [d["_id"] async for d in c.find().sort("_id")]
        return found, grouped, ordered

    with engine() as e:
        found, grouped, ordered = asyncio.run(read())
    assert found == list(range(20))[::-1]
    assert sorted(grouped) == ordered == list(range(20))
    assert {s.site.kind for s in e.sites.values()} == {"mongo.find", "mongo.aggregate"}
