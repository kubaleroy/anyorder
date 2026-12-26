"""psycopg, psycopg2 and asyncpg against a real PostgreSQL, PyMySQL against a real server socket."""

import asyncio
import os
import pathlib
import shutil
import socket
import subprocess
import tempfile
import threading

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import dbapi

ROOT = __file__.rsplit("/", 1)[0]
N = 6
SQL = "SELECT id FROM t"
UP, DOWN = list(range(N)), list(range(N))[::-1]


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    dbapi.install(patch)
    yield
    patch.undo()


def engine(**kw):
    config = core.Config(roots=(ROOT,), **kw.pop("config", {}))
    return core.Engine(config, mode=kw.pop("mode", "shuffle"), strategy="reverse", **kw)


def ids(rows):
    return [r[0] for r in rows]


def _bin_dir():
    found = shutil.which("initdb")
    if found:
        return pathlib.Path(found).parent
    dirs = sorted(pathlib.Path("/usr/lib/postgresql").glob("*/bin/initdb"))
    return dirs[-1].parent if dirs else None


@pytest.fixture(scope="module")
def dsn():
    bin_dir = _bin_dir()
    if bin_dir is None:
        pytest.skip("no PostgreSQL binaries")
    prefix = []
    base = pathlib.Path(tempfile.mkdtemp(prefix="anyorder-pg"))
    if os.geteuid() == 0:  # the server refuses to run as root
        user = next((u for u in ("postgres", "nobody") if _user_exists(u)), None)
        if user is None or not shutil.which("runuser"):
            pytest.skip("no other user to run PostgreSQL as")
        shutil.chown(base, user)
        prefix = ["runuser", "-u", user, "--"]
    data = base / "data"

    def run(*args):
        subprocess.run([*prefix, *map(str, args)], check=True, cwd=base, stdout=subprocess.DEVNULL, timeout=120)

    try:
        run(bin_dir / "initdb", "-D", data, "-A", "trust", "-U", "test", "-E", "UTF8", "--no-sync")
        options = f"-k {base} -c listen_addresses='' -c fsync=off"
        run(bin_dir / "pg_ctl", "-D", data, "-w", "-l", base / "log", "-o", options, "start")
        try:
            script = """CREATE TABLE t (id int PRIMARY KEY, g int, name text);
                INSERT INTO t SELECT i, i / 3, 'n' || i FROM generate_series(0, 5) i;
                CREATE TABLE u AS SELECT * FROM t;"""
            run(bin_dir / "psql", "-h", base, "-U", "test", "-q", "-c", script, "postgres")
            yield f"host={base} user=test dbname=postgres"
        finally:
            run(bin_dir / "pg_ctl", "-D", data, "-m", "immediate", "stop")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _user_exists(name):
    import pwd

    try:
        return bool(pwd.getpwnam(name))
    except KeyError:
        return False


# -- psycopg 3 ---------------------------------------------------------------------------------


def test_psycopg(dsn):
    psycopg = pytest.importorskip("psycopg")
    from psycopg.rows import dict_row

    with psycopg.connect(dsn) as con, core.activate(engine()) as e:
        assert ids(con.execute(SQL)) == DOWN
        assert next(iter(e.sites.values())).fix == "add ORDER BY to the query"
        cur = con.cursor()
        assert cur.execute(SQL + " WHERE id >= %s", [0]) is cur
        got = [cur.fetchone(), next(cur), *cur.fetchmany(), *cur.fetchmany(2)]
        assert (ids(got), cur.rownumber) == (DOWN[:5], 5)
        assert ids(cur.fetchall()) == [0] and cur.fetchone() is None and cur.fetchall() == [] == list(cur)
        cur.scroll(1, "absolute")
        assert ids(cur) == DOWN[1:]
        assert cur.execute(b"SELECT id FROM t").fetchone() == (5,)

        assert ids(con.execute("SELECT id, g FROM t ORDER BY g")) == [2, 1, 0, 5, 4, 3]
        assert ids(con.execute("SELECT id FROM t ORDER BY id")) == UP
        assert ids(con.execute("SELECT unnest(ARRAY[3, 1, 2])")) == [3, 1, 2]
        assert ids(con.execute("SHOW ALL").fetchmany(2)) == sorted(ids(con.execute("SHOW ALL").fetchmany(2)))

        cur = con.cursor(row_factory=dict_row)
        assert cur.execute(SQL).fetchone() == {"id": 5}
        with psycopg.ClientCursor(con) as cur:
            assert ids(cur.execute(SQL + " WHERE id < %s", (3,))) == [2, 1, 0]
        with con.cursor("named") as cur:
            assert ids(cur.execute(SQL)) == UP
        with con.cursor().copy("COPY t (id) TO STDOUT") as copy:
            assert [int(r[0]) for r in copy.rows()] == UP
        assert ids(con.cursor().stream(SQL)) == UP


def test_psycopg_result_sets_and_errors(dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(dsn, autocommit=True) as con, core.activate(engine()):
        cur = con.execute("SELECT id FROM t; SELECT g FROM t")
        assert ids(cur.fetchall()) == UP and cur.nextset() and ids(cur.fetchall()) == [0, 0, 0, 1, 1, 1]
        cur.execute(SQL)
        cur.executemany("UPDATE u SET g = g WHERE id = %s RETURNING id", [(2,), (1,)], returning=True)
        assert ids(cur) == [2]
        cur.execute(SQL)
        with pytest.raises(psycopg.errors.UndefinedTable):
            cur.execute("SELECT * FROM nothing")
        with pytest.raises(psycopg.ProgrammingError):
            cur.fetchone()
        cur.execute(SQL)
        cur.close()
        with pytest.raises(psycopg.InterfaceError):
            cur.fetchone()
        if psycopg.Pipeline.is_supported():
            with con.pipeline():
                one, two = con.execute(SQL), con.execute("SELECT id, g FROM t ORDER BY g")
                assert ids(one) == DOWN and ids(two.fetchall()) == [2, 1, 0, 5, 4, 3]


def test_psycopg_ties_compare_what_the_server_sent(dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(dsn) as con, core.activate(engine()):
        con.execute("SET timezone = 'Europe/Berlin'")
        # 02:30 twice: before and after the clocks went back.
        sql = """WITH v AS (SELECT id, timestamptz '2024-10-27 00:30Z' + id * interval '1 hour' AS at
                 FROM t WHERE id < 2) SELECT id, at FROM v ORDER BY at"""
        assert ids(con.execute(sql)) == [0, 1]


def test_psycopg_async(dsn):
    psycopg = pytest.importorskip("psycopg")

    async def main():
        async with await psycopg.AsyncConnection.connect(dsn) as con:
            cur = await con.execute(SQL)
            assert ids([await cur.fetchone(), *await cur.fetchmany(2), *await cur.fetchall()]) == DOWN
            assert await cur.fetchone() is None
            assert [r[0] async for r in await con.execute(SQL)] == DOWN
            cur = await con.execute("SELECT id, g FROM t ORDER BY g")
            assert ids(await cur.fetchall()) == [2, 1, 0, 5, 4, 3]
            async with con.cursor("named") as cur:
                await cur.execute(SQL)
                assert ids(await cur.fetchall()) == UP

    with core.activate(engine()) as e:
        asyncio.run(main())
    assert "cur = await con.execute(SQL)" in {s.site.source for s in e.sites.values()}


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2", "psycopg_async", "asyncpg"])
def test_sqlalchemy(dsn, driver):
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip(driver.split("_")[0])
    host = dsn.split()[0].split("=")[1]
    url = sa.engine.make_url(f"postgresql+{driver}://test@/postgres?host={host}")
    table = sa.table("t", sa.column("id"), sa.column("g"))
    unordered, tied = sa.select(table.c.id), sa.select(table).order_by(table.c.g)

    async def main():
        pytest.importorskip("greenlet")
        from sqlalchemy.ext.asyncio import create_async_engine

        db = create_async_engine(url)
        async with db.connect() as con:
            result = ids(await con.execute(unordered)), ids(await con.execute(tied))
        await db.dispose()
        return result

    with core.activate(engine()) as e:
        if driver in ("psycopg_async", "asyncpg"):
            got = asyncio.run(main())
        else:
            db = sa.create_engine(url)
            with db.connect() as con:
                got = ids(con.execute(unordered)), ids(con.execute(tied))
            db.dispose()
    assert got == (DOWN, [2, 1, 0, 5, 4, 3])
    fixes = {s.fix for s in e.sites.values()}
    if driver in ("psycopg_async", "asyncpg"):
        assert fixes == {"add .order_by(...) or ORDER BY to the query", "add a unique tie-breaker, e.g. ORDER BY t.g, id"}
    else:
        assert fixes == {"add .order_by(...) to the query", "add a unique tie-breaker: .order_by(..., Model.id)"}


# -- psycopg2 ------------------------------------------------------------------------------------


def test_psycopg2(dsn):
    psycopg2 = pytest.importorskip("psycopg2")
    from psycopg2 import extras, sql

    con = psycopg2.connect(dsn)
    assert isinstance(con, psycopg2.extensions.connection)
    with con, core.activate(engine()) as e:
        cur = con.cursor()
        assert isinstance(cur, psycopg2.extensions.cursor)
        cur.execute(SQL)
        got = [cur.fetchone(), next(cur), *cur.fetchmany(), *cur.fetchmany(2)]
        assert (ids(got), cur.rownumber) == (DOWN[:5], 5)
        assert ids(cur.fetchall()) == [0] and cur.rownumber == 6
        assert cur.fetchone() is None and cur.fetchall() == [] == list(cur) == cur.fetchmany(3)
        cur.scroll(1, "absolute")
        assert ids(cur) == DOWN[1:]
        assert next(iter(e.sites.values())).site.source == "cur.execute(SQL)"

        cur.execute(sql.SQL("SELECT id, g FROM {} WHERE id < %s ORDER BY g").format(sql.Identifier("t")), [5])
        assert ids(cur) == [2, 1, 0, 4, 3]
        cur.execute("SELECT id FROM t ORDER BY id")
        assert ids(cur) == UP
        cur.execute(SQL)
        cur.callproc("generate_series", (1, 3))
        assert ids(cur) == [1, 2, 3]
        for factory, one in ((extras.RealDictCursor, {"id": 5}), (extras.DictCursor, [5])):
            cur = con.cursor(cursor_factory=factory)
            cur.execute(SQL)
            row = cur.fetchone()
            assert row == one and row["id"] == 5 and [r["id"] for r in cur] == DOWN[1:]
        cur = con.cursor("named")
        cur.execute(SQL)
        assert ids(cur) == UP
        cur = con.cursor()
        cur.execute(SQL)
        cur.close()
        with pytest.raises(psycopg2.InterfaceError):
            cur.fetchone()
        with pytest.raises(psycopg2.errors.UndefinedTable):
            con.cursor().execute("SELECT * FROM nothing")
    con.close()
    con = psycopg2.connect(dsn, cursor_factory=extras.NamedTupleCursor)
    with core.activate(engine()):
        cur = con.cursor()
        cur.execute(SQL)
        assert [r.id for r in cur.fetchall()] == DOWN
    con.close()


# -- asyncpg ---------------------------------------------------------------------------------------


def test_asyncpg(dsn):
    asyncpg = pytest.importorskip("asyncpg")
    host = dsn.split()[0].split("=")[1]

    async def main():
        async with asyncpg.create_pool(host=host, user="test", database="postgres", min_size=1) as pool:
            assert ids(await pool.fetch(SQL)) == DOWN
            async with pool.acquire() as con:
                assert ids(await con.fetch(SQL + " WHERE id < $1", 3)) == [2, 1, 0]
                assert ids(await con.fetch("SELECT id, g FROM t ORDER BY g")) == [2, 1, 0, 5, 4, 3]
                assert ids(await con.fetch("SELECT id FROM t ORDER BY id")) == UP
                assert await con.fetchval("SELECT count(*) FROM t") == N
                assert (await con.execute("UPDATE u SET g = g")) == "UPDATE 6"
                assert ids(await (await con.prepare(SQL)).fetch()) == DOWN
                async with con.transaction():
                    assert [r[0] async for r in con.cursor("SELECT id FROM t ORDER BY id")] == UP

    with core.activate(engine()) as e:
        asyncio.run(main())
    assert "assert ids(await pool.fetch(SQL)) == DOWN" in {s.site.source for s in e.sites.values()}


# -- PyMySQL ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def mysql_port():
    """A server that speaks the MySQL protocol and always answers with the same six rows."""
    mimic = pytest.importorskip("mysql_mimic")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    class Session(mimic.Session):
        async def query(self, expression, sql, attrs):
            return [(i, i // 3) for i in range(N)], ["id", "g"]

    loop, ready = asyncio.new_event_loop(), threading.Event()

    stop = asyncio.Event()

    async def serve():
        server = mimic.MysqlServer(session_factory=Session)
        await server.start_server(host="127.0.0.1", port=port)
        ready.set()
        await stop.wait()
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    thread = threading.Thread(target=lambda: loop.run_until_complete(serve()), daemon=True)
    thread.start()
    assert ready.wait(10)
    yield port
    loop.call_soon_threadsafe(stop.set)
    thread.join(10)
    loop.close()


def test_pymysql(mysql_port):
    pymysql = pytest.importorskip("pymysql")
    con = pymysql.connect(host="127.0.0.1", port=mysql_port, user="x")
    with core.activate(engine()) as e:
        with con.cursor() as cur:
            assert cur.execute("SELECT id, g FROM t") == N
            assert ids([cur.fetchone(), *cur.fetchmany(2), *cur]) == DOWN
            cur.execute("SELECT id, g FROM t ORDER BY g")
            rows = cur.fetchall()
            assert ids(rows) == [2, 1, 0, 5, 4, 3]
            cur.execute("SELECT id, g FROM t ORDER BY id")
            assert ids(cur) == UP and type(rows) is type(cur.fetchall())
        with con.cursor(pymysql.cursors.DictCursor) as cur:
            cur.execute("SELECT id, g FROM t ORDER BY g")
            assert [r["id"] for r in cur.fetchall()] == [2, 1, 0, 5, 4, 3]
        with con.cursor(pymysql.cursors.SSCursor) as cur:
            cur.execute("SELECT id, g FROM t")
            assert ids(cur) == UP
    assert len(e.sites) == 3
    con.close()


@pytest.mark.parametrize(
    "version, dialect",
    [
        ("8.0.33", "mysql"),
        ("9.1.0-log", "mysql"),
        ("5.7.44", "mysql-sorted"),
        ("5.5.5-10.6.12-MariaDB", "mysql-sorted"),
        ("11.4.2-MariaDB", "mysql-sorted"),
    ],
)
def test_mysql_versions(version, dialect):
    assert dbapi._mysql_dialect(version) == dialect
