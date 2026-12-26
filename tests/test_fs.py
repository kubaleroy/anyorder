import contextlib
import gc
import glob
import itertools
import os
import pathlib
import pickle
import random
import shutil
import sys
import tempfile
import warnings
import zipfile

import pytest

from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import fs

HERE = os.path.dirname(os.path.abspath(__file__))
NAMES = [f"{c}.txt" for c in "abcdefgh"]


@pytest.fixture(autouse=True)
def installed():
    patch = Patcher()
    fs.install(patch)
    yield
    patch.undo()


@pytest.fixture
def tree(tmp_path):
    """root/{a..h}.txt and root/{d1,d2,d3}/{a..h}.txt"""
    for directory in (tmp_path, *(tmp_path / d for d in ("d1", "d2", "d3"))):
        directory.mkdir(exist_ok=True)
        for name in NAMES:
            (directory / name).write_text(name)
    return tmp_path


@contextlib.contextmanager
def engine(**kw):
    kw.setdefault("mode", "shuffle")
    kw.setdefault("strategy", "reverse")
    with core.activate(core.Engine(core.Config(roots=(HERE,)), **kw)) as e:
        yield e


def kinds(e):
    return {s.site.kind for s in e.sites.values()}


def names(paths):
    return [os.path.basename(os.fspath(p)) for p in paths]


CALLS = {
    "listdir": ("fs.listdir", lambda p: os.listdir(p)),
    "listdir-bytes": ("fs.listdir", lambda p: os.listdir(os.fsencode(p))),
    "scandir": ("fs.scandir", lambda p: [x.name for x in os.scandir(p)]),
    "iterdir": ("fs.iterdir", lambda p: [str(x) for x in p.iterdir()]),
    "glob": ("fs.glob", lambda p: glob.glob(f"{p}/*.txt")),
    "glob-root-dir": ("fs.glob", lambda p: glob.glob("*.txt", root_dir=p)),
    "glob-recursive": ("fs.glob", lambda p: glob.glob(f"{p}/**", recursive=True)),
    "iglob": ("fs.iglob", lambda p: list(glob.iglob(f"{p}/*.txt"))),
    "path-glob": ("fs.glob", lambda p: [str(x) for x in p.glob("*.txt")]),
    "path-glob-recursive": ("fs.glob", lambda p: [str(x) for x in p.glob("**/*.txt")]),
    "path-rglob": ("fs.rglob", lambda p: [str(x) for x in p.rglob("*.txt")]),
    "walk": ("fs.walk", lambda p: [n for _, _, files in os.walk(p) for n in files]),
}
if hasattr(os, "fwalk"):
    CALLS["fwalk"] = "fs.fwalk", lambda p: [n for _, _, files, _ in os.fwalk(p) for n in files]
if sys.version_info >= (3, 12):
    CALLS["path-walk"] = "fs.walk", lambda p: [n for _, _, files in p.walk() for n in files]


@pytest.mark.parametrize("call", CALLS)
def test_shuffles_and_names_the_call(tree, call):
    kind, func = CALLS[call]
    plain = func(tree)
    with engine() as e:
        shuffled = func(tree)
    assert shuffled != plain
    assert sorted(shuffled) == sorted(plain)
    assert kinds(e) == {kind}
    (stats,) = e.sites.values()
    assert stats.permuted and stats.before != stats.after
    assert "sort" in stats.fix
    assert func(tree) == plain


@pytest.mark.parametrize("call", CALLS)
def test_record_mode_changes_nothing_but_sees_the_site(tree, call):
    kind, func = CALLS[call]
    plain = func(tree)
    with engine(mode="record") as e:
        assert func(tree) == plain
    assert kinds(e) == {kind}


@pytest.mark.parametrize("call", CALLS)
def test_one_shuffle_per_listing(tree, call):
    """Reversing twice would restore the original order; so would nested patches."""
    _, func = CALLS[call]
    recursive = "recursive" in call or "rglob" in call or "walk" in call
    with engine() as e:
        func(tree)
    (stats,) = e.sites.values()
    if call in ("path-glob-recursive", "path-rglob"):
        assert stats.events in (4, 8)  # pathlib itself lists each directory once or twice
    else:
        assert stats.events == (4 if recursive else 1)


@pytest.mark.skipif(os.listdir not in os.supports_fd, reason="needs fd listings")
def test_file_descriptors(tree):
    fd = os.open(tree, os.O_RDONLY)
    try:
        with engine(strategy="random"):
            by_path = os.listdir(tree)
            assert os.listdir(fd) == by_path
            with os.scandir(fd) as it:
                assert [x.name for x in it] == by_path
            assert glob.glob("*", dir_fd=fd) == by_path
    finally:
        os.close(fd)


def test_default_path(tree, monkeypatch):
    monkeypatch.chdir(tree)
    with engine(strategy="random"):
        assert os.listdir() == os.listdir(".") == os.listdir(tree)
        assert [x.name for x in os.scandir()] == os.listdir(path=".")


def test_all_ways_to_list_an_unchanged_directory_agree(tree):
    for seed in range(5):
        with engine(strategy="random", seed=seed):
            first = os.listdir(tree)
            assert os.listdir(tree) == first
            assert names(tree.iterdir()) == first
            assert [os.fsdecode(n) for n in os.listdir(os.fsencode(tree))] == first
            texts = [n for n in first if n.endswith(".txt")]
            assert names(glob.glob(f"{tree}/*.txt")) == texts
            assert names(tree.glob("*.txt")) == texts
            assert next(os.walk(tree))[2] == texts
            assert [p.name for p in tree.rglob("*.txt") if p.parent == tree] == texts


def test_directories_with_equal_content_differ(tree):
    pairs = set()
    for seed in range(5):
        with engine(strategy="random", seed=seed):
            pairs.add(os.listdir(tree / "d1") == os.listdir(tree / "d2"))
    assert False in pairs


def test_same_seed_same_order_in_another_directory(tmp_path):
    results = []
    for root in (tmp_path / "run1", tmp_path / "run2"):
        for d in ("x", "y"):
            (root / d).mkdir(parents=True)
            for name in NAMES:
                (root / d / name).touch()
        with core.paused():
            raw = [os.listdir(root / d) for d in ("x", "y")]
        with engine(strategy="random", seed=3):
            got = [os.listdir(root / d) for d in ("x", "y")]
        results.append([[r.index(n) for n in g] for r, g in zip(raw, got)])
    assert results[0] == results[1]


def test_walk_keeps_its_structure(tree):
    with engine():
        tops = [top for top, _, _ in os.walk(tree)]
        bottom_up = [top for top, _, _ in os.walk(tree, topdown=False)]
    assert tops[0] == bottom_up[-1] == str(tree)
    with engine():
        visited = [names([top])[0] for top, dirs, _ in os.walk(tree)][1:]
        with os.scandir(tree) as it:
            assert visited == [x.name for x in it if x.is_dir()]


def test_editing_dirs_steers_the_walk(tree):
    with engine():
        seen = []
        for top, dirs, files in os.walk(tree):
            seen.append(top)
            if top == str(tree):
                dirs[:] = ["d2", "d1"]
        assert names(seen)[1:] == ["d2", "d1"]


def test_recursive_glob_keeps_directories_together(tree):
    with engine(strategy="random"):
        parents = [os.path.dirname(p) for p in glob.glob(f"{tree}/*/*.txt")]
        rparents = [p.parent for p in tree.glob("*/*.txt")]
    assert len(list(itertools.groupby(parents))) == 3
    assert len(list(itertools.groupby(rparents))) == 3


def test_scandir_entries_work_after_close(tree):
    with engine():
        with os.scandir(tree) as it:
            entries = list(it)
            assert next(it, None) is None
    assert all(x.is_file() or x.is_dir() for x in entries)
    assert all(x.stat() and x.path == os.path.join(tree, x.name) for x in entries)


def test_scandir_close_ends_the_iteration(tree):
    with engine():
        it = os.scandir(tree)
        next(it)
        it.close()
        it.close()
        assert list(it) == []


@pytest.mark.parametrize("started", [False, True])
def test_unclosed_scandir_warns_once(tree, started):
    def leave_open():
        it = os.scandir(tree)
        if started:
            next(it)

    for active in (contextlib.nullcontext(), engine()):
        with active, warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            leave_open()
            gc.collect()
        assert [w.category for w in caught] == [ResourceWarning]
        assert "unclosed scandir iterator" in str(caught[0].message)


def test_exhausted_scandir_does_not_warn(tree):
    with engine(), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        list(os.scandir(tree))
        with os.scandir(tree) as it:
            next(it)
        gc.collect()
    assert not caught


def test_exceptions(tree):
    for func in (os.listdir, os.scandir):
        with engine(), pytest.raises(FileNotFoundError) as info:
            func(tree / "missing")
        assert info.value.filename == str(tree / "missing")
        with engine(), pytest.raises(NotADirectoryError):
            func(tree / "a.txt")
        with engine(), pytest.raises(TypeError):
            func(1.5)


def test_long_listings_are_left_alone(tree):
    plain = os.listdir(tree)
    config = core.Config(roots=(HERE,), max_items=len(plain) - 1)
    with core.activate(core.Engine(config, "shuffle", strategy="reverse")):
        assert os.listdir(tree) == plain
        assert [x.name for x in os.scandir(tree)] == plain
        assert names(tree.iterdir()) == plain


def test_standard_library_internals_are_left_alone(tree, tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    order = []
    with engine() as e:
        shutil.copytree(tree, out / "copy", ignore=lambda d, n: order.append(list(n)) or ())
        shutil.make_archive(str(out / "zip"), "zip", tree)
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(3):
                pathlib.Path(tmp, str(i)).touch()
        shutil.rmtree(out / "copy")
        with zipfile.ZipFile(out / "zip.zip") as z:
            archive = z.namelist()
        assert [p.name for p in zipfile.Path(out / "zip.zip").iterdir()]
    assert not e.sites
    assert not (out / "copy").exists()
    assert order[0] == os.listdir(tree)
    shutil.make_archive(str(out / "zip2"), "zip", tree)
    assert zipfile.ZipFile(out / "zip2.zip").namelist() == archive


def test_ignore_comment(tree):
    plain = os.listdir(tree)
    with engine() as e:
        assert os.listdir(tree) == plain  # anyorder: ignore
        assert sorted(os.listdir(tree)) == sorted(plain)
    assert len(e.sites) == 1


def test_only_and_random_state(tree):
    plain = os.listdir(tree)
    state = random.getstate()
    with engine(only=set()) as e:
        assert os.listdir(tree) == plain
    assert len(e.sites) == 1
    with engine(strategy="random"):
        assert os.listdir(tree) != plain
    assert random.getstate() == state


def test_functions_stay_inconspicuous(tree):
    assert os.listdir in os.supports_fd or sys.platform == "win32"
    assert {os.scandir} <= os.supports_fd or sys.platform == "win32"
    assert os.listdir.__name__ == "listdir"
    assert pickle.loads(pickle.dumps(os.listdir)) is os.listdir

    class Lister:
        scandir = os.scandir

    with engine():
        assert list(Lister().scandir(tree))


def test_undo():
    patch = Patcher()
    before = os.listdir, os.scandir
    fs.install(patch)
    patch.undo()
    assert (os.listdir, os.scandir) == before
