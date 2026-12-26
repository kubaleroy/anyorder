"""The SQL analyser. Every "leave alone" case here is a false alarm that must never happen."""

import sqlite3

import pytest

from anyorder.sqlorder import ORDERED_BY, PROMISED, UNKNOWN, UNORDERED, analyse

QUIET = {PROMISED, UNKNOWN}
SERVERS = ("sqlite", "postgres", "mysql")


@pytest.mark.parametrize("dialect", SERVERS)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM t",
        "select a from t where b = 'x ORDER BY a' ;",
        "SELECT a FROM t -- ORDER BY a",
        "SELECT a FROM t /* ORDER BY a */ LIMIT 3",
        "SELECT a, row_number() OVER (PARTITION BY b ORDER BY a) FROM t",
        "SELECT sum(a) OVER w FROM t WINDOW w AS (ORDER BY a)",
        "SELECT * FROM (SELECT * FROM t ORDER BY a) AS s",
        "SELECT * FROM (SELECT * FROM t ORDER BY a LIMIT 3) s WHERE b > 1",
        "WITH s AS (SELECT * FROM t ORDER BY a) SELECT * FROM s",
        "WITH a AS (SELECT * FROM t), b(x) AS (SELECT * FROM a) SELECT x FROM b",
        "SELECT DISTINCT a FROM t",
        "SELECT a, count(*) FROM t GROUP BY a HAVING count(*) > 1",
        "SELECT a FROM t UNION ALL SELECT a FROM u",
        "SELECT a FROM t EXCEPT SELECT a FROM u",
        "SELECT 'n', count(*) FROM t UNION ALL SELECT 'm', count(*) FROM u",
        "(SELECT a FROM t)",
        "SELECT t.a FROM t LEFT JOIN u ON t.id = u.id",
        "SELECT t.a FROM (t JOIN u ON t.id = u.id), v",
        "SELECT a FROM t WHERE a IS NOT DISTINCT FROM b",
        "SELECT a, (SELECT max(b) FROM u) FROM t",
        "SELECT a FROM t WHERE id IN (SELECT id FROM u ORDER BY id LIMIT 3)",
        "SELECT max(a, b) FROM t",
        "SELECT x, count(*) FROM (VALUES (1), (1), (2)) AS v(x) GROUP BY x",
        "INSERT INTO t (a) VALUES (1), (2) RETURNING id",
        "UPDATE t SET a = 1 WHERE b = 2 RETURNING id, a",
        "DELETE FROM t RETURNING *",
        "WITH d AS (SELECT 1) DELETE FROM t RETURNING *",
        "SELECT a FROM t FOR UPDATE",
        "TABLE t",
    ],
)
def test_unordered(sql, dialect):
    assert analyse(sql, dialect).status == UNORDERED


@pytest.mark.parametrize("dialect", [*SERVERS, "duckdb"])
@pytest.mark.parametrize(
    "sql",
    [
        "",
        ";",
        "-- only a comment",
        "BEGIN",
        "PRAGMA table_info(t)",
        "EXPLAIN SELECT * FROM t",
        "EXPLAIN QUERY PLAN SELECT * FROM t",
        "SHOW TABLES",
        "DESCRIBE t",
        "CREATE TABLE x AS SELECT * FROM t",
        "INSERT INTO t SELECT * FROM u",
        "UPDATE t SET a = 1",
        "CALL f()",
        "EXECUTE p",
        "FETCH ALL FROM c",
        "COPY t TO STDOUT",
        "SELECT * FROM t; SELECT * FROM u",
        "SELECT 'abc",
        "SELECT (a FROM t",
        "SELECT a) FROM t",
        "SELECT 1",
        "SELECT 1 UNION ALL SELECT 2",
        "SELECT count(*), max(a) FROM t",
        "SELECT coalesce(sum(a), 0) FROM t WHERE b",
        "SELECT count(*) FILTER (WHERE a > 1) FROM t",
        "VALUES (3), (1), (2)",
        "SELECT * FROM (VALUES (3), (1)) AS v",
        "SELECT * FROM generate_series(1, 5)",
        "SELECT * FROM generate_series(1, 5) AS g(x) WHERE x > 2",
        "SELECT unnest(tags) FROM t",
        "SELECT value FROM json_each('[3,1,2]')",
        "SELECT value FROM t, json_each(t.tags)",
        "SELECT id, unnest(tags) FROM t ORDER BY id",
        "SELECT t.id, j.value FROM t, json_each(t.tags) j ORDER BY t.id",
        "SELECT * FROM my_function(3)",
        "SELECT * FROM pragma_table_info('t')",
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 5) SELECT x FROM c",
        "WITH v(x) AS (VALUES (3), (1)) SELECT x FROM v",
        "SELECT a FROM t ORDER BY b",
        "SELECT a FROM t ORDER BY lower(a)",
        "SELECT a FROM t ORDER BY a, b",
        "SELECT lower(a) AS b FROM t ORDER BY a",
        "SELECT lower(name) AS name FROM t ORDER BY t.name",
        "SELECT u.* FROM t JOIN u ON t.id = u.id ORDER BY t.created_at",
        "SELECT t.id AS n FROM t FULL JOIN u USING (id) ORDER BY id",
        "SELECT a FROM t ORDER BY ?",
        "SELECT a + ? FROM t ORDER BY a + ?",
        "SELECT random() FROM t ORDER BY random()",
        "SELECT a FROM t ORDER BY 1 + 1",
        "SELECT a, b + 1 AS c, z AS b FROM t ORDER BY b + 1",
        "SELECT id, b AS a, g AS a FROM t ORDER BY a",
        "SELECT a.id, b.id FROM a, b ORDER BY id",
        "SELECT a FROM t UNION SELECT b AS y FROM u ORDER BY y",
        "SELECT a FROM t ORDER BY",
        "x" * 60_000,
    ],
)
def test_left_alone(sql, dialect):
    verdict = analyse(sql, dialect)
    assert verdict.status in QUIET or verdict.positions(["a"] * (verdict.width or 2)) is None


@pytest.mark.parametrize(
    "sql, names, positions",
    [
        ("SELECT id, a FROM t ORDER BY a", ["id", "a"], (1,)),
        ("SELECT id, a FROM t ORDER BY 2 DESC, 1 LIMIT 3 OFFSET 1", ["id", "a"], (1, 0)),
        ("SELECT id, lower(a) AS k FROM t ORDER BY k ASC NULLS LAST", ["id", "k"], (1,)),
        ("SELECT id, lower(a) k FROM t ORDER BY lower(A)", ["id", "k"], (1,)),
        ('SELECT "t"."id", "t"."a" FROM "t" ORDER BY "t"."a" ASC', ["id", "a"], (1,)),
        ("SELECT t.id AS t_id, t.a AS t_a FROM t ORDER BY t.a, t.id", ["t_id", "t_a"], (1, 0)),
        ("SELECT t.id AS t_id, t.a AS t_a FROM t ORDER BY a", ["t_id", "t_a"], (1,)),
        ("SELECT a, count(*) FROM t GROUP BY a ORDER BY count(*) DESC", ["a", "count(*)"], (1,)),
        ("SELECT * FROM t ORDER BY a", ["id", "A"], (1,)),
        ("SELECT * FROM t ORDER BY t.a", ["id", "a"], (1,)),
        ("SELECT u.*, t.a FROM t JOIN u ON u.id = t.id ORDER BY t.a", ["x", "y", "a"], (2,)),
        ("SELECT t.a, u.* FROM t JOIN u ON u.id = t.id ORDER BY t.a", ["a", "x", "y"], (0,)),
        ("SELECT * FROM t JOIN u ON u.id = t.id ORDER BY a", ["a", "x", "a"], None),
        ("SELECT *, b AS a FROM t ORDER BY a", ["id", "a", "b", "a"], None),
        ("SELECT t.a AS x, (u.a) FROM t, u ORDER BY a", ["x", "a"], None),
        ("SELECT * FROM t ORDER BY missing", ["id", "a"], None),
        ("SELECT id, a FROM t ORDER BY a", ["id", "a", "extra"], None),
        ("SELECT id, a FROM t ORDER BY 3", ["id", "a"], None),
        ("SELECT a FROM t UNION SELECT b FROM u ORDER BY a", ["a"], (0,)),
        ("SELECT a FROM t UNION ALL SELECT b FROM u ORDER BY 1", ["a"], (0,)),
        ("(SELECT a, b FROM t) UNION (SELECT a, b FROM u) ORDER BY b", ["a", "b"], (1,)),
        ("SELECT id, (SELECT max(x) FROM u ORDER BY x) AS m FROM t ORDER BY m", ["id", "m"], (1,)),
        ("SELECT DISTINCT a, b FROM t ORDER BY a", ["a", "b"], (0,)),
        ("WITH s AS (SELECT * FROM t) SELECT id, a FROM s ORDER BY a", ["id", "a"], (1,)),
        ("SELECT id, a FROM t ORDER BY a FOR UPDATE", ["id", "a"], (1,)),
        ("(SELECT id, a FROM t ORDER BY a)", ["id", "a"], (1,)),
    ],
)
@pytest.mark.parametrize("dialect", [*SERVERS, "duckdb"])
def test_sort_keys(sql, names, positions, dialect):
    if dialect == "mysql":
        sql = sql.replace('"', "`")
    verdict = analyse(sql, dialect)
    assert verdict.status == ORDERED_BY
    assert verdict.positions(names) == positions


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("SELECT * FROM t", QUIET),
        ("SELECT a, b + 1 FROM t WHERE a > 3 LIMIT 5", QUIET),
        ("FROM t", QUIET),
        ("SELECT * FROM 'data.parquet'", QUIET),
        ("SELECT * FROM read_csv('x.csv')", QUIET),
        ("SELECT a FROM t UNION ALL SELECT a FROM u", QUIET),
        ("SELECT a, count(*) FROM t GROUP BY a UNION ALL SELECT 'all', count(*) FROM t", QUIET),
        ("SELECT row_number() OVER () FROM t", QUIET),
        ("SELECT a, max(a) OVER (ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) FROM t", QUIET),
        ("SELECT * FROM (SELECT * FROM t ORDER BY a) WHERE b", QUIET),
        ("SELECT * FROM (SELECT a, count(*) FROM t GROUP BY a ORDER BY a)", QUIET),
        ("WITH s AS (SELECT a FROM t GROUP BY a ORDER BY a) SELECT * FROM s", QUIET),
        ("SELECT * FROM t POSITIONAL JOIN u", QUIET),
        ("SELECT * FROM t, unnest(t.l)", QUIET),
        ("SELECT a, b FROM t ORDER BY ALL", QUIET),
        ("DELETE FROM t RETURNING *", QUIET),
        ("PIVOT t ON a", QUIET),
        ("SUMMARIZE t", QUIET),
        ("SELECT * EXCLUDE (a) FROM t ORDER BY b", QUIET),
        ("SELECT a, count(*) FROM t GROUP BY a", {UNORDERED}),
        ("SELECT a, count(*) FROM t GROUP BY ALL", {UNORDERED}),
        ("SELECT DISTINCT a FROM t", {UNORDERED}),
        ("SELECT * FROM t JOIN u USING (id)", {UNORDERED}),
        ("SELECT * FROM t JOIN read_csv('x.csv') u USING (id)", {UNORDERED}),
        ("SELECT * FROM t, u", {UNORDERED}),
        ("SELECT a FROM t UNION SELECT a FROM u", {UNORDERED}),
        ("SELECT a FROM t INTERSECT SELECT a FROM u", {UNORDERED}),
        ("SELECT a, sum(b) OVER (PARTITION BY a) FROM t", {UNORDERED}),
        ("SELECT * FROM (SELECT a, count(*) FROM t GROUP BY a) WHERE a > 1", {UNORDERED}),
        ("SELECT {'x': a, 'y': b} AS s, [1, 2], c FROM t ORDER BY c", {ORDERED_BY}),
    ],
)
def test_duckdb_keeps_insertion_order(sql, expected):
    assert analyse(sql, "duckdb").status in expected


@pytest.mark.parametrize(
    "sql, dialect, expected",
    [
        ("SELECT $$ ORDER BY $$ FROM t", "postgres", {UNORDERED}),
        ("SELECT $x$ $$ ' $x$ FROM t", "postgres", {UNORDERED}),
        (r"SELECT E'\' ORDER BY 1 --' FROM t", "postgres", {UNORDERED}),
        ("SELECT a /* x /* y */ ORDER BY a */ FROM t", "postgres", {UNORDERED}),
        ("SELECT a /* x /* y */ FROM t ORDER BY a", "sqlite", {ORDERED_BY}),
        (r"SELECT '\' ORDER BY 1 -- ' FROM t", "mysql", {UNORDERED}),
        ("SELECT a FROM t # ORDER BY a", "mysql", {UNORDERED}),
        ("SELECT a FROM t /*! ORDER BY a */", "mysql", QUIET),
        ("SELECT a, count(*) FROM t GROUP BY a", "mysql-sorted", QUIET),
        ("SELECT a FROM t USE INDEX FOR ORDER BY (i) ORDER BY a", "mysql", QUIET),
        ("SELECT [ORDER BY] FROM [t]", "sqlite", {UNORDERED}),
        ('SELECT "Name", x AS name FROM t ORDER BY name', "postgres", {ORDERED_BY}),
        ('SELECT "Name" FROM t ORDER BY name', "postgres", QUIET),
        ('SELECT name FROM t ORDER BY name COLLATE "C"', "postgres", {ORDERED_BY}),
        ('SELECT lower(name) AS name FROM t ORDER BY name COLLATE "C"', "postgres", QUIET),
        ("SELECT a FROM t WHERE x = %s AND y = %(y)s", "postgres", {UNORDERED}),
        ("SELECT DISTINCT ON (a) a, b FROM t ORDER BY a, b", "postgres", {ORDERED_BY}),
        ("SELECT a::text, tags[1:2] FROM t", "postgres", {UNORDERED}),
        ("SELECT 1 FROM DUAL", "mysql", QUIET),
    ],
)
def test_dialects(sql, dialect, expected):
    assert analyse(sql, dialect).status in expected


def test_catalog_and_verb():
    assert analyse("SELECT name FROM sqlite_master").catalog
    assert analyse("SELECT x FROM information_schema.tables", "postgres").catalog
    assert not analyse("SELECT name FROM t").catalog
    assert analyse("INSERT INTO t VALUES (1) RETURNING id").verb == "insert"
    assert analyse("SELECT a FROM t ORDER BY  a\n DESC LIMIT 2").order_text == "a DESC"


def test_unknown_dialect_is_an_error():
    with pytest.raises(ValueError):
        analyse("SELECT 1", "oracle")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, a FROM t ORDER BY a",
        "SELECT id, a AS b, b AS a FROM t ORDER BY a",
        "SELECT id, a AS b, b AS a FROM t ORDER BY t.a",
        "SELECT id, a AS b, b AS a FROM t ORDER BY b COLLATE NOCASE",
        "SELECT *, a + b AS s FROM t ORDER BY s, 2",
        "SELECT *, b AS a2 FROM t ORDER BY t.b",
        "SELECT a + b, id FROM t ORDER BY a + b",
        "SELECT t.a, u.b, t.id FROM t JOIN t u ON t.id = u.id ORDER BY u.b",
        "SELECT a, id FROM t UNION SELECT b, id FROM t ORDER BY a",
    ],
)
def test_ties_are_real_ties_for_sqlite(sql):
    """Replace the sort keys by our columns: sorting by them alone must give an equal sequence of keys."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a, b)")
    con.executemany("INSERT INTO t (a, b) VALUES (?, ?)", [(i * 7 % 5, i * 3 % 4) for i in range(40)])
    cur = con.execute(sql)
    rows = cur.fetchall()
    positions = analyse(sql).positions([d[0] for d in cur.description])
    keys = [tuple(r[p] for p in positions) for r in rows]
    assert keys == sorted(keys) and len(set(keys)) < len(keys)
