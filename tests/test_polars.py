import datetime as dt
import random
import subprocess
import sys

import pytest

pl = pytest.importorskip("polars")

from anyorder import Config, Engine, activate  # noqa: E402
from anyorder._patch import Patcher  # noqa: E402
from anyorder.adapters import polars_  # noqa: E402
from anyorder.adapters.polars_ import sql_is_unordered  # noqa: E402

HERE = __file__.rpartition("/")[0]


@pytest.fixture(autouse=True, scope="module")
def patched():
    patch = Patcher()
    polars_.install(patch)
    yield
    patch.undo()


def engine(mode="shuffle", **kw):
    kw.setdefault("strategy", "reverse")
    return Engine(Config(roots=(HERE,)), mode=mode, **kw)


def collect(x):
    return x.collect() if isinstance(x, pl.LazyFrame) else x


def rows(x):
    x = collect(x)
    return x.to_list() if isinstance(x, pl.Series) else x.rows()


def bag(x):
    # polars.unique on the streaming engine itself turns -0.0 into 0.0; they are equal.
    return sorted(repr(r).replace("-0.0", "0.0") for r in rows(x))


def run(func, **kw):
    """(result without Anyorder, result with it, the engine)"""
    plain = collect(func())
    eng = engine(**kw)
    with activate(eng):
        shuffled = collect(func())
    return plain, shuffled, eng


def kinds(eng):
    return {s.site.kind for s in eng.sites.values()}


DF = pl.DataFrame({
    "k": [3, 1, 2, 1, 3, 2, 5, 4], "g": list("abcabcdd"), "v": [1, 2, 3, 4, 5, 6, 7, 8],
})
OTHER = pl.DataFrame({"k": [1, 2, 2, 3, 9], "w": [10, 20, 21, 30, 90]})

# -- what must be shuffled -----------------------------------------------------------------

FRAME_OPS = {
    "group_by.agg": lambda f: f.group_by("k").agg(pl.col("v").sum()),
    "group_by.len": lambda f: f.group_by("k").len(),
    "group_by.first": lambda f: f.group_by("k").first(),
    "group_by.all": lambda f: f.group_by("k").all(),
    "group_by.having": lambda f: f.group_by("k").having(pl.len() > 1).agg(pl.col("v")),
    "group_by.expr": lambda f: f.group_by(pl.col("v") // 3, z=pl.col("k") > 2).agg(pl.len()),
    "group_by.head": lambda f: f.group_by("g").head(2),
    "group_by.tail": lambda f: f.group_by("g", "k").tail(1),
    "unique": lambda f: f.unique(),
    "unique.subset": lambda f: f.unique("k", keep="first"),
    "join.inner": lambda f: f.join(other(f), on="k"),
    "join.left": lambda f: f.join(other(f), on="k", how="left"),
    "join.right": lambda f: f.join(other(f), on="k", how="right"),
    "join.full": lambda f: f.join(other(f), on="k", how="full"),
    "join.semi": lambda f: f.join(other(f), on="k", how="semi"),
    "join.cross": lambda f: f.join(other(f), how="cross"),
    "join.none": lambda f: f.join(other(f), on="k", maintain_order="none"),
    "join_where": lambda f: f.join_where(other(f), pl.col("v") > pl.col("w") // 10),
    "unpivot": lambda f: f.unpivot(["k", "v"], index="g"),
    "top_k": lambda f: f.top_k(4, by="v"),
    "bottom_k": lambda f: f.bottom_k(4, by="v"),
    "pivot": lambda f: f.pivot("g", on_columns=["a", "b", "c", "d"], index="k", values="v",
                               aggregate_function="sum", maintain_order=False),
    "sort ties": lambda f: f.sort("g"),
    "sort ties desc": lambda f: f.sort("g", descending=True),
    "sort ties expr": lambda f: f.sort([pl.col("k") % 2, "g"], descending=[True, False]),
    "map_groups": lambda f: (
        f.group_by("g").map_groups(lambda d: d.head(2))
        if isinstance(f, pl.DataFrame)
        else f.group_by("g").map_groups(lambda d: d.head(2), schema=None)
    ),
    "select unique": lambda f: f.select(pl.col("k").unique()),
    "select mode": lambda f: f.select(pl.col("g").mode()),
    "select value_counts": lambda f: f.select(pl.col("k").value_counts()),
    "select top_k": lambda f: f.select(pl.col("v").top_k(3)),
    "select sort_by": lambda f: f.select(pl.col("v").sort_by("g")),
    "agg unique": lambda f: f.group_by("g", maintain_order=True).agg(
        pl.col("k").unique().alias("u")).select(pl.col("u").list.sort()),
}
if hasattr(pl, "union"):
    FRAME_OPS["union"] = lambda f: pl.union([f, f])


def other(f):
    return OTHER.lazy() if isinstance(f, pl.LazyFrame) else OTHER


@pytest.mark.parametrize("lazy", [False, True], ids=["eager", "lazy"])
@pytest.mark.parametrize("strategy", ["reverse", "random"])
@pytest.mark.parametrize("name", FRAME_OPS)
def test_shuffles_rows_and_nothing_else(name, strategy, lazy):
    frame = DF.lazy() if lazy else DF
    plain, shuffled, eng = run(lambda: FRAME_OPS[name](frame), strategy=strategy, seed=1)
    assert shuffled.schema == plain.schema
    assert bag(shuffled) == bag(plain)
    assert len(eng.sites) == 1, "one operation is one event site"
    (stats,) = eng.sites.values()
    assert stats.events == 1 and stats.permuted == 1
    assert stats.fix
    again = run(lambda: FRAME_OPS[name](frame), strategy=strategy, seed=1)[1]
    assert again.rows() == shuffled.rows(), "same seed, same order"


@pytest.mark.parametrize("lazy", [False, True], ids=["eager", "lazy"])
@pytest.mark.parametrize("name", [n for n in FRAME_OPS if n not in ("agg unique",)])
def test_order_really_changes(name, lazy):
    frame = DF.lazy() if lazy else DF
    orders = {str(run(lambda: FRAME_OPS[name](frame), strategy="random", seed=s)[1].rows())
              for s in range(12)}
    if name.startswith("sort ties") and not lazy:
        # Runs of two can only be swapped, and the engine never returns the original order.
        assert orders.isdisjoint({str(FRAME_OPS[name](DF).rows())})
    else:
        assert len(orders) > 1


SERIES_OPS = {
    "unique": lambda s: s.unique(),
    "mode": lambda s: s.mode(),
    "value_counts": lambda s: s.value_counts(),
    "top_k": lambda s: s.top_k(4),
    "top_k_by": lambda s: s.top_k_by(pl.Series(range(10)), 3),
    "bottom_k": lambda s: s.bottom_k(4),
}


@pytest.mark.parametrize("name", SERIES_OPS)
def test_series(name):
    s = pl.Series("s", [3, 1, 2, 3, 2, 1, 5, 4, 5, 4])
    orders = set()
    for seed in range(8):
        plain, shuffled, eng = run(lambda: SERIES_OPS[name](s), strategy="random", seed=seed)
        assert type(shuffled) is type(plain) and bag(shuffled) == bag(plain)
        (stats,) = eng.sites.values()
        assert stats.permuted == 1 and len(stats.before) >= 2
        orders.add(str(rows(shuffled)))
    assert len(orders) > 1


def test_value_counts_sorted_moves_equal_counts_only():
    s = pl.Series("s", list("aabbccddde"))
    seen = set()
    for seed in range(10):
        _, out, eng = run(lambda: s.value_counts(sort=True), strategy="random", seed=seed)
        assert out["count"].to_list() == [3, 2, 2, 2, 1]
        assert out["s"][0] == "d" and out["s"][4] == "e"
        seen.add(tuple(out["s"]))
    assert len(seen) > 2
    _, _, eng = run(lambda: pl.Series("s", list("aab")).value_counts(sort=True))
    assert not eng.sites


def test_group_iteration():
    def names():
        out = []
        for name, data in DF.group_by("g"):
            assert data["g"].unique().to_list() == [name[0]]
            assert data["v"].is_sorted()
            out.append(name)
        return out

    eng = engine()
    with activate(eng):
        assert names() == [("d",), ("c",), ("b",), ("a",)]
        assert list(dict(iter(DF.group_by("g", maintain_order=True)))) == [(c,) for c in "abcd"]
    assert kinds(eng) >= {"polars.group_by"}


def test_partition_by():
    eng = engine()
    with activate(eng):
        parts = DF.partition_by("g", maintain_order=False)
        keyed = DF.partition_by("g", maintain_order=False, as_dict=True)
        default = DF.partition_by("g")
        with pytest.raises(ValueError):
            DF.partition_by("g", maintain_order=False, as_dict=True, include_key=False)
    assert [p["g"][0] for p in parts] == list("dcba")
    assert list(keyed) == [(c,) for c in "dcba"]
    assert all(v["g"][0] == k[0] for k, v in keyed.items())
    assert [p["g"][0] for p in default] == list("abcd")
    assert len(eng.sites) == 2


# -- what must be left alone ---------------------------------------------------------------

ORDERED = {
    "group_by": lambda f: f.group_by("k", maintain_order=True).agg(pl.col("v").sum()),
    "group_by.head": lambda f: f.group_by("k", maintain_order=True).head(1),
    "unique": lambda f: f.unique("k", keep="first", maintain_order=True),
    "join.left": lambda f: f.join(other(f), on="k", maintain_order="left").select("v"),
    # Only the order of the right side is promised: which left match comes first is open.
    "join.right": lambda f: f.join(other(f), on="k", maintain_order="right").select("w"),
    "join.left_right": lambda f: f.join(other(f), on="k", maintain_order="left_right"),
    "sort stable": lambda f: f.sort("g", maintain_order=True),
    "filter": lambda f: f.filter(pl.col("v") > 2),
    "with_columns": lambda f: f.with_columns(x=pl.col("v").sum().over("g")),
    "concat": lambda f: pl.concat([f, f]),
    "head": lambda f: f.head(3),
    "explode": lambda f: f.with_columns(x=pl.lit([1, 2])).explode("x"),
    "expr.unique": lambda f: f.select(pl.col("k").unique(maintain_order=True)),
    "expr.sort": lambda f: f.select(pl.col("g").sort()),
    "expr.sort_by": lambda f: f.select(pl.col("v").sort_by("g", maintain_order=True)),
    "unique_counts": lambda f: f.select(pl.col("g").unique_counts()),
    "join_asof": lambda f: f.sort("v").join_asof(other(f).sort("w"), left_on="v", right_on="w"),
    "group_by_dynamic": lambda f: f.sort("v").group_by_dynamic("v", every="2i").agg(pl.len()),
    "rolling": lambda f: f.sort("v").rolling("v", period="2i").agg(pl.len()),
    "update": lambda f: f.update(other(f).rename({"w": "v"}), on="k"),
}


@pytest.mark.parametrize("lazy", [False, True], ids=["eager", "lazy"])
@pytest.mark.parametrize("name", ORDERED)
def test_promised_order_is_kept(name, lazy):
    frame = DF.lazy() if lazy else DF
    plain, shuffled, eng = run(lambda: ORDERED[name](frame))
    assert shuffled.equals(plain)
    if not lazy:  # a lazy sort cannot know that its keys are unique
        assert not eng.sites


def test_sort_without_ties_is_no_event():
    for by in ("v", ["g", "v"], pl.col("v") * -1, DF.columns):
        plain, out, eng = run(lambda: DF.sort(by))
        assert out.equals(plain) and not eng.sites
        assert run(lambda: DF.lazy().sort(by))[1].equals(plain)


def test_eager_pivot_default_keeps_order():
    def pivot():
        return DF.pivot("g", index="k", values="v", aggregate_function="sum")

    plain, out, eng = run(pivot)
    assert out.equals(plain) and not eng.sites


def test_sorted_result_does_not_care():
    plain, out, _ = run(lambda: DF.group_by("k").agg(pl.col("v").sum()).sort("k"))
    assert out.equals(plain)


def test_record_mode_changes_nothing_but_notes():
    eng = engine("record")
    with activate(eng):
        out = DF.sort("g")
        DF.lazy().unique()
        DF.group_by("g").agg(pl.len())
    assert out.equals(DF.sort("g"))
    assert kinds(eng) == {"polars.sort-ties", "polars.unique", "polars.group_by"}
    assert all(s.permuted == 0 for s in eng.sites.values())


def test_only_and_ignored_kinds():
    with activate(engine(only=set())):
        out = DF.unique("k", keep="first")
    assert out.equals(DF.unique("k", keep="first", maintain_order=True))
    eng = Engine(Config(roots=(HERE,), ignore_kinds=("polars",)), mode="shuffle")
    with activate(eng):
        for op in FRAME_OPS.values():
            op(DF), op(DF.lazy())
        DF.sort("g"), DF["k"].unique(), list(DF.group_by("g"))
    assert not eng.sites


def test_ignore_comment():
    eng = engine()
    with activate(eng):
        DF.group_by("k").len()  # anyorder: ignore
        DF.lazy().unique()  # anyorder: ignore
    assert not eng.sites


def test_max_items():
    eng = Engine(Config(roots=(HERE,), max_items=3), mode="shuffle", strategy="reverse")
    with activate(eng):
        DF.unique(), DF.sort("g"), DF["k"].unique(), DF["k"].value_counts(), list(DF.group_by("k"))
    assert not eng.sites


# -- exactness -----------------------------------------------------------------------------


def test_sort_keys_are_evaluated_on_the_original_rows():
    halves = pl.int_range(pl.len()) // 4
    for frame in (DF, DF.lazy()):
        _, out, eng = run(lambda: frame.sort(halves))
        assert out["v"].to_list() == [4, 3, 2, 1, 8, 7, 6, 5]
        assert eng.sites


def test_random_sort_key_is_evaluated_once():
    calls = []

    def key(s):
        calls.append(1)
        return s % 2

    with activate(engine()):
        out = DF.sort(pl.col("v").map_batches(key, return_dtype=pl.Int64))
    assert len(calls) == 1
    assert out["v"].to_list() == [8, 6, 4, 2, 7, 5, 3, 1]


def test_order_inside_groups_is_kept():
    for frame in (DF, DF.lazy()):
        for seed in range(6):
            for op in (
                lambda: frame.group_by("g").head(2),
                lambda: frame.group_by("g").map_groups(
                    lambda d: d, **({} if frame is DF else {"schema": None})),
            ):
                out = run(op, strategy="random", seed=seed)[1]
                for (g,), part in out.group_by("g"):
                    assert part["v"].to_list() == sorted(part["v"])
                # and the rows of a group stay together
                assert out["g"].rle_id().max() == 3
    _, out, _ = run(lambda: DF.lazy().group_by("g").agg("v"))
    assert dict(out.rows())["a"] == [1, 4]


def test_callbacks_inside_polars_are_seen():
    eng = engine()
    with activate(eng):
        DF.group_by("g", maintain_order=True).map_groups(
            lambda d: d.vstack(d).unique("v")
        )
    assert kinds(eng) == {"polars.unique"}


def test_exceptions_are_the_original_ones():
    calls = [
        lambda: DF.unique("nope"),
        lambda: DF.join(OTHER, on="nope"),
        lambda: DF.join(OTHER, on="k", validate="1:1"),
        lambda: DF.sort("nope"),
        lambda: DF.sort("k", descending=[True, False]),
        lambda: DF.group_by("nope").len(),
        lambda: DF.group_by("nope").head(),
        lambda: DF.sort(),
        lambda: DF.lazy().sort("nope").collect(),
        lambda: DF.lazy().group_by("nope").len().collect(),
        lambda: DF.group_by("k").map_groups(lambda d: 1 / 0),
    ]
    for call in calls:
        with pytest.raises(Exception) as before:
            call()
        with activate(engine()), pytest.raises(Exception) as after:
            call()
        assert type(after.value) is type(before.value)
        assert str(after.value).split("\n")[0] == str(before.value).split("\n")[0]


def test_generators_as_keys():
    with activate(engine()):
        assert DF.group_by(c for c in ["g"]).len().height == 4
        assert DF.lazy().group_by(c for c in ["g"]).head(1).collect().height == 4
        assert DF.sort(c for c in ["g"]).height == 8
        assert DF.lazy().sort(c for c in ["g"]).collect()["g"].is_sorted()


def test_sorted_flags_are_not_wrong():
    s = DF.with_columns(pl.col("v").set_sorted())
    for strategy in ("reverse", "random"):
        for f in (s, s.lazy()):
            for op in (FRAME_OPS["unique"], FRAME_OPS["sort ties"], FRAME_OPS["join.left"]):
                out = run(lambda: op(f), strategy=strategy)[1]
                for c in out.columns:
                    flags, values = out[c].flags, [x for x in out[c] if x is not None]
                    assert not flags["SORTED_ASC"] or values == sorted(values)
                    assert not flags["SORTED_DESC"] or values == sorted(values, reverse=True)


def test_small_and_odd_frames():
    empties = [DF.clear(), DF.head(1), pl.DataFrame()]
    ops = [n for n in FRAME_OPS if n not in ("unpivot",)]
    for frame in empties[:2]:
        for name in ops:
            for f in (frame, frame.lazy()):
                if name == "map_groups" and frame.height == 0:
                    continue  # an error in polars
                plain, out, _ = run(lambda: FRAME_OPS[name](f))
                assert out.schema == plain.schema and bag(out) == bag(plain), name
    for strategy in ("reverse", "random"):
        assert run(lambda: pl.DataFrame().unique(), strategy=strategy)[1].shape == (0, 0)
        assert run(lambda: pl.LazyFrame().unique(), strategy=strategy)[1].shape == (0, 0)


def test_objects_travel_with_their_row():
    things = [object() for _ in range(4)]
    f = pl.DataFrame({"i": [0, 1, 2, 3], "g": [1, 1, 2, 2], "o": pl.Series(things, dtype=pl.Object)})
    for frame in (f, f.lazy()):
        for op in (lambda: frame.sort("g"), lambda: frame.top_k(4, by="i")):
            try:
                collect(op())
            except Exception:
                continue  # polars cannot do this with objects
            out = run(op)[1]
            assert all(things[i] is o for i, o in zip(out["i"], out["o"]))


def test_lazy_schema_needs_no_execution():
    def boom(df):
        raise AssertionError("executed")

    source = DF.lazy().map_batches(boom, schema=DF.schema)
    with activate(engine(strategy="random")):
        plan = source.unique().group_by("k").agg(pl.col("v").sum()).join(OTHER.lazy(), on="k")
        assert list(plan.collect_schema()) == ["k", "v", "w"]


def test_value_counts_expression_for_every_type():
    frame = random_frame(random.Random(4), 30)
    for f in (frame, frame.lazy()):
        for column in frame.columns:
            plain, out, _ = run(lambda: f.select(pl.col(column).value_counts()))
            assert out.schema == plain.schema and bag(out) == bag(plain)


# -- property style ------------------------------------------------------------------------


def random_frame(rng, n):
    def some(values):
        return [rng.choice([*values, None]) for _ in range(n)]

    return pl.DataFrame({
        "id": list(range(n)),
        "i": pl.Series(some([1, 2, 3]), dtype=pl.Int32),
        "f": pl.Series(some([0.0, -0.0, 1.5, float("nan"), float("inf")]), dtype=pl.Float64),
        "s": pl.Series(some(["", "a", "é", "zz"]), dtype=pl.String),
        "b": pl.Series(some([True, False]), dtype=pl.Boolean),
        "c": pl.Series(some(["x", "y"]), dtype=pl.Categorical),
        "e": pl.Series(some(["x", "y"]), dtype=pl.Enum(["y", "x"])),
        "d": pl.Series(some([dt.date(2020, 1, 1), dt.date(2021, 1, 1)]), dtype=pl.Date),
        "t": pl.Series(some([dt.datetime(2020, 1, 1)]), dtype=pl.Datetime("ms", "UTC")),
        "l": pl.Series(some([[1], [1, 2], []]), dtype=pl.List(pl.Int8)),
        "st": pl.Series(some([{"x": 1}, {"x": 2}]), dtype=pl.Struct({"x": pl.Int64})),
        "n": pl.Series([None] * n, dtype=pl.Null),
        "bin": pl.Series(some([b"", b"a"]), dtype=pl.Binary),
        "a": pl.Series(some([[1, 2], [2, 1]]), dtype=pl.Array(pl.Int64, 2)),
    })


def test_random_frames_stay_legal():
    rng = random.Random(0)
    for round_ in range(120):
        n = rng.choice([0, 1, 2, 3, 7, 20])
        frame = random_frame(rng, n)
        keys = rng.sample(frame.columns[1:], rng.choice([1, 1, 2, 3]))
        down = [rng.random() < 0.5 for _ in keys]
        last = [rng.random() < 0.5 for _ in keys]
        kw = {"strategy": rng.choice(["random", "reverse"]), "seed": round_}
        for f in (frame, frame.lazy()):
            what = (round_, n, keys, down, last, type(f).__name__)

            def check(op, reference=None):
                try:
                    reference = collect((reference or op)())
                except Exception as exc:
                    with activate(engine(**kw)), pytest.raises(type(exc)):
                        collect(op())
                    return None, None
                with activate(engine(**kw)):
                    out = collect(op())
                assert out.schema == reference.schema, what
                assert bag(out) == bag(reference), what
                return reference, out

            ref, out = check(lambda: f.sort(keys, descending=down, nulls_last=last))
            if out is not None:
                stable = frame.sort(keys, descending=down, nulls_last=last, maintain_order=True)
                same = [str(r).replace("-0.0", "0.0") for r in stable.select(keys).rows()]
                assert [str(r).replace("-0.0", "0.0") for r in out.select(keys).rows()] == same, what
            for op in (
                lambda: f.group_by(keys).agg(pl.col("id").sum().alias("sum"), pl.col("id").alias("ids")),
                lambda: f.group_by(keys).head(2),
                lambda: f.unique(keys, keep="first"),
                lambda: f.unique(keys, keep="none"),
                lambda: f.join(f.select(*keys, other="id"), on=keys, how=rng_how),
                lambda: f.select(pl.col(keys[0]).unique()),
                lambda: f.select(pl.col(keys[0]).value_counts()),
            ):
                rng_how = ["inner", "left", "right", "full", "semi", "anti"][round_ % 6]
                check(op)


# -- SQL -----------------------------------------------------------------------------------


@pytest.mark.parametrize("query, unordered", [
    ("SELECT * FROM t", False),
    ("SELECT * FROM t WHERE a > 1 LIMIT 3", False),
    ("SELECT a, count(*) FROM t GROUP BY a", True),
    ("SELECT a, count(*) FROM t GROUP BY a ORDER BY a", False),
    ("select a from t group\n by a -- order by a", True),
    ("SELECT DISTINCT a FROM t;", True),
    ("SELECT count(DISTINCT a) FROM t", False),
    ("SELECT * FROM t JOIN u USING (a)", True),
    ("SELECT * FROM t ASOF JOIN u ON t.a >= u.a", False),
    ("SELECT * FROM t WHERE x = 'JOIN'", False),
    ('SELECT "GROUP" FROM t', False),
    ("SELECT a FROM t UNION SELECT a FROM u", True),
    ("SELECT a FROM t UNION ALL SELECT a FROM u", False),
    ("SELECT DISTINCT a FROM t UNION ALL SELECT a FROM u", False),
    ("SELECT * EXCEPT (a) FROM t", False),
    ("SELECT a FROM t EXCEPT SELECT a FROM u", True),
    ("SELECT * FROM (SELECT a FROM t GROUP BY a ORDER BY a)", False),
    ("SELECT a, sum(b) OVER (ORDER BY a) FROM t JOIN u USING (a)", True),
    ("WITH x AS (SELECT * FROM t ORDER BY a) SELECT a FROM x GROUP BY a", True),
    ("CREATE TABLE z AS SELECT DISTINCT a FROM t", False),
    ("", False),
])
def test_sql_is_unordered(query, unordered):
    assert sql_is_unordered(query) is unordered


def test_sql_entry_points():
    t = DF  # noqa: F841 - pl.sql reads it from this frame
    q = "SELECT g, count(*) AS n FROM {} GROUP BY g"
    calls = [
        lambda: pl.sql(q.format("t"), eager=True),
        lambda: pl.sql(q.format("t")),
        lambda: pl.SQLContext(t=DF).execute(q.format("t"), eager=True),
        lambda: pl.SQLContext(t=DF).execute(q.format("t")),
        lambda: pl.SQLContext.execute_global(q.format("t"), eager=True),
        lambda: DF.sql(q.format("self")),
        lambda: DF.lazy().sql(q.format("self")),
    ]
    for call in calls:
        plain, out, eng = run(call, strategy="random")
        assert out.schema == plain.schema and bag(out) == bag(plain)
        (stats,) = eng.sites.values()
        assert stats.site.kind == "polars.sql" and stats.permuted == 1
        assert stats.detail.startswith("SELECT g") and "ORDER BY" in stats.fix


# -- where it is reported ------------------------------------------------------------------


def test_line_in_a_multi_line_chain():
    eng = engine()
    with activate(eng):
        out = (
            DF.lazy()
            .filter(pl.col("v") > 0)
            .group_by("g")
            .agg(
                pl.col("v").sum(),
                n=pl.len(),
            )
            .join(
                DF.lazy(),
                on="g",
            )
            .collect()
        )
    assert out.height == 8
    lines = {s.site.kind: s.site.source for s in eng.sites.values()}
    # Python 3.10 gives a call with keywords the line on which the whole chain starts.
    join = ".join(" if sys.version_info >= (3, 11) else "DF.lazy()"
    assert lines == {"polars.group_by": '.group_by("g")', "polars.join": join}


def test_fix_names_the_keys():
    eng = engine()
    with activate(eng):
        DF.group_by("g", "k").len()
        DF.join(OTHER, on="k")
    fixes = {s.site.kind: s.fix for s in eng.sites.values()}
    assert fixes["polars.group_by"].endswith('.sort("g", "k")')
    assert fixes["polars.join"].endswith('.sort("k")')


def test_reproducible_across_processes():
    code = (
        "import sys, os; sys.path[:0] = %r\n"
        "import polars as pl\n"
        "from anyorder import *\n"
        "from anyorder._patch import Patcher\n"
        "from anyorder.adapters import polars_\n"
        "polars_.install(Patcher())\n"
        "import helper\n"
        "with activate(Engine(Config(roots=(os.path.dirname(helper.__file__),)), 'shuffle')):\n"
        "    helper.main()\n"
    )
    helper = (
        "import polars as pl\n"
        "def main():\n"
        "    d = pl.DataFrame({'a': [i * 7 % 30 for i in range(90)], 'b': range(90)})\n"
        "    print(d.group_by('a').len().rows())\n"
        "    print(d.lazy().group_by('a').agg('b').collect().rows())\n"
        "    print(d.lazy().unique('a').collect()['a'].to_list())\n"
        "    print(d['a'].unique().to_list(), d['a'].value_counts().rows())\n"
        "    print([k for k, _ in d.group_by('a')])\n"
        "    print(d.select(pl.col('a').value_counts()).rows())\n"
        "    print(d.lazy().join(d.lazy(), on='a').collect().rows())\n"
    )
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        pathlib.Path(tmp, "helper.py").write_text(helper)
        src = str(pathlib.Path(HERE).parent / "src")
        runs = {
            subprocess.run([sys.executable, "-c", code % [src, tmp]], capture_output=True,
                           text=True, check=True).stdout
            for _ in range(3)
        }
    assert len(runs) == 1 and len(runs.pop()) > 100


def test_undo_restores_everything():
    before = pl.DataFrame.unique
    patch = Patcher()
    polars_.install(patch)
    assert pl.DataFrame.unique is not before
    patch.undo()
    assert pl.DataFrame.unique is before


# -- plans are not results ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "read",
    [
        lambda: DF.lazy().group_by("k").agg(pl.len()).explain(),
        lambda: str(DF.lazy().join(DF.lazy(), on="k")),
        lambda: DF.lazy().sort("k").select("v").serialize(),
        lambda: str(pl.col("k").unique()),
        lambda: repr(pl.col("k").sort_by("g")),
        lambda: pl.col("k").unique().meta.eq(pl.col("k").unique()),
        lambda: pl.col("k").unique().meta == pl.col("k").unique(),
    ],
)
def test_reading_a_plan_spoils_the_run(read):
    eng = engine()
    with activate(eng):
        read()
    assert "query plan" in eng.spoiled


@pytest.mark.parametrize(
    "read",
    [
        lambda: DF.lazy().filter(pl.col("k") > 1).explain(),
        lambda: DF.lazy().unique(maintain_order=True).explain(),
        lambda: (DF.unique(), DF.lazy().explain()),
        lambda: DF.lazy().unique().collect(),
        lambda: pytest.importorskip("_pytest._io.saferepr").saferepr(pl.col("k").unique()),
    ],
)
def test_other_runs_are_not_spoiled(read):
    eng = engine()
    with activate(eng):
        read()
    assert eng.spoiled == ""


def test_a_plan_read_while_recording_is_fine():
    eng = engine(mode="record")
    with activate(eng):
        DF.lazy().unique().explain()
    assert eng.spoiled == "" and eng.sites


def test_a_test_that_compares_plans_is_not_blamed(pytester):
    pytester.makepyfile(
        """
        import polars as pl

        def test_plan():
            plan = pl.LazyFrame({"a": [1, 2, 3]}).unique().explain()
            assert "SORT" not in plan and "maintain_order: false" in plan.lower()
        """
    )
    result = pytester.runpytest_subprocess("--anyorder", "-v")
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*query plan*"])
