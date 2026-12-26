import copy
import importlib
import itertools
import pickle
import runpy
import subprocess
import sys
import textwrap
import traceback

import pytest

from anyorder import _rewrite, core
from anyorder._patch import Patcher
from anyorder.adapters import sets
from sets_check_stdlib import differences

ABC = "s = {'a', 'b', 'c', 'd', 'e'}\nnatural = [*map(str, iter(s))]  # anyorder: ignore\n"


@pytest.fixture(autouse=True)
def restore_roots(monkeypatch):
    monkeypatch.setattr(sets, "NUMBERS_TOO", True)  # numbers make short tests
    monkeypatch.setenv("ANYORDER_NUMBER_SETS", "1")
    before = sets._config
    yield
    sets._config = before
    sets._set_pytest_tail()


class Program:
    """Runs source as a user file, rewritten, under an engine."""

    def __init__(self, folder):
        self.folder, self.count = folder, 0

    def __call__(self, source, *, engine=None, mode="shuffle", strategy="reverse", **kw):
        self.count += 1
        path = self.folder / f"prog{self.count}.py"
        path.write_text(textwrap.dedent(source))
        self.path = str(path)
        self.engine = engine or core.Engine(core.Config(roots=(str(self.folder),)), mode, strategy=strategy, **kw)
        code = sets.compile_source(path.read_bytes(), self.path)
        self.vars = {"__name__": "prog", "__file__": self.path}
        with core.activate(self.engine):
            exec(code, self.vars)
        return self.vars

    @property
    def keys(self):
        return [k.replace(self.path + ":", "") for k in self.engine.sites]


@pytest.fixture
def program(tmp_path):
    return Program(tmp_path)


# -- what gets shuffled ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "[x for x in s]",
        "list(s)",
        "tuple(s)",
        "[*s]",
        "(lambda *a: a)(*s)",
        "[x for i, x in enumerate(s)]",
        "[x for x, _ in zip(s, range(9))]",
        "list(map(str, s))",
        "list(filter(None, s))",
        "list(iter(s))",
        "list(x for x in s)",
        "','.join(s).split(',')",
        "SEP.join(s).split(',')",
        "list({x: 1 for x in s})",
        "list(dict.fromkeys(s))",
        "list(collections.OrderedDict.fromkeys(s))",
        "list(collections.deque(s))",
        "list(itertools.chain(s))",
        "list(chain(s))",
        "list(collections.Counter(s))",
        "sorted(s, key=len)",
        "functools.reduce(lambda a, b: a + b, s)",
        "loop(s)",
        "extended(s)",
        "[*delegate(s)]",
        "unpacked(s)",
        "[x for _ in 'a' for x in s]",
        "list(pool.map(str, s))",
        "[*frozenset(s)]",
        "list({x: 0 for x in natural}.keys() & s)",
    ],
)
def test_shuffles(program, expression):
    v = program(
        f"""
import collections, itertools, functools, concurrent.futures
from itertools import chain
SEP = ','
pool = concurrent.futures.ThreadPoolExecutor(1)
def loop(s):
    out = []
    for x in s:
        out.append(x)
    return out
def extended(s):
    out = []
    out.extend(s)
    return out
def delegate(s):
    yield from s
def unpacked(s):
    a, *b = s
    return [a, *b]
{ABC}
got = {expression}
"""
    )
    got = list(v["got"])
    assert sorted(got) == sorted(v["natural"])
    assert got != v["natural"]
    assert len(program.engine.sites) == 1
    (stats,) = program.engine.sites.values()
    assert stats.site.kind == "set.iter" and "s" in stats.site.source and stats.fix


@pytest.mark.parametrize(
    "expression",
    [
        "[x for x in d]",
        "list(d.keys())",
        "list({'a'})",
        "len(s)",
        "sorted(s)",
        "sorted(list(s))",
        "max(s)",
        "any(x == 'a' for x in s)",
        "{x for x in s}",
        "set(s)",
        "{*s}",
        "sorted(x for x in s)",
        "'a' in s",
        "list(Sub('abc'))",
        "', '.join(sorted(s))",
        "[x for x in s]  # anyorder: ignore",
        "list(  # anyorder: ignore\n   s)",
        "(lambda list: list(s))(lambda x: x)",
        "f'{s}'",  # a library may have formatted s too
        "f'{s!r:>50}'",
    ],
)
def test_leaves_alone(program, expression):
    program(f"class Sub(set): pass\nd = dict.fromkeys('abc')\n{ABC}\ngot = {expression}\n")
    assert program.engine.sites == {}


def test_single_target_unpacking_has_no_order(program):
    v = program("(x,) = {1}\n[y] = {2}\n")
    assert (v["x"], v["y"], program.keys) == (1, 2, [])


def test_shadowed_names_get_the_real_set(program):
    v = program(
        """
        seen = []
        def list(x): seen.append(x); return x
        class Path:
            def join(self, x): seen.append(x); return x
            def extend(self, x): seen.append(x); return x
            def pop(self): return 'popped'
        s = {1, 2, 3}
        same = list(s) is s and Path().join(s) is s and Path().extend(s) is s
        popped = Path().pop()
        """
    )
    assert v["same"] and v["popped"] == "popped" and all(type(x) is set for x in v["seen"])


def test_ties_of_a_key_but_not_the_key_order(program):
    v = program("s = {'aa', 'b', 'cc', 'd'}\ngot = sorted(s, key=len)\nbest = min(s, key=len)\n")
    assert [len(x) for x in v["got"]] == [1, 1, 2, 2]
    assert v["best"] == v["got"][0]
    assert "break ties" in next(iter(program.engine.sites.values())).fix


# -- one order per set -----------------------------------------------------------------------


def test_same_set_same_order_until_modified(program):
    v = program(
        """
        s = set(range(20))
        a, b, c = list(s), [x for x in s], tuple(s)
        paired = all(x == y for x, y in zip(s, map(int, s)))
        s.add(99)
        later = [x for x in s if x != 99]
        """,
        strategy="random",
    )
    assert v["a"] == v["b"] == list(v["c"]) != sorted(v["a"]) and v["paired"]
    assert v["later"] != v["a"]


def test_deterministic_per_seed(program):
    source = "got = [list(set(range(i, 30))) for i in range(3)]"
    runs = [program(source, strategy="random", seed=n)["got"] for n in (1, 1, 2)]
    program.count -= 0
    assert [x - 1 for x in runs[0][1]] != runs[0][0][:29]
    # The path is part of the seed, so run the same file twice.
    code = sets.compile_source(source, program.path)
    again = []
    for _ in range(2):
        env = {}
        with core.activate(core.Engine(program.engine.config, "shuffle", seed=5)):
            exec(code, env)
        again.append(env["got"])
    assert again[0] == again[1]


def test_correct_pairing_never_fails_whatever_lines_are_enabled(program):
    source = """
    s = set('abcdefgh')
    keys = list(s)
    values = [x.upper() for x in s]
    ok = all(k.upper() == v for k, v in zip(keys, values)) and len(s) == 8
    """
    program(source, mode="record")
    path, keys = program.path, list(program.engine.sites)
    everything = [f"set.iter@{path}:{n}" for n in (3, 4)]
    assert keys == everything[:1]
    code = sets.compile_source(textwrap.dedent(source), path)
    for n in range(3):
        for only in itertools.combinations(everything, n):
            env = {}
            with core.activate(core.Engine(program.engine.config, "shuffle", only=set(only))):
                exec(code, env)
            assert env["ok"], only


def test_wary_of_libraries_that_read_the_same_set(program):
    v = program(
        """
        import copy, json
        def check(run, s):
            ok = [k == v for k, v in zip(s, run(s))]
            return all(ok)
        def library(s):
            return json.loads(json.dumps(s, default=list)) == list(s)
        def mine(s):
            return helper(s) == list(s)
        def helper(s):
            return [x for x in s]
        s = set('abcdef')
        ok = check(copy.copy, set('abcdef')) if False else check(tuple, s), library(set('abcdef')), mine(set('abcdef'))
        """
    )
    assert v["ok"] == (True, True, True)
    assert program.keys == ["set.iter@11"]


def test_refine_names_the_reader_that_matters(program):
    source = textwrap.dedent(
        """
        s = {'a', 'b', 'c'}
        total = 0
        for x in s:
            total += len(x)
        text = ','.join(s)
        """
    )
    program(source, mode="record")
    path, config = program.path, program.engine.config
    code = sets.compile_source(source, path)
    natural = program.vars["text"]
    (stats,) = program.engine.sites.values()
    assert stats.readers == [f"set.iter@{path}:6"] and stats.detail == "the same set is read again at line 6"

    def fails(only):
        env = {}
        with core.activate(core.Engine(config, "shuffle", strategy="reverse", only=only)):
            exec(code, env)
        return env["text"] != natural

    decider = stats.site.key
    assert fails({decider})
    assert sets.refine([decider], [decider, *stats.readers], fails) == {f"set.iter!@{path}:6"}


# -- pop, text -------------------------------------------------------------------------------


def test_pop(program):
    v = program(
        """
        s = set(range(8)); out = []
        while s:
            out.append(s.pop())
            if out[-1] == 5: s.add(100); s.discard(1)
        stack = [1, 2]; last = stack.pop()
        d = {1: 2}.pop(1)
        try: set().pop()
        except KeyError as e: error = e.args
        """
    )
    assert v["out"] == [7, 6, 5, 4, 3, 2, 0, 100]
    assert (v["last"], v["d"], v["error"]) == (2, 2, ("pop from an empty set",))
    assert program.engine.sites and all(s.site.kind == "set.pop" for s in program.engine.sites.values())


def test_pop_stays_linear(program):
    v = program(
        """
        import time
        def drain(mode):
            s = set(range(50_000)); start = time.perf_counter()
            while s: s.pop()
            return time.perf_counter() - start
        took = drain(0)
        """
    )
    assert v["took"] < 5


def test_text_of_sets_nobody_else_saw(program):
    v = program(
        """
        def check(have, need):
            missing = need - have
            if missing:
                return f"missing {missing}", "%s!" % (missing,), "{}".format(missing), str(missing), repr(need | {1})
        got = check({'x'}, {'x', 'a', 'b'})
        froze = f"{frozenset(('a', 'b')) | {'c'}!r}"
        """
    )
    one = v["got"][3]
    assert v["got"][:3] == (f"missing {one}", f"{one}!", one)
    assert eval(one) == {"a", "b"}
    assert eval(v["got"][4]) == {"x", "a", "b", 1} and v["froze"].startswith("frozenset({")
    assert {s.site.kind for s in program.engine.sites.values()} == {"set.repr"}
    assert all(s.permuted and s.before == s.after[::-1] for s in program.engine.sites.values())


@pytest.mark.parametrize("leak", ["log(missing)", "seen.append(missing)", "return missing, f'{missing}'", "f = lambda: g(missing)"])
def test_text_of_sets_that_escape_is_left_alone(program, leak):
    program(
        f"""
        import logging
        seen = []; log = logging.getLogger('x').debug
        def check(a, b):
            missing = a - b
            text = f"{{missing}}"
            {leak}
        check({{1, 2, 3}}, {{4}})
        """
    )
    assert program.keys == []


# -- semantics -------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["record", "shuffle"])
def test_changing_the_set_while_iterating(program, mode):
    v = program(
        """
        def attempt(change):
            s = set(range(5)); out = []
            it = iter(s)
            try:
                for x in it:
                    out.append(x); change(s, x)
            except RuntimeError as e:
                try: next(it)
                except RuntimeError as again: return str(e), str(again), len(out)
            return sorted(out)
        grows = attempt(lambda s, x: s.add(x + 100))
        last = attempt(lambda s, x: s.discard(x) if len(s) == 5 and False else None)
        def swap(s, x):
            gone = max(s - {x}); s.remove(gone); s.add(gone)
        same = attempt(swap)
        t = set(range(4))
        gen = (x for x in t)
        t.add(77)
        try: late = list(gen)
        except RuntimeError as e: late = str(e)
        """,
        mode=mode,
    )
    assert v["grows"] == ("Set changed size during iteration",) * 2 + (1,)
    assert v["last"] == v["same"] == [0, 1, 2, 3, 4]
    plain = {}
    exec("t = set(range(4))\ngen = (x for x in t)\nt.add(77)\ntry: late = list(gen)\nexcept RuntimeError as e: late = str(e)", plain)
    assert v["late"] == plain["late"] or sorted(v["late"]) == sorted(plain["late"])


def test_items_removed_and_replaced_during_iteration_are_not_given_out(program):
    v = program(
        """
        s = {0, 1, 2, 3}; out = []
        for x in s:
            out.append(x)
            if x == 3: s.remove(0); s.add(50)
        """
    )
    assert v["out"] == [3, 2, 1]


def test_iterator_protocol(program):
    it = program("it = iter({1, 2, 3, 4})\nfirst = next(it)\n")["it"]
    assert it.__length_hint__() == 3 and iter(it) is it
    assert list(copy.copy(it)) == list(pickle.loads(pickle.dumps(it))) == [3, 2, 1]
    assert list(it) == [3, 2, 1] and list(it) == [] and it.__length_hint__() == 0


def test_scopes_and_control_flow(program):
    source = """
        class Base:
            def items(self): return {1, 2, 3}
        class Child(Base):
            names = {'p', 'q'}
            joined = [n for n in names]
            __private = {4, 5}
            def items(self): return sorted([x for x in super().items()] + [x for x in self.__private])
        def gen(s):
            for x in s:
                got = yield x
                if got: return got
        def closure(s):
            return [f() for f in [lambda x=x: (x, len(s)) for x in s]]
        g = gen({7, 8}); first = next(g)
        try: g.send('stop')
        except StopIteration as e: value = e.value
        async def coro(s): return [x async for x in agen(s)]
        async def agen(s):
            for x in s: yield x
        import asyncio
        result = (Child().items(), sorted(Child.joined), len(closure({1, 2})), value, sorted(asyncio.run(coro({1, 2}))))
        def f(x, y=1):
            match x:
                case {'k': [a, *b]} if (n := len(b)): return a, b, n
                case set(): return [*x]
        matched = f({'k': [1, 2]}), sorted(f({3, 4}))
        """
    v = program(source)
    assert v["result"] == ([1, 2, 3, 4, 5], ["p", "q"], 2, "stop", [1, 2])
    assert v["matched"] == ((1, [2], 1), [3, 4])


def test_tracebacks_keep_lines_and_carets(program):
    source = "def f(x):\n    return ' '.join(\n        x\n    )\nf(\n  {1,\n   2})\n"
    with pytest.raises(TypeError) as rewritten:
        program(source, mode="record")
    with pytest.raises(TypeError) as plain:
        exec(compile(source, program.path, "exec"), {})
    mine, real = (
        [(e.lineno, getattr(e, "colno", 0), getattr(e, "end_colno", 0)) for e in traceback.extract_tb(i.tb) if e.filename == program.path]
        for i in (rewritten, plain)
    )
    assert mine == real and str(rewritten.value) == str(plain.value)


def test_line_events_are_the_same(program):
    source = textwrap.dedent(
        """
        def f(s):
            out = [
                x
                for x in s
            ]
            for x in (
                s
            ):
                out.append(
                    x)
            return (out
                .copy()
                .pop())
        f([1, 2]); f({3, 4})
        """
    )

    def events(code):
        seen = []

        def trace(frame, event, arg):
            if frame.f_code.co_filename != "x.py":
                return None
            seen.append((frame.f_code.co_name, event, frame.f_lineno))
            return trace

        before = sys.gettrace()
        sys.settrace(trace)
        try:
            exec(code, {})
        finally:
            sys.settrace(before)
        return seen

    plain, mine = events(compile(source, "x.py", "exec")), events(sets.compile_source(source, "x.py"))
    assert [k for k, _ in itertools.groupby(mine)] == [k for k, _ in itertools.groupby(plain)]


NEW_SYNTAX = {
    (3, 11): "try: pass\nexcept* ValueError as e:\n  for x in e.exceptions: print(*x)\ndef f(*a: *T): list(a)\n",
    (3, 12): "type A[T: list(s)] = list(T)\nclass C[T]:\n  def f[*Ts](self, *a: *Ts) -> set[T]:\n    return [f'{x!r}' for x in self.g(f'{f\"{a}\"}')]\n",
    (3, 14): "def f(s): return t'{s} {list(s)!r:>{len(s)}}', [x for x in s]\n",
}


@pytest.mark.parametrize("version", NEW_SYNTAX)
def test_new_syntax(version):
    if sys.version_info < version:
        pytest.skip(f"needs {version}")
    assert differences(NEW_SYNTAX[version].encode(), "x.py") == (True, [])


def test_annotations_and_docstring_and_future_imports_stay():
    source = b'"""doc"""\nfrom __future__ import annotations\nx: list(s) = list(s)\ndef f(a: tuple(s)) -> list(s): ...\n'
    env = {"s": {1, 2}}
    exec(sets.compile_source(source, "x.py"), env)
    assert env["__doc__"] == "doc" and env["__annotations__"]["x"] == "list(s)"
    assert env["f"].__annotations__ == {"a": "tuple(s)", "return": "list(s)"}


def test_deep_expressions_and_odd_sources_still_compile():
    deep = "x = " + "+".join(["1"] * 3000) + "\nfor y in x if False else (): pass\n"
    try:
        compile(deep, "x.py", "exec")
    except RecursionError:
        pass
    else:
        sets.compile_source(deep, "x.py")
    odd = "# -*- coding: latin-1 -*-\ns = '\xe9\x0c'\r\nt = [x for x in s]\r\n".encode("latin-1")
    env = {}
    exec(sets.compile_source(odd, "x.py"), env)
    assert env["t"] == ["\xe9", "\x0c"]
    with pytest.raises(SyntaxError):
        sets.compile_source("for x in", "x.py")


def test_transform_reports_no_change():
    import ast

    tree = ast.parse("for i in range(3): print(i)\n")
    assert not _rewrite.transform(tree, "") and len(tree.body) == 1


# -- import hooks ----------------------------------------------------------------------------


@pytest.fixture
def hooked(tmp_path, monkeypatch):
    patch = Patcher()
    patched = {}
    monkeypatch.syspath_prepend(str(tmp_path))
    sets.set_roots([str(tmp_path / "app")])
    sets.install(patch)
    names = set(sys.modules)
    yield tmp_path
    patch.undo()
    for name in set(sys.modules) - names:
        if name.split(".")[0] in ("app", "lib_outside"):
            del sys.modules[name]
    patched.clear()


def test_import_hook_rewrites_only_roots_and_keeps_normal_caches_clean(hooked, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    (hooked / "app").mkdir()
    source = "def f(s): return list(s)\n"
    for name in ("app/__init__.py", "app/mod.py", "lib_outside.py"):
        (hooked / name).write_text(source)
    mod, lib = importlib.import_module("app.mod"), importlib.import_module("lib_outside")
    assert "__anyorder__" in vars(mod) and "__anyorder__" not in vars(lib)
    natural = lib.f({"a", "b", "c"})
    s = set(natural)
    with core.activate(core.Engine(core.Config(roots=(str(hooked / "app"),)), "shuffle", strategy="reverse")):
        assert mod.f(s) == lib.f(s)[::-1]
    caches = [p.name for p in (hooked / "app" / "__pycache__").iterdir()]
    assert len(caches) == 2 and all(".anyorder-" in name for name in caches)
    # A second import reads the cache; a changed source does not.
    del sys.modules["app.mod"]
    monkeypatch.setattr(sets, "compile_source", lambda *a: pytest.fail("cache not used"))
    assert importlib.import_module("app.mod").f([1]) == [1]
    monkeypatch.undo()
    monkeypatch.syspath_prepend(str(hooked))
    (hooked / "app/mod.py").write_text("def f(s): return 'changed'\n")
    del sys.modules["app.mod"]
    assert importlib.import_module("app.mod").f([1]) == "changed"


def test_import_hook_syntax_error_and_run_path(hooked):
    (hooked / "app").mkdir()
    (hooked / "app/__init__.py").write_text("")
    (hooked / "app/bad.py").write_text("x = 1\nfor for\n")
    with pytest.raises(SyntaxError) as info:
        importlib.import_module("app.bad")
    assert info.value.lineno == 2
    script = hooked / "app" / "script.py"
    script.write_text("s = {'a', 'b', 'c'}\nout = list(s)\n")
    with core.activate(core.Engine(core.Config(roots=(str(hooked / "app"),)), "shuffle", strategy="reverse")):
        env = runpy.run_path(str(script))
    assert env["out"] == list(env["s"])[::-1]


def test_own_file_access_is_hidden_from_blocking_call_detectors(hooked, monkeypatch):
    import asyncio
    import builtins
    import os

    (hooked / "app").mkdir()
    (hooked / "app/__init__.py").write_text("def f(s): return list(s)\n")
    blocked = []

    def guard(module, name):
        real = getattr(module, name)

        def call(*args, **kwargs):
            if asyncio._get_running_loop() is not None:
                blocked.append((name, args))
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, call)

    async def main():
        for name in ("stat", "getcwd", "replace", "makedirs"):
            guard(os, name)
        guard(builtins, "open")
        app = importlib.import_module("app")
        with core.activate(core.Engine(core.Config(roots=(str(hooked / "app"),)), "shuffle")) as engine:
            app.f({1, 2, 3})
        return list(engine.sites)

    assert asyncio.run(main()) and blocked == []


def test_undo_restores():
    from importlib.machinery import SourceFileLoader

    import _pytest.assertion.rewrite as rewrite

    def state():
        return SourceFileLoader.get_code, rewrite.rewrite_asserts, rewrite.PYC_TAIL, runpy._get_code_from_file

    before, patch = state(), Patcher()
    sets.install(patch)
    assert all(a != b for a, b in zip(state(), before))
    patch.undo()
    assert state() == before


PLUGIN = """
import pytest
from anyorder import core
from anyorder._patch import Patcher
from anyorder.adapters import sets
patch = Patcher()
sets.set_roots([{root!r}])
sets.install(patch)
@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    with core.activate(core.Engine(core.Config(roots=({root!r},)), "shuffle", strategy="reverse")) as engine:
        try:
            return (yield)
        finally:
            for key in engine.sites: print("SITE", key)
"""


def test_pytest_modules_and_conftest(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (tmp_path / "sets_plugin.py").write_text(PLUGIN.format(root=str(root)))
    (root / "conftest.py").write_text(
        "import pytest\n@pytest.fixture\ndef order():\n    return lambda s: ','.join(s)\n"
    )
    (root / "test_it.py").write_text(
        textwrap.dedent(
            """
            def test_join():
                s = {'a', 'b', 'c'}
                assert ','.join(s) == ','.join([x for x in s])

            def test_explains():
                s = {'a', 'b', 'c'}
                n = 3
                assert list(s) == n

            def test_conftest(order):
                order({'a', 'b'})
            """
        )
    )
    command = [sys.executable, "-m", "pytest", "-v", "-s", "-p", "no:anyorder", "-p", "no:cacheprovider"]

    def run(*extra):
        env = {"PYTHONPATH": f"{tmp_path}:{sets.__file__.rsplit('/anyorder/', 1)[0]}", "PATH": ""}
        return subprocess.run([*command, *extra, str(root)], env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout

    for _ in range(2):  # the second run reads pytest's cache
        out = run("-p", "sets_plugin")
        assert "2 passed" in out and "1 failed" in out, out
        assert f"SITE set.iter@{root}/test_it.py:4" in out, out
        assert f"SITE set.iter@{root}/conftest.py:4" in out, out
        assert " = list({" in out and "__anyorder__" not in out, out
    caches = sorted(p.name for p in (root / "__pycache__").iterdir())
    assert len(caches) == 2 and all("-anyorder-" in name and "pytest" in name for name in caches)
    plain = run()
    assert "SITE" not in plain and "2 passed" in plain
    assert len(list((root / "__pycache__").iterdir())) == 4


@pytest.mark.parametrize("seed", range(5))
def test_equal_sets_are_permuted_alike(program, seed):
    """networkx's ISMAGS numbers the parts of a set and of its copy in parallel."""
    source = """
    s = {3, 1, 4, 15, 9, 2, 6}
    natural = [*map(str, iter(s))]  # anyorder: ignore
    a = [x for x in s]
    b = [x for x in s.copy()]
    c = list(frozenset(s))
    other = list({x + 100 for x in s})
    """
    found = program(source, strategy="random", seed=seed)
    assert found["a"] == found["b"] == found["c"] != list(map(int, found["natural"]))
    assert len(found["other"]) == 7


# -- sets that other code reads too ------------------------------------------------------------

COMMON = """
    import functools, itertools, json, operator, types
    from concurrent.futures import ThreadPoolExecutor
    from library import Base

    def make():
        return {"alpha", "beta", "gamma", "delta"}
"""

RIGHT = {
    "two arguments in an assert": """
        s = make()
        assert list(itertools.combinations(s, 2))[0] == tuple(list(s)[:2])
        assert functools.reduce(operator.add, s) == "".join(s)
        assert [*itertools.islice(s, 2)] == list(s)[:2]
        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(str.upper, s)) == [x.upper() for x in s]""",
    "from_iterable": """
        s = make()
        assert list(itertools.chain.from_iterable([s])) == list(s)
        several = [s]
        assert list(s) == list(itertools.chain.from_iterable(several))
        assert list(itertools.chain.from_iterable({frozenset("a")})) == ["a"]""",
    "sets that are not read": """
        s = {1, 2}
        assert next(itertools.repeat({1, 2})) == s
        assert functools.reduce(operator.or_, [{3}], {1, 2}) == {1, 2, 3}""",
    "slice": """
        s, items = make(), []
        items[:] = s
        assert items == list(s)""",
    "container": """
        s = make()
        data = {"tags": s}
        assert json.dumps(data, default=list) == json.dumps({"tags": list(s)})""",
    "attribute read by its owner": """
        class Thing(Base):
            pass
        thing = Thing(make())
        assert thing.dump() == list(thing.tags)""",
    "attribute": """
        thing = types.SimpleNamespace(tags=make())
        assert json.dumps(vars(thing), default=list) == json.dumps({"tags": [t for t in thing.tags]})""",
}


@pytest.mark.parametrize("name", RIGHT)
def test_correct_tests_pass_with_shuffled_sets(pytester, tmp_path_factory, monkeypatch, name):
    library = tmp_path_factory.mktemp("library")
    (library / "library.py").write_text(
        "class Base:\n    def __init__(self, tags): self.tags = tags\n    def dump(self): return list(self.tags)\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(library))
    monkeypatch.setenv("PYTHONHASHSEED", "3")
    pytester.makepyfile(textwrap.dedent(COMMON) + "\ndef test_it():" + RIGHT[name].replace("\n        ", "\n    "))
    pytester.runpytest_subprocess("--anyorder").assert_outcomes(passed=1)


def test_objects_with_methods_of_their_own_are_still_shuffled(pytester):
    pytester.makepyfile(
        """
        class Order:
            def __init__(self):
                self.tags = {"alpha", "beta", "gamma", "delta"}

            def save(self):
                pass

        def test_it():
            order = Order()
            order.save()
            natural = list(order.tags)  # anyorder: ignore
            found = [t for t in order.tags]
            assert found == natural
        """
    )
    pytester.runpytest_subprocess("--anyorder").assert_outcomes(failed=1)


def test_sets_of_numbers_are_left_alone_by_default(program, monkeypatch):
    monkeypatch.setattr(sets, "NUMBERS_TOO", False)
    seen = program("s = {5, 1, 9.5, True}\nsame = list(s) == [x for x in s]\nt = {1, 'a'}\nmixed = list(t)")
    assert seen["same"] and program.keys == ["set.iter@4"]
