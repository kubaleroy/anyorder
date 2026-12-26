"""DuckDB: every way to fetch, for results it does and does not promise an order for."""

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import duckdb_

duckdb = pytest.importorskip("duckdb")
ROOT = __file__.rsplit("/", 1)[0]
OLD = duckdb.__version__.startswith("1.")
TIES = "SELECT id, g, n FROM t ORDER BY g"
TIED = [2, 1, 0, 5, 4, 3]
UP, DOWN = list(range(6)), [5, 4, 3, 2, 1, 0]
# Forces an order that DuckDB does not promise but the test can compare with.
JOIN = "SELECT t.id, t.g FROM t JOIN u ON t.id = u.id"


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    duckdb_.install(patch)
    yield
    patch.undo()


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT range::INTEGER AS id, (range // 3)::BIGINT AS g, 'n' || range AS n FROM range(6)")
    con.execute("CREATE TABLE u AS SELECT id FROM t")
    yield con
    con.close()


def engine(**kw):
    config = core.Config(roots=(ROOT,), **kw.pop("config", {}))
    return core.Engine(config, mode=kw.pop("mode", "shuffle"), strategy="reverse", **kw)


def ids(rows):
    return [r[0] for r in rows]


def test_rows_of_a_connection(con):
    plain = ids(con.execute(JOIN).fetchall())
    with core.activate(engine()) as e:
        assert ids(con.execute(JOIN).fetchall()) == plain[::-1]
        con.execute(JOIN)  # here
        got = [con.fetchone(), con.fetchone(), *con.fetchmany(), *con.fetchmany(2), *con.fetchall()]
        assert ids(got) == plain[::-1]
        assert con.fetchone() is None and con.fetchall() == [] and con.fetchmany(3) == []
        assert ids(con.execute(TIES).fetchmany(100)) == TIED
        assert ids(con.execute(query="SELECT DISTINCT g FROM t WHERE id > ?", parameters=[4]).fetchall()) == [1]
    sites = {s.site.source: s for s in e.sites.values()}
    assert sites["con.execute(JOIN)  # here"].fix == "add ORDER BY to the query"
    assert ids(con.execute(JOIN).fetchall()) == plain


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM t",
        "SELECT id FROM t WHERE id < 100",
        "SELECT id FROM (SELECT * FROM t ORDER BY id) WHERE g < 2",
        "SELECT id FROM t ORDER BY id",
        "SELECT id FROM t WHERE g = 0 UNION ALL SELECT id FROM t WHERE g = 1",
        "SELECT unnest([0, 1, 2, 3, 4, 5])",
        "FROM range(6)",
    ],
)
def test_promised_order_is_kept(con, sql):
    with core.activate(engine()) as e:
        assert ids(con.execute(sql).fetchall()) == UP
        assert ids(con.sql(sql).fetchall()) == UP
        assert con.execute(sql).df().iloc[:, 0].tolist() == UP
    assert not e.sites


def test_relations(con):
    with core.activate(engine()) as e:
        assert ids(con.sql(TIES).fetchall()) == TIED
        assert ids(con.table("t").order("g").fetchall()) == TIED
        assert ids(con.table("t").fetchall()) == UP
        assert ids(con.table("t").filter("id > 1").order("id").fetchall()) == [2, 3, 4, 5]
        grouped = con.table("t").aggregate("g, count(*) AS c", "g")
        assert sorted(grouped.fetchall()) == [(0, 3), (1, 3)]
    assert {s.site.kind for s in e.sites.values()} == {"sql.ties", "sql.no-order-by"}
    order = grouped.fetchall()
    with core.activate(engine()):
        assert grouped.fetchall() == order[::-1]


@pytest.mark.skipif(not OLD, reason="DuckDB 2 has no fetchone() on relations")
def test_reading_a_relation_step_by_step(con):
    with core.activate(engine()):
        relation = con.sql(TIES)
        got = [relation.fetchone(), *relation.fetchmany(2), *relation.fetchall()]
        assert ids(got) == TIED
        assert ids(relation.fetchall()) == TIED
        relation.fetchone()
        relation.fetchall()
        assert _column(relation.to_arrow_table()) == TIED
        relation = con.sql(TIES)
        while relation.fetchone():
            pass
        assert relation.fetchone() is None


@pytest.mark.skipif(OLD, reason="new in DuckDB 2")
def test_new_relation_methods(con):
    with core.activate(engine()):
        assert ids(con.sql(TIES).iter_rows()) == TIED
        assert [r["id"] for r in con.sql(TIES).to_dicts()] == TIED
        assert ids(con.table("t").iter_rows()) == UP
    with core.activate(engine(config={"max_items": 3})):
        assert ids(con.sql(TIES).iter_rows()) == UP


def _formats():
    return ["df", "fetchdf", "fetch_df", "to_df", "pl", "arrow", "fetch_arrow_table", "to_arrow_table", "fetchnumpy"]


def _column(result, name="id"):
    column = result[name]
    return column.to_pylist() if hasattr(column, "to_pylist") else column.tolist() if hasattr(column, "tolist") else column.to_list()


@pytest.mark.filterwarnings("ignore")
@pytest.mark.parametrize("name", _formats())
@pytest.mark.parametrize("source", ["relation", "connection"])
def test_tables(con, name, source):
    needs = {"pl": "polars", "fetchnumpy": "numpy"}.get(name, "pandas" if "df" in name else "pyarrow")
    pytest.importorskip(needs)
    if needs == "polars":
        pytest.importorskip("pyarrow")

    def fetch(sql):
        target = con.sql(sql) if source == "relation" else con.execute(sql)
        if name not in dir(target):
            pytest.skip("not in this version")
        result = getattr(target, name)()
        return result.read_all() if hasattr(result, "read_all") else result

    plain = fetch(TIES)
    with core.activate(engine()):
        shuffled = fetch(TIES)
        assert _column(fetch("SELECT id, n FROM t ORDER BY id")) == UP
        assert _column(fetch("SELECT id, n FROM t")) == UP
    if name == "arrow" and _column(shuffled) == UP:
        return  # a reader in some versions: not buffered, not shuffled
    assert _column(plain) == UP and _column(shuffled) == TIED
    assert type(shuffled) is type(plain)
    if needs == "pandas":
        assert (shuffled.dtypes == plain.dtypes).all()
        assert type(shuffled.index) is type(plain.index) and shuffled.index.equals(plain.index)
        assert shuffled.columns.equals(plain.columns)
    if needs in ("pyarrow", "polars"):
        assert shuffled.schema == plain.schema
    if needs == "numpy":
        assert {k: v.dtype for k, v in shuffled.items()} == {k: v.dtype for k, v in plain.items()}


def test_the_module_itself():
    duckdb.execute("CREATE OR REPLACE TEMP TABLE t AS SELECT range AS id, range // 3 AS g, 'n' AS n FROM range(6)")
    with core.activate(engine()) as e:
        assert ids(duckdb.sql(TIES).fetchall()) == TIED
        assert ids(duckdb.execute(TIES).fetchall()) == TIED
        duckdb.execute(TIES)
        assert duckdb.fetchone()[0] == 2 and ids(duckdb.fetchmany(2)) == [1, 0]
        assert ids(duckdb.fetchall()) == [5, 4, 3]
        other = duckdb.connect()
        assert duckdb.execute("SELECT 7", connection=other).fetchall() == [(7,)]
    assert len(e.sites) == 3
    duckdb.execute("DROP TABLE t")


@pytest.mark.skipif(OLD, reason="DuckDB 1 drops the rest of the chunk")
def test_fetchone_then_df(con):
    pytest.importorskip("pandas")
    plain = con.execute(TIES).df()
    with core.activate(engine()):
        con.execute(TIES)
        assert con.fetchone()[0] == 2
        rest = con.df()
    assert rest["id"].tolist() == TIED[1:]
    assert (rest.dtypes == plain.dtypes).all()


def test_values_that_only_look_equal(con):
    sql = "SELECT i, make_timestamp_ns(1700000000000000000 + i) AS ts FROM range(3) r(i) JOIN u ON i = id ORDER BY ts"
    big = "SELECT i, CASE WHEN i < 2 THEN 9007199254740992 + i END AS b FROM range(3) r(i) ORDER BY b"
    with core.activate(engine()):
        assert ids(con.execute(sql).fetchall()) == [0, 1, 2]
        if pytest.importorskip("pandas"):
            assert con.execute(sql).df()["i"].tolist() == [0, 1, 2]
            assert con.execute(big).df()["i"].tolist() == [0, 1, 2]


def test_null_keys_tie(con):
    pytest.importorskip("pandas")
    sql = "SELECT id, CASE WHEN id > 2 THEN n END AS k FROM t WHERE id < 4 ORDER BY k NULLS FIRST"
    with core.activate(engine()):
        assert ids(con.execute(sql).fetchall()) == [2, 1, 0, 3]
        assert con.execute(sql).df()["id"].tolist() == [2, 1, 0, 3]


def test_state_and_errors(con):
    with core.activate(engine()):
        con.execute(TIES)
        con.fetchone()
        con.executemany("INSERT INTO u VALUES (?)", [(1,)])
        assert con.fetchone() != (1, 0, "n1")
        con.execute(TIES)
        con.execute("SELECT 42")
        assert con.fetchall() == [(42,)]
        cur = con.cursor()
        cur.execute(TIES)
        cur.fetchone()
        cur.close()
        with pytest.raises(duckdb.Error):
            cur.fetchone()
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM nothing")
    with core.activate(engine(config={"max_items": 4})):
        con.execute(TIES)
        got = [con.fetchone(), *con.fetchmany(5), *con.fetchall()]
        assert ids(got) == UP
    with core.activate(engine(mode="record")) as e:
        assert ids(con.execute(TIES).fetchall()) == UP
    assert len(e.sites) == 1


def test_engine_stops_between_execute_and_fetch(con):
    with core.activate(engine()):
        con.execute(TIES)
    assert ids(con.fetchall()) == UP


def test_undo():
    patch = Patcher()
    before = duckdb.execute, duckdb.DuckDBPyConnection.execute
    duckdb_.install(patch)
    patch.undo()
    assert (duckdb.execute, duckdb.DuckDBPyConnection.execute) == before
