import random

import pytest

pd = pytest.importorskip("pandas")

from anyorder import Config, Engine, activate  # noqa: E402
from anyorder._patch import Patcher  # noqa: E402
from anyorder.adapters import pandas_  # noqa: E402

HERE = __file__.rpartition("/")[0]


@pytest.fixture(autouse=True, scope="module")
def patched():
    patch = Patcher()
    pandas_.install(patch)
    yield
    patch.undo()


def engine(mode="shuffle", strategy="reverse", **kw):
    return Engine(Config(roots=(HERE,)), mode=mode, strategy=strategy, **kw)


DF = pd.DataFrame({"k": [2, 1, 2, 1, 3], "v": list("abcde")}, index=[10, 20, 30, 40, 50])


def test_sort_values_moves_ties_only():
    eng = engine()
    with activate(eng):
        out = DF.sort_values("k")
        down = DF.sort_values(["k"], ascending=False)
        series = DF["k"].sort_values()
    assert out["v"].tolist() == ["d", "b", "c", "a", "e"]
    assert out.index.tolist() == [40, 20, 30, 10, 50]
    assert down["v"].tolist() == ["e", "c", "a", "d", "b"]
    assert series.index.tolist() == [40, 20, 30, 10, 50]
    assert {s.site.kind for s in eng.sites.values()} == {"pandas.sort-ties"}
    first = next(iter(eng.sites.values()))
    assert first.before == ["(1, 'b')", "(1, 'd')"] and first.after == ["(1, 'd')", "(1, 'b')"]
    assert 'kind="stable"' in first.fix


@pytest.mark.filterwarnings("ignore:The inplace keyword")
def test_options_still_work():
    with activate(engine()):
        frame = DF.copy()
        assert frame.sort_values("k", inplace=True, ignore_index=True) is None
        assert frame["v"].tolist() == ["d", "b", "c", "a", "e"]
        assert frame.index.tolist() == [0, 1, 2, 3, 4]
        calls = []

        def key(s):
            calls.append(1)
            return s % 2

        out = DF.sort_values("k", key=key)
        assert out["v"].tolist() == ["c", "a", "e", "d", "b"] and len(calls) == 1
        named = DF.rename_axis("idx").set_index("k", append=True).sort_values("k")
        assert named["v"].tolist() == ["d", "b", "c", "a", "e"]


def test_sort_index_and_argsort():
    dup = DF.set_index("k")
    with activate(engine()):
        assert dup.sort_index()["v"].tolist() == ["d", "b", "c", "a", "e"]
        assert dup["v"].sort_index(ascending=False).tolist() == ["e", "c", "a", "d", "b"]
        out = DF["k"].argsort()
    assert out.tolist() == [3, 1, 2, 0, 4] and out.index.equals(DF.index)
    assert out.dtype == DF["k"].argsort().dtype


@pytest.mark.filterwarnings("error")
def test_no_new_warnings():
    with activate(engine()):
        DF.sort_values("k"), DF["k"].sort_values(), DF.sort_index(), DF["k"].argsort()


def test_same_input_same_order():
    # Documented: "The sort order is deterministic for a given input."
    with activate(engine(strategy="random", seed=3)):
        a = DF.sort_values("k")
        b = DF.sort_values("k")
        c = DF.copy().sort_values(by="k")
    assert a.equals(b) and a.equals(c)


@pytest.mark.parametrize("op", [
    lambda: DF.sort_values("k", kind="stable"),
    lambda: DF.sort_values("k", kind="mergesort"),
    lambda: DF.sort_values(["k", "v"]),
    lambda: DF.sort_values("v"),
    lambda: DF.sort_index(),
    lambda: DF["k"].argsort(kind="stable"),
    lambda: DF.set_index(["k", "v"]).sort_index(level="k"),
    lambda: DF.groupby("k").sum(),
    lambda: DF.groupby("k", sort=False).head(1),
    lambda: DF.merge(DF, on="k", how="outer"),
    lambda: DF.drop_duplicates("k"),
    lambda: DF["k"].value_counts(),
    lambda: DF["k"].nlargest(3),
    lambda: DF.nsmallest(3, "k"),
    lambda: DF["k"].mode(),
    lambda: DF["k"].drop_duplicates(),
    lambda: DF.T.sort_values("v", axis=1),
    lambda: pd.Series([None, 1.0, None]).sort_values(),
])
def test_promised_or_unclear_order_is_kept(op):
    plain = op()
    eng = engine()
    with activate(eng):
        out = op()
    assert out.equals(plain) and out.index.equals(plain.index)
    assert not eng.sites


def test_record_mode_and_exceptions():
    eng = engine("record")
    with activate(eng):
        assert DF.sort_values("k").equals(DF.sort_values("k", kind="stable"))
        for bad in (lambda: DF.sort_values("nope"), lambda: DF.sort_values(),
                    lambda: pd.Series([1, "a", 1]).sort_values()):
            with pytest.raises((KeyError, TypeError)):
                bad()
    (stats,) = eng.sites.values()
    assert stats.events == 1 and stats.permuted == 0


def test_random_frames_stay_legal():
    rng = random.Random(1)
    pools = [
        [1, 2, 3], [0.0, -0.0, 1.5, None], ["a", "b", None], [True, False],
        [pd.Timestamp("2020-01-01", tz="UTC"), pd.Timestamp("2021-01-01", tz="UTC"), pd.NaT],
    ]
    for round_ in range(300):
        n = rng.choice([0, 1, 2, 5, 40])
        pool = rng.choice(pools)
        frame = pd.DataFrame({"k": [rng.choice(pool) for _ in range(n)], "id": range(n)})
        if rng.random() < 0.3:
            frame["k"] = frame["k"].astype("category")
        kw = {"ascending": rng.random() < 0.5, "na_position": rng.choice(["first", "last"])}
        op = rng.choice([
            lambda f, **k: f.sort_values("k", **k),
            lambda f, **k: f.set_index("k").sort_index(**k).reset_index(),
        ])
        ref = op(frame, kind="stable", **kw)
        eng = engine(strategy=rng.choice(["random", "reverse"]), seed=round_)
        with activate(eng):
            out = op(frame, **kw)
        assert out.dtypes.equals(ref.dtypes)
        assert out["k"].astype(object).fillna("NA").tolist() == ref["k"].astype(object).fillna("NA").tolist()
        assert sorted(out["id"]) == list(range(n))
        keys = dict(zip(frame["id"], frame["k"].astype(object).fillna("NA")))
        assert [keys[i] for i in out["id"]] == [keys[i] for i in ref["id"]]
        assert bool(eng.sites) == (not out["id"].equals(ref["id"]))
