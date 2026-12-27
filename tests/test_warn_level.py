import sys
import warnings

import pytest

from anyorder import Config, Engine, activate
from anyorder._patch import Patcher
from anyorder.adapters import duckdb_, warn_level

HERE = __file__.rpartition("/")[0]


@pytest.fixture(autouse=True)
def patched():
    patch = Patcher()
    warn_level.install(patch)
    duckdb_.install(patch)
    yield
    patch.undo()


def through_anyorder(func):
    """func behind one frame that belongs to Anyorder, like a method that an adapter wrapped."""
    scope = {"func": func}
    exec(compile("def wrapper(*a, **k): return func(*a, **k)", warn_level.__file__, "exec"), scope)
    return scope["wrapper"]


def caught(func, *args):
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        func(*args)
    # Objects left by other tests may be collected right now and warn that they were not closed.
    return [(w.filename, w.lineno) for w in seen if not issubclass(w.category, ResourceWarning)]


def deprecated(level, **kw):
    warnings.warn("old", DeprecationWarning, stacklevel=level, **kw)


def line_of(func, offset=1):
    return func.__code__.co_firstlineno + offset


@pytest.mark.parametrize("level", [-1, 0, 1, 2, 3, 4, 99])
def test_same_place_as_the_plain_warn(level):
    def outer(call):
        call(level)

    def program(call):
        outer(call)

    plain = warnings.warn.__wrapped__
    patched, warnings.warn = warnings.warn, plain
    try:
        want = caught(program, deprecated)
    finally:
        warnings.warn = patched
    assert caught(program, deprecated) == want
    assert caught(program, through_anyorder(deprecated)) == want
    assert caught(program, through_anyorder(through_anyorder(deprecated))) == want


def test_a_level_counted_by_the_library():
    def library():
        # Like polars and duckdb: the first frame that is not the library's own.
        warnings.warn("old", DeprecationWarning, stacklevel=2)

    def program(call):
        call()

    assert caught(program, through_anyorder(library)) == [(__file__, line_of(program))]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="skip_file_prefixes is new in 3.12")
@pytest.mark.parametrize("level", [1, 2, 3])
@pytest.mark.parametrize("prefix", ["/nowhere/", "/lib/"])
def test_skip_file_prefixes(level, prefix):
    scope = {"warnings": warnings}
    code = "def inner():\n warnings.warn('old', stacklevel=LEVEL, skip_file_prefixes=(PREFIX,))\ndef lib(): inner()"
    exec(compile(code.replace("LEVEL", str(level)).replace("PREFIX", repr(prefix)), "/lib/x.py", "exec"), scope)

    def program(call):
        call()

    def main(call):
        program(call)

    patched, warnings.warn = warnings.warn, warnings.warn.__wrapped__
    try:
        want = caught(main, scope["lib"])
    finally:
        warnings.warn = patched
    assert caught(main, scope["lib"]) == want
    assert caught(main, through_anyorder(scope["lib"])) == want


def test_duckdb_blames_its_caller():
    duckdb = pytest.importorskip("duckdb", minversion="2.0", reason="DuckDB 1 warns from C, which we cannot adjust")
    relation = duckdb.sql("select 1 as a")

    def program():
        relation.fetch_arrow_table()

    with activate(Engine(Config(roots=(HERE,)), mode="shuffle")):
        places = caught(program)
    assert set(places) <= {(__file__, line_of(program))}
