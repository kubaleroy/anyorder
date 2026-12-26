"""sqlite3, and Django and SQLAlchemy on top of it."""

import sqlite3
import sys
import threading

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import sqlite

ROOT = __file__.rsplit("/", 1)[0]
N = 10
SQL = "SELECT id FROM t"


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    sqlite.install(patch)
    yield
    patch.undo()


def engine(**kw):
    kw.setdefault("strategy", "reverse")
    return core.Engine(core.Config(roots=(ROOT,), **kw.pop("config", {})), mode=kw.pop("mode", "shuffle"), **kw)


@pytest.fixture
def con():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g, name)")
    con.executemany("INSERT INTO t VALUES (?, ?, ?)", [(i, i // 4, f"n{i}") for i in range(N)])
    con.commit()
    yield con
    con.close()


def ids(rows):
    return [r[0] for r in rows]


UP, DOWN = list(range(N)), list(range(N))[::-1]


def test_every_way_to_fetch(con):
    with core.activate(engine()) as e:
        assert ids(con.execute(SQL)) == DOWN
        assert ids(con.execute(SQL).fetchall()) == DOWN
        assert con.execute(SQL).fetchone() == (9,)
        cur = con.cursor()
        assert cur.execute(SQL) is cur
        got = [cur.fetchone(), next(cur), *cur.fetchmany(), *cur.fetchmany(3), *cur.fetchmany(size=1), *cur.fetchall()]
        assert ids(got) == DOWN
        assert cur.fetchone() is None and cur.fetchall() == [] and cur.fetchmany(5) == [] and list(cur) == []
        assert iter(cur) is cur
    assert {s.site.source.split(" == ")[0] for s in e.sites.values()} >= {"assert ids(con.execute(SQL))"}
    assert {s.site.kind for s in e.sites.values()} == {"sql.no-order-by"}
    assert ids(con.execute(SQL)) == UP


def test_the_site_is_the_line_that_executed(con):
    with core.activate(engine()) as e:
        cur = con.execute("SELECT  id\n FROM t")  # here
        cur.fetchall()
    (stats,) = e.sites.values()
    assert stats.site.source.endswith("# here")
    assert (stats.detail, stats.fix) == ("SELECT id FROM t", "add ORDER BY to the query")
    assert stats.before[:2] == ["(0,)", "(1,)"] and stats.after[:2] == ["(9,)", "(8,)"]


def test_ties(con):
    with core.activate(engine()) as e:
        assert ids(con.execute("SELECT id, g FROM t ORDER BY g")) == [3, 2, 1, 0, 7, 6, 5, 4, 9, 8]
        assert ids(con.execute("SELECT * FROM t ORDER BY g DESC, id")) == [8, 9, 4, 5, 6, 7, 0, 1, 2, 3]
        assert ids(con.execute("SELECT id FROM t ORDER BY g")) == UP
        assert ids(con.execute("SELECT id FROM t ORDER BY id")) == UP
    first = next(iter(e.sites.values()))
    assert first.site.kind == "sql.ties"
    assert first.fix == "add a unique tie-breaker, e.g. ORDER BY g, id"


def test_left_alone(con):
    with core.activate(engine()):
        assert [r[1] for r in con.execute("PRAGMA table_info(t)")] == ["id", "g", "name"]
        assert ids(con.execute("SELECT value FROM json_each('[5,3,4]')")) == [5, 3, 4]
        assert ids(con.execute("VALUES (5), (3), (4)")) == [5, 3, 4]
        assert ids(con.execute(SQL)) == UP  # anyorder: ignore
        dump = list(con.iterdump())
    assert dump == list(con.iterdump())


def test_record_mode_and_no_engine(con):
    with core.activate(engine(mode="record")) as e:
        assert ids(con.execute(SQL)) == UP
        con.execute(SQL)  # never fetched
        con.execute("SELECT id FROM t WHERE id = 3").fetchall()
    (stats,) = e.sites.values()
    assert (stats.events, stats.permuted) == (1, 0)


def test_engine_stops_between_execute_and_fetch(con):
    with core.activate(engine()):
        cur = con.execute(SQL)
        half = con.execute(SQL)
        half.fetchone()
    assert ids(cur.fetchall()) == UP
    assert ids(half.fetchall()) == DOWN[1:]


def test_row_factories_run_at_delivery(con):
    calls = []

    def factory(cursor, row):
        calls.append(row)
        return {d[0]: v for d, v in zip(cursor.description, row)}

    con.row_factory = factory
    with core.activate(engine()):
        cur = con.execute("SELECT id, g FROM t ORDER BY g")
        assert cur.row_factory is factory
        assert cur.fetchone() == {"id": 3, "g": 0} and calls == [(3, 0)]
        cur.row_factory = sqlite3.Row
        row = cur.fetchone()
        assert type(row) is sqlite3.Row and row["id"] == 2
        cur.row_factory = None
        assert cur.fetchone() == (1, 0)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_user_subclasses():
    class Cur(sqlite3.Cursor):
        def execute(self, sql, *args):
            return super().execute(sql.replace("FRM", "FROM"), *args)

        def fetchone(self):
            return ("mine", super().fetchone())

    class Con(sqlite3.Connection):
        """Mine."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.opened = True

        def cursor(self):
            return super().cursor(Cur)

    connections = [sqlite3.connect(":memory:", factory=Con)]
    if sys.version_info < (3, 15):  # keyword-only since then
        connections.append(sqlite3.connect(":memory:", 5, 0, None, True, Con))
    for con in connections:
        assert isinstance(con, Con) and con.opened and type(con).__name__ == "Con" and type(con).__doc__ == "Mine."
        con.executescript("CREATE TABLE t (id); INSERT INTO t VALUES (1), (2), (3);")
        with core.activate(engine()):
            cur = con.cursor()
            assert isinstance(cur, Cur)
            cur.execute("SELECT id FRM t")
            assert cur.fetchone() == ("mine", (3,))
            assert cur.fetchall() == [(2,), (1,)]


def test_other_factories():
    made = []

    def factory(*args, **kwargs):
        made.append(sqlite3.Connection(*args, **kwargs))
        return made[-1]

    assert sqlite3.connect(":memory:", factory=factory) is made[0]
    with pytest.raises(TypeError):
        sqlite3.connect(":memory:").cursor(factory=int)
    assert isinstance(sqlite3.connect(":memory:"), sqlite3.Connection)
    assert isinstance(sqlite3.connect(":memory:").cursor(), sqlite3.Cursor)


def test_cursor_attributes(con):
    with core.activate(engine()):
        cur = con.cursor()
        cur.arraysize = 4
        cur.execute(SQL)
        assert ids(cur.fetchmany()) == DOWN[:4]
        assert cur.description == (("id", None, None, None, None, None, None),)
        assert cur.rowcount == -1 and cur.connection is con
        cur.execute("DELETE FROM t WHERE id > 7")
        assert cur.rowcount == 2 and cur.fetchall() == []


def test_errors_are_the_same(con):
    with core.activate(engine()):
        cur = con.execute(SQL)
        with pytest.raises(TypeError):
            cur.fetchmany("x")
        with pytest.raises(sqlite3.OperationalError):
            cur.execute("SELECT nothing FROM t")
        assert cur.fetchall() == []
        cur.execute(SQL).fetchone()
        cur.close()
        with pytest.raises(sqlite3.ProgrammingError, match="closed cursor"):
            cur.fetchone()
        cur = con.execute(SQL)
        cur.fetchone()
        con.close()
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            cur.fetchone()


def test_wrong_thread(con):
    errors = []

    def run(cur):
        try:
            cur.fetchone()
        except sqlite3.ProgrammingError as exc:
            errors.append(exc)

    with core.activate(engine()):
        for cur in (con.execute(SQL), con.execute(SQL)):
            thread = threading.Thread(target=run, args=(cur,))
            thread.start()
            thread.join()
            cur.fetchone()
            thread = threading.Thread(target=run, args=(cur,))
            thread.start()
            thread.join()
    assert len(errors) == 4


def test_error_while_stepping(con):
    def check(x):
        if x == 6:
            raise ValueError
        return x

    con.create_function("chk", 1, check)
    with core.activate(engine()):
        cur = con.execute("SELECT chk(id) FROM t")
        got = []
        with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
            for row in cur:
                got.append(row[0])
        assert got == UP[: len(got)] and len(got) >= 5
        with pytest.raises(sqlite3.OperationalError):
            con.execute("SELECT chk(id) FROM t").fetchall()


def test_longer_than_max_items_stays_lazy(con):
    con.execute("CREATE TABLE seen (id)")
    calls = []
    con.create_function("spy", 1, lambda x: calls.append(x) or x)
    with core.activate(engine(config={"max_items": 4})) as e:
        cur = con.execute("SELECT spy(id) FROM t")
        assert cur.fetchone() == (0,) and len(calls) < N
        assert ids(cur) == UP[1:]
        cur = con.execute("SELECT id FROM t")
        assert ids(cur.fetchmany(7)) == UP[:7] and ids(cur.fetchall()) == UP[7:]
    assert not e.sites


def test_changing_the_table_while_reading(con):
    with core.activate(engine()):
        for (i,) in con.execute(SQL):
            con.execute("DELETE FROM t WHERE id = ?", (i,))
        assert con.execute("SELECT count(*) FROM t").fetchone() == (0,)
        assert not con.in_transaction or con.commit() is None


def test_returning(con):
    with core.activate(engine()) as e:
        cur = con.execute("INSERT INTO t (g) VALUES (1), (2), (3) RETURNING id")
        assert ids(cur) == [12, 11, 10]
    assert next(iter(e.sites.values())).fix == "match RETURNING rows by key, not by position"
    assert con.execute("SELECT count(*) FROM t").fetchone() == (13,)


def test_values_that_only_look_equal():
    con = sqlite3.connect(":memory:")
    con.text_factory = lambda raw: raw.decode("ascii", "ignore")
    con.executescript("CREATE TABLE t (a TEXT, n); INSERT INTO t VALUES ('x', 1), ('xé', 2), ('xü', 3);")
    with core.activate(engine()):
        assert con.execute("SELECT a, n FROM t ORDER BY a").fetchall() == [("x", 1), ("x", 2), ("x", 3)]
        assert [r[1] for r in con.execute("SELECT a, n FROM t")] == [3, 2, 1]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_detect_types():
    con = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    con.executescript("CREATE TABLE t (d TIMESTAMP, n); INSERT INTO t VALUES ('2024-01-01 00:00:00', 1), ('2024-01-01 00:00:00', 2);")
    with core.activate(engine()):
        assert [r[1] for r in con.execute("SELECT * FROM t ORDER BY d")] == [2, 1]


def test_context_manager(con):
    with core.activate(engine()):
        with con as same:
            assert same is con
            con.execute("INSERT INTO t (id) VALUES (99)")
        assert not con.in_transaction


# -- Django --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def django_models():
    django = pytest.importorskip("django")
    from django.conf import settings

    if settings.configured:
        pytest.skip("Django is configured already")
    patch = Patcher()
    sqlite.install(patch)
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=[], DEFAULT_AUTO_FIELD="django.db.models.AutoField", USE_TZ=True,
    )  # fmt: skip
    django.setup()
    from django.db import connection, models

    class Book(models.Model):
        title = models.CharField(max_length=20)
        year = models.IntegerField()
        added = models.DateTimeField(null=True)

        class Meta:
            app_label = "shop"

    class Sorted(models.Model):
        year = models.IntegerField()

        class Meta:
            app_label = "shop"
            ordering = ["year"]

    with connection.schema_editor() as editor:
        editor.create_model(Book)
        editor.create_model(Sorted)
    yield Book, Sorted
    connection.close()
    patch.undo()


def test_django(django_models):
    Book, Sorted = django_models
    from django.db import connection

    with core.activate(engine()) as e:
        books = Book.objects.bulk_create([Book(title=f"b{i}", year=2000 + i // 2) for i in range(6)])
        assert [Book.objects.get(pk=b.pk).title for b in books] == [b.title for b in books]
        Sorted.objects.bulk_create([Sorted(year=y) for y in (3, 3, 1, 1)])
        assert not e.sites

        assert [b.title for b in Book.objects.all()] == ["b5", "b4", "b3", "b2", "b1", "b0"]
        assert e.sites.popitem()[1].fix == "add .order_by(...) to the queryset"

        assert Book.objects.first().title == "b0" and Book.objects.last().title == "b5"
        assert list(Book.objects.order_by("pk").values_list("title", flat=True)) == [f"b{i}" for i in range(6)]
        assert not e.sites

        got = [b.title for b in Book.objects.order_by("-year")]
        assert got == ["b5", "b4", "b3", "b2", "b1", "b0"]
        stats = e.sites.popitem()[1]
        assert (stats.site.kind, stats.fix) == ("sql.ties", 'add a unique tie-breaker: .order_by(..., "pk")')
        assert stats.site.source.startswith("got = [b.title for b in Book.objects.order_by(")

        assert [s.pk for s in Sorted.objects.all()] == [4, 3, 2, 1]
        assert e.sites.popitem()[1].site.kind == "sql.ties"

        assert [b.pk for b in Book.objects.iterator(chunk_size=2)] == [6, 5, 4, 3, 2, 1]
        assert dict(Book.objects.values_list("pk", "title"))[2] == "b1"
        e.sites.clear()
        with connection.cursor() as cur:
            cur.execute("SELECT id FROM shop_book WHERE id > %s", [3])
            assert cur.fetchall() == [(6,), (5,), (4,)]
        assert e.sites.popitem()[1].fix == "add ORDER BY to the query"


# -- SQLAlchemy ------------------------------------------------------------------------------------


def test_sqlalchemy():
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy import orm

    class Base(orm.DeclarativeBase):
        pass

    class User(Base):
        __tablename__ = "users"
        id: orm.Mapped[int] = orm.mapped_column(primary_key=True)
        name: orm.Mapped[str]
        age: orm.Mapped[int]

    db = sa.create_engine("sqlite://")
    with core.activate(engine()) as e:
        Base.metadata.create_all(db)
        assert sa.inspect(db).get_table_names() == ["users"]
        with orm.Session(db) as session:
            users = [User(name=f"u{i}", age=i // 2) for i in range(6)]
            session.add_all(users)
            session.commit()
            assert [session.get(User, u.id).name for u in users] == [f"u{i}" for i in range(6)]
            e.sites.clear()

            assert [u.name for u in session.scalars(sa.select(User))] == ["u5", "u4", "u3", "u2", "u1", "u0"]
            stats = e.sites.popitem()[1]
            assert stats.fix == "add .order_by(...) to the query" and "session.scalars(" in stats.site.source

            got = session.scalars(sa.select(User.name).order_by(User.id)).all()
            assert got == [f"u{i}" for i in range(6)] and not e.sites

            got = session.execute(sa.select(User).order_by(User.age)).scalars().all()
            assert [u.id for u in got] == [2, 1, 4, 3, 6, 5]
            assert e.sites.popitem()[1].fix == "add a unique tie-breaker: .order_by(..., Model.id)"

            assert session.scalars(sa.text("SELECT id FROM users")).all() == [6, 5, 4, 3, 2, 1]
            assert e.sites.popitem()[1].fix == "add ORDER BY to the query"
        with db.connect() as conn:
            table = User.__table__
            assert len(conn.execute(sa.select(table)).mappings().all()) == 6
            assert conn.exec_driver_sql("SELECT id FROM users").fetchmany(2) == [(6,), (5,)]


# -- aiosqlite ---------------------------------------------------------------------------------------


def test_aiosqlite():
    aiosqlite = pytest.importorskip("aiosqlite")
    import asyncio

    async def main():
        async with aiosqlite.connect(":memory:") as db:
            await db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, g)")
            await db.executemany("INSERT INTO t VALUES (?, ?)", [(i, i // 4) for i in range(N)])
            async with db.execute(SQL) as cur:  # with
                assert [r[0] async for r in cur] == DOWN
            cur = await db.cursor()
            await cur.execute(SQL + " WHERE id > ?", (5,))  # cursor
            assert await cur.fetchone() == (9,)
            assert ids(await cur.fetchmany(2)) == [8, 7] and ids(await cur.fetchall()) == [6]
            assert await cur.fetchone() is None
            both = await asyncio.gather(db.execute_fetchall(SQL), db.execute_fetchall(SQL))  # gather
            assert [ids(rows) for rows in both] == [DOWN, DOWN]
            assert ids(await asyncio.create_task(helper(db))) == [3, 2, 1, 0, 7, 6, 5, 4, 9, 8]
            assert ids(await db.execute_fetchall("SELECT id FROM t ORDER BY id")) == UP
            assert ids(await db.execute_fetchall(SQL)) == UP  # anyorder: ignore
            assert await db.execute_insert("INSERT INTO t (g) VALUES (1)") == (N,)
            db.row_factory = aiosqlite.Row
            assert [r["id"] for r in await db.execute_fetchall("SELECT id FROM t WHERE id < 2")] == [1, 0]
            with pytest.raises(sqlite3.OperationalError):
                await db.execute("SELECT * FROM nothing")

    async def helper(db):
        return await db.execute_fetchall("SELECT id, g FROM t ORDER BY g")  # helper

    with core.activate(engine()) as e:
        asyncio.run(main())
    sources = [s.site.source for s in e.sites.values()]
    assert [s.split("# ")[1] for s in sources if "# " in s] == ["with", "cursor", "gather", "helper"]
    assert len(sources) == 5
    asyncio.run(_plain(aiosqlite))


async def _plain(aiosqlite):
    async with aiosqlite.connect(":memory:") as db:
        await db.executescript("CREATE TABLE t (id); INSERT INTO t VALUES (1), (2);")
        assert await db.execute_fetchall(SQL) == [(1,), (2,)]


def test_sqlalchemy_asyncio():
    pytest.importorskip("aiosqlite")
    pytest.importorskip("greenlet")
    sa = pytest.importorskip("sqlalchemy")
    import asyncio

    from sqlalchemy import orm
    from sqlalchemy.ext import asyncio as sa_async

    class Base(orm.DeclarativeBase):
        pass

    class Item(Base):
        __tablename__ = "items"
        id: orm.Mapped[int] = orm.mapped_column(primary_key=True)
        rank: orm.Mapped[int]

    async def main():
        db = sa_async.create_async_engine("sqlite+aiosqlite://")
        async with db.begin() as con:
            await con.run_sync(Base.metadata.create_all)
        async with sa_async.async_sessionmaker(db)() as session:
            session.add_all([Item(id=i, rank=i // 2) for i in range(1, 6)])
            await session.commit()
            result = await session.execute(sa.select(Item))  # select
            assert [i.id for i in result.scalars()] == [5, 4, 3, 2, 1]
            rows = await session.scalars(sa.select(Item).order_by(Item.rank))  # ties
            assert [i.id for i in rows] == [1, 3, 2, 5, 4]
            assert (await session.scalars(sa.select(Item.id).order_by(Item.id))).all() == [1, 2, 3, 4, 5]
            assert [r.id async for r in await session.stream(sa.text("SELECT id FROM items"))] == [5, 4, 3, 2, 1]
        await db.dispose()

    with core.activate(engine()) as e:
        asyncio.run(main())
    assert [s.site.source.split("# ")[-1] for s in e.sites.values()][:2] == ["select", "ties"]
    assert len(e.sites) == 3


def test_undo_restores_connect():
    patch = Patcher()
    before = sqlite3.connect
    sqlite.install(patch)
    assert sqlite3.connect is not before is not sqlite3.dbapi2.connect
    patch.undo()
    assert sqlite3.connect is before and sqlite3.dbapi2.connect is before
