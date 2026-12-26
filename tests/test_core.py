from anyorder import core
from anyorder.search import minimize


def engine(**kw):
    return core.Engine(core.Config(roots=(__file__.rsplit("/", 1)[0],)), **kw)


def test_record_changes_nothing_and_notes_the_line():
    e = engine()
    assert e.order("x.y", [1, 2, 3]) is None
    (stats,) = e.sites.values()
    assert stats.site.source.startswith("assert e.order(")
    assert (stats.events, stats.permuted, stats.max_items) == (1, 0, 3)


def test_shuffle_is_deterministic_and_never_identity():
    def run(seed):
        e = engine(mode="shuffle", seed=seed)
        return [e.order("x", "ab") for _ in range(5)] + [e.order("x", range(9)) for _ in range(5)]

    assert run(1) == run(1) != run(2)
    assert all(sorted(p) == list(range(len(p))) != p for p in run(3))


def test_reverse_and_ties():
    e = engine(mode="shuffle", strategy="reverse")
    assert e.order("x", "abcd") == [3, 2, 1, 0]
    assert e.order("x", "abcd", ties=[1, 1, 2, 2]) == [1, 0, 3, 2]
    assert e.order("x", "abcd", ties=[1, 2, 3, 4]) is None


def test_only_ignore_comment_and_kinds():
    e = engine(mode="shuffle", only=set())
    assert e.order("x", "ab") is None
    e = engine(mode="shuffle")
    assert e.order("x", "ab") is None  # anyorder: ignore
    e.config.ignore_kinds = ("fs",)
    assert e.order("fs.listdir", "ab") is None and e.order("fsx", "ab")


def test_paused():
    with core.activate(engine()) as e:
        assert core.current() is e
        with core.paused():
            assert core.current() is None
    assert core.current() is None


def test_minimize_single_and_pair():
    keys = [str(i) for i in range(20)]
    assert minimize(keys, lambda s: "13" in s) == (["13"], True)
    assert minimize(keys, lambda s: {"3", "17"} <= s, budget=200) == (["3", "17"], True)


def test_minimize_keeps_sites_of_one_source_together():
    salts = {"2": ["d"], "7": ["d"]}

    def pairing(s):  # 2 and 7 on alone disagree, which real life never shows; 4 is the bug
        return "4" in s or ("2" in s) != ("7" in s)

    assert minimize([str(i) for i in range(9)], pairing, salts=salts) == (["4"], True)
    assert minimize(["2", "7"], lambda s: "7" in s, salts=salts) == (["7"], True)


def test_own_file_access_is_hidden_from_blocking_call_detectors(monkeypatch):
    import asyncio
    import os

    real = os.path.abspath

    def guarded(path):
        assert asyncio._get_running_loop() is None, "blocking call in the event loop"
        return real(path)

    async def main():
        monkeypatch.setattr(os.path, "abspath", guarded)
        assert e.order("x", "ab")
        assert asyncio.get_running_loop()

    e = engine(mode="shuffle")
    asyncio.run(main())


def test_every_query_of_a_line_is_listed():
    e = engine(mode="shuffle")
    for sql in ("SELECT 1", "SELECT 2", "SELECT 1", "SELECT 2"):
        e.order("sql.no-order-by", "ab", detail=sql)
    (stats,) = e.sites.values()
    assert (stats.detail, stats.to_dict()["also"]) == ("SELECT 1", ["SELECT 2"])
