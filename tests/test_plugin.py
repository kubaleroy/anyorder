from __future__ import annotations

import json
import shlex
import sys
import textwrap

import pytest

from anyorder.runner import Outcome, Plan, carried_args, decode_token, encode_token, investigate, make_plans

pytest_plugins = "pytester"

# A source of unspecified order that needs no adapter. It logs each run, so tests can count them.
SOURCE = """
    from anyorder import core

    def source(items):
        engine = core.current()
        return list(items) if engine is None else engine.apply("fake.source", items, fix="sort it")

    def note(name):
        with open("log.txt", "a") as f:
            f.write(name + "\\n")
"""


@pytest.fixture
def project(pytester, tmp_path_factory, monkeypatch) -> pytest.Pytester:
    library = tmp_path_factory.mktemp("library")  # outside the project, so not user code
    (library / "source.py").write_text(textwrap.dedent(SOURCE))
    monkeypatch.setenv("PYTHONPATH", str(library))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:randomly")
    return pytester


def log(project: pytest.Pytester) -> list[str]:
    path = project.path / "log.txt"
    return path.read_text().split() if path.exists() else []


def run(project: pytest.Pytester, *args: str) -> pytest.RunResult:
    return project.runpytest_subprocess("--anyorder", *args)


def results(project: pytest.Pytester, *args: str) -> tuple[pytest.RunResult, dict]:
    result = run(project, "--anyorder-json=out.json", *args)
    return result, json.loads((project.path / "out.json").read_text())


BAD = """
    from source import source

    def test_bad():
        rows = source(["a", "b", "c"])
        assert rows[0] == "a"
"""


# -- basics --------------------------------------------------------------------------------


def test_off_by_default(project):
    project.makepyfile(test_a=BAD)
    result = project.runpytest_subprocess()
    result.assert_outcomes(passed=1)
    result.stdout.no_fnmatch_line("*anyorder:*")


def test_off_means_nothing_is_imported_or_patched(project):
    project.makepyfile(
        """
        import builtins, os, sys

        def test_it():
            loaded = {m for m in sys.modules if m.startswith("anyorder")}
            assert loaded == {"anyorder", "anyorder.pytest_plugin"}
            assert type(os.listdir) is type(len)
            assert not hasattr(builtins, "__anyorder__")
        """
    )
    project.runpytest_subprocess().assert_outcomes(passed=1)


def test_names_the_line(project):
    project.makepyfile(test_a=BAD)
    result, data = results(project)
    result.assert_outcomes(failed=1)
    assert result.ret == 1
    result.stdout.fnmatch_lines(
        [
            "test_a.py:4 in test_bad",
            '*rows = source([[]"a", "b", "c"])',
            "Source *[[]fake.source]",
            "Before *'a', 'b', 'c'*",
            "After *'c', 'b', 'a'*",
            "Fix *sort it",
            "Reproduce *pytest test_a.py::test_bad*",
            "*assert rows[[]0] == \"a\"",
            "FAILED test_a.py::test_bad - depends on unspecified order at test_a.py:4*",
        ]
    )
    result.stdout.fnmatch_lines(["anyorder: 1 test checked with shuffled orders, 1 order-dependent"])
    (finding,) = data["findings"]
    assert finding["target"] == "test_a.py::test_bad"
    assert [c["line"] for c in finding["culprits"]] == [4]
    assert finding["error"].startswith("AssertionError")
    assert finding["confirmed"]
    assert finding["repro"] == "pytest test_a.py::test_bad --anyorder-replay=reverse:0:test:fake.source@test_a.py:4"
    assert data["checked"] == 1 and data["untouched"] == 0


def test_the_repro_command_works(project):
    project.mkdir("sub dir")
    project.makepyfile(**{"sub dir/test_a": BAD.replace("test_bad():", "test_bad(x):").replace(
        "def test", "import pytest\n    @pytest.mark.parametrize('x', ['p q', 'r'])\n    def test")})
    _, data = results(project)
    assert len(data["findings"]) == 2
    command = shlex.split(data["findings"][0]["repro"])
    assert command[0] == "pytest"
    result = project.runpytest_subprocess(*command[1:])
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*anyorder: shuffled in this run*", "*test_a.py:6 in test_bad*"])


def test_replay_reports_a_fix_and_moved_code(project):
    path = project.makepyfile(test_a=BAD)
    _, data = results(project)
    args = shlex.split(data["findings"][0]["repro"])[1:]
    path.write_text(path.read_text().replace('rows[0] == "a"', '"a" in rows'))
    result = project.runpytest_subprocess(*args)
    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["anyorder: passed with the shuffled order"])
    path.write_text("# moved\n" + path.read_text())
    result = project.runpytest_subprocess(*args)
    result.stdout.fnmatch_lines(["anyorder: nothing to shuffle at test_a.py:4*has the code changed*"])


def test_bad_token_is_a_usage_error(project):
    result = project.runpytest_subprocess("--anyorder-replay=nonsense")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*not a replay token*"])


def test_untouched_tests_run_once_and_good_tests_pass(project):
    project.makepyfile(
        test_a="""
        from source import source, note
        def test_plain():
            note("plain")
        def test_good():
            note("good")
            assert sorted(source([3, 1, 2])) == [1, 2, 3]
        def test_two_items():
            note("two")
            assert set(source([1, 2])) == {1, 2}
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=3)
    assert log(project) == ["plain"] + ["good"] * 4 + ["two"] * 2
    assert (data["checked"], data["untouched"], data["skipped"]) == (2, 1, {})
    result.stdout.fnmatch_lines(["anyorder: 2 tests checked*none order-dependent, 1 with nothing to shuffle"])


def test_rounds_and_seed(project):
    project.makepyfile(
        test_a="""
        from source import source, note
        def test_reversal_is_fine():
            note("run")
            assert source([1, 2, 3])[1] == 2
        """
    )
    run(project, "--anyorder-rounds=1").assert_outcomes(passed=1)
    assert len(log(project)) == 2
    result, data = results(project, "--anyorder-rounds=6", "--anyorder-seed=5")
    result.assert_outcomes(failed=1)
    assert data["findings"][0]["strategy"] == "random"
    assert data["findings"][0]["seed"] > 5
    replay = shlex.split(data["findings"][0]["repro"])[1:]
    project.runpytest_subprocess(*replay).assert_outcomes(failed=1)


def test_only_the_guilty_lines_are_blamed(project):
    project.makepyfile(
        test_a="""
        from source import source
        def test_it():
            one = source([1, 2, 3])
            two = source([1, 2, 3])
            three = source([1, 2, 3])
            assert sorted(one) == [1, 2, 3]
            assert not (two[0] == 3 and three[0] == 3)
            assert sorted(source("abc")) == ["a", "b", "c"]
        """
    )
    _, data = results(project)
    assert sorted(c["line"] for c in data["findings"][0]["culprits"]) == [4, 5]


def test_site_met_only_when_shuffled(project):
    project.makepyfile(
        test_a="""
        from source import source
        def test_other():
            if source([1, 2, 3])[0] == 3:
                assert source([1, 2, 3])[0] == 1
        """
    )
    _, data = results(project)
    found = {f["target"]: sorted(c["line"] for c in f["culprits"]) for f in data["findings"]}
    assert found == {"test_a.py::test_other": [3, 4]}


# -- options -------------------------------------------------------------------------------


def test_warn_mode(project):
    project.makepyfile(test_a=BAD)
    result = run(project, "--anyorder-mode=warn")
    result.assert_outcomes(passed=1)
    assert result.ret == 0
    result.stdout.fnmatch_lines(["test_a.py:4 in test_bad*", "*breaks: test_a.py::test_bad", "*reproduce: pytest *"])


def test_ini_options(project):
    project.makepyfile(test_a=BAD, test_b=BAD)
    project.makeini(
        """
        [pytest]
        anyorder = true
        anyorder_mode = warn
        anyorder_rounds = 1
        anyorder_ignore_files =
            test_b.py
        anyorder_json = build/out.json
        """
    )
    result = project.runpytest_subprocess()
    result.assert_outcomes(passed=2)
    data = json.loads((project.path / "build/out.json").read_text())
    assert [f["target"] for f in data["findings"]] == ["test_a.py::test_bad"]
    result = project.runpytest_subprocess("--no-anyorder")
    result.stdout.no_fnmatch_line("*anyorder*checked*")


def test_bad_mode_in_ini(project):
    project.makeini("[pytest]\nanyorder = true\nanyorder_mode = shout")
    assert project.runpytest_subprocess().ret == pytest.ExitCode.USAGE_ERROR


@pytest.mark.parametrize("args", [["--anyorder-ignore=fake"], ["--anyorder-ignore", "x", "--anyorder-ignore", "fake.source"]])
def test_ignore_kind(project, args):
    project.makepyfile(test_a=BAD)
    run(project, *args).assert_outcomes(passed=1)


def test_markers(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        @pytest.mark.anyorder(False)
        class TestOff:
            def test_off(self):
                note("off")
                assert source([1, 2])[0] == 1

            @pytest.mark.anyorder(True)
            def test_on(self):
                assert source([1, 2])[0] == 1

        @pytest.mark.anyorder(ignore=["fake"])
        def test_ignored():
            note("ignored")
            assert source([1, 2])[0] == 1
        """
    )
    result = run(project, "--strict-markers")
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(["FAILED test_a.py::TestOff::test_on*"])
    assert log(project) == ["off", "ignored"]


# -- fixtures ------------------------------------------------------------------------------


def test_function_fixtures_are_fresh_and_wider_ones_live_on(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        @pytest.fixture(scope="session")
        def s():
            note("s+")
            yield
            note("s-")

        @pytest.fixture(scope="module")
        def m(s):
            note("m+")
            yield []
            note("m-")

        @pytest.fixture
        def f(m, tmp_path):
            note("f+")
            yield tmp_path
            note("f-")

        def test_one(f, m):
            assert list(f.iterdir()) == []
            (f / "x").touch()
            source([1, 2])

        def test_two(m):
            note("two")
        """
    )
    run(project).assert_outcomes(passed=2)
    assert log(project) == ["s+", "m+", "f+", "f-", "f+", "f-", "two", "m-", "s-"]


def test_shared_teardown_happens_once_and_its_error_is_reported(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        @pytest.fixture(scope="module")
        def m():
            yield
            note("m-")
            print("tearing down m")
            raise RuntimeError("module boom")

        @pytest.fixture(scope="session")
        def s():
            yield
            note("s-")
            raise RuntimeError("session boom")

        def test_one(m, s):
            source([1, 2, 3])
        """,
        test_b="def test_b(): pass",
    )
    result = run(project)
    result.assert_outcomes(passed=2, errors=2)  # m after test_one, s after the last test
    assert log(project) == ["m-", "s-"]
    result.stdout.fnmatch_lines_random(["*module boom*", "*tearing down m*", "*session boom*"])


def test_function_teardown_error_is_reported_and_not_checked(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        @pytest.fixture
        def f():
            yield
            note("f-")
            raise RuntimeError("boom")

        def test_one(f):
            source([1, 2, 3])
        """
    )
    run(project).assert_outcomes(passed=1, errors=1)
    assert log(project) == ["f-"]


def test_failure_in_a_function_fixture(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source

        @pytest.fixture
        def f():
            assert source([1, 2, 3])[0] == 1

        @pytest.fixture
        def g():
            yield
            assert source([1, 2, 3])[0] == 1

        def test_setup(f): pass
        def test_teardown(g): source([5, 6])
        """
    )
    _, data = results(project)
    assert [f["culprits"][0]["line"] for f in data["findings"]] == [6, 11]


def test_shared_fixtures_need_isolate(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source

        @pytest.fixture(scope="module")
        def rows():
            return source([1, 2, 3])

        def test_a(rows): assert rows[0] == 1
        def test_b(rows): assert sorted(rows) == [1, 2, 3]
        def test_c(): pass
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=3)
    assert sorted(data["skipped"]) == ["test_a.py::test_a", "test_a.py::test_b"]
    assert data["untouched"] == 1
    result.stdout.fnmatch_lines(["*2 not checked (--anyorder-isolate covers 2)"])

    result, data = results(project, "--anyorder-isolate")
    result.assert_outcomes(passed=2, failed=1)
    (finding,) = data["findings"]
    assert finding["target"] == "test_a.py::test_a"
    assert finding["culprits"][0]["line"] == 6
    assert ":all:" in finding["repro"]
    assert data["checked"] == 2
    project.runpytest_subprocess(*shlex.split(finding["repro"])[1:]).assert_outcomes(failed=1)


def test_shared_fixture_first_set_up_in_a_shuffled_run_stays_unshuffled(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source

        @pytest.fixture(scope="module")
        def rows():
            return source([1, 2, 3])

        def test_a(request):
            if source([1, 2])[0] == 2:
                request.getfixturevalue("rows")

        def test_b(rows): assert rows == [1, 2, 3]
        """
    )
    run(project).assert_outcomes(passed=2)


# -- tests that cannot be rerun here -------------------------------------------------------


def test_leaky_test_falls_back_to_new_processes(project):
    project.makepyfile(
        test_a="""
        from source import source
        seen = []
        def test_leaky():
            assert not seen
            seen.append(1)
            assert sorted(source([1, 2, 3])) == [1, 2, 3]
        def test_leaky_and_bad():
            assert len(seen) < 2
            seen.append(1)
            assert source([1, 2, 3])[0] == 1
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=1, failed=1)
    assert data["checked"] == 2 and not data["skipped"]
    (finding,) = data["findings"]
    assert finding["target"] == "test_a.py::test_leaky_and_bad"
    assert finding["culprits"][0]["line"] == 10
    assert finding["note"] == "checked in new processes"


def test_unstable_test_is_skipped_with_a_reason(project):
    project.makepyfile(
        test_a="""
        import os
        from source import source
        def test_once():
            source([1, 2, 3])
            assert not os.path.exists("flag")
            open("flag", "w").close()
        """
    )
    result, data = results(project, "-v")
    result.assert_outcomes(passed=1)
    assert data["findings"] == [] and data["checked"] == 0
    assert "without shuffling" in data["skipped"]["test_a.py::test_once"]
    result.stdout.fnmatch_lines(["not checked: test_a.py::test_once: *"])


def test_flaky_test_is_not_blamed_on_order(project):
    project.makepyfile(
        test_a="""
        from source import source
        n = 0
        def test_flaky():
            global n
            n += 1
            source([1, 2, 3])
            assert n != 2
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=1)
    assert data["findings"] == []


def test_unseeded_random_repeats_and_later_tests_do_not_notice(project):
    body = """
        import random
        from source import source, note
        random.seed(1)
        def test_a():
            {use}
            random.random()
        def test_b():
            note(str(random.random()))
    """
    project.makepyfile(test_a=body.format(use="source([1, 2, 3])"))
    run(project, "-p", "no:randomly").assert_outcomes(passed=2)
    project.runpytest_subprocess("-p", "no:randomly").assert_outcomes(passed=2)
    first, second = log(project)
    assert first == second


def test_options_reach_the_new_process(project):
    project.makeconftest(
        """
        def pytest_addoption(parser):
            parser.addoption("--db")
        """
    )
    project.makepyfile(
        test_a="""
        from source import source
        def test_it(request):
            assert request.config.getoption("--db") == "x y"
            assert source([1, 2, 3])[0] == 1
        """
    )
    project.makeini("[pytest]\naddopts = --junitxml=j.xml")
    result, data = results(project, "--anyorder-isolate", "--db", "x y", "-x", "-q", "test_a.py")
    result.assert_outcomes(failed=1)
    assert "--db 'x y'" in data["findings"][0]["repro"]
    assert "depends on unspecified order" in (project.path / "j.xml").read_text()


# -- kinds of tests ------------------------------------------------------------------------


def test_failing_skipped_and_xfail_tests_are_reported_as_usual(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        def test_fails():
            note("fails"); source([1, 2]); assert False, "normal"

        def test_skips():
            note("skips"); source([1, 2]); pytest.skip("x")

        @pytest.mark.xfail
        def test_xfails():
            note("xfails"); source([1, 2]); assert False

        @pytest.mark.xfail
        def test_xpasses():
            note("xpasses"); assert source([1, 2])[0] == 1

        @pytest.fixture
        def broken(): raise RuntimeError("broken")
        def test_error(broken): pass
        """
    )
    result, data = results(project)
    result.assert_outcomes(failed=1, skipped=1, xfailed=1, xpassed=1, errors=1)
    assert log(project) == ["fails", "skips", "xfails", "xpasses"]
    assert data["checked"] == data["untouched"] == 0
    result.stdout.no_fnmatch_line("*unspecified*")


def test_unittest_classes(project):
    project.makepyfile(
        test_a="""
        import unittest
        from source import source, note

        class T(unittest.TestCase):
            @classmethod
            def setUpClass(cls): note("class+")
            @classmethod
            def tearDownClass(cls): note("class-")
            def setUp(self):
                assert not hasattr(self, "x")
                self.x = 1
            def tearDown(self): note("tearDown")
            def test_bad(self): self.assertEqual(source([1, 2, 3])[0], 1)
            def test_good(self): self.assertEqual(sorted(source([1, 2])), [1, 2])
        """
    )
    result = run(project)
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*test_a.py:13 in test_bad*"])
    lines = log(project)
    assert lines[0] == "class+" and lines[-1] == "class-"
    assert set(lines[1:-1]) == {"tearDown"}


def test_plain_classes_get_a_new_instance(project):
    project.makepyfile(
        test_a="""
        from source import source, note
        class TestIt:
            def setup_method(self):
                assert not hasattr(self, "x")
                self.x = 1
            def test_good(self):
                assert not hasattr(self, "y")
                self.y = 1
                note("run")
                source([1, 2, 3])
        """
    )
    _, data = results(project)
    assert data["checked"] == 1 and not data["skipped"]
    assert len(log(project)) == 4


def test_parametrize_and_capture(project):
    project.makepyfile(
        test_a="""
        import logging, pytest
        from source import source

        @pytest.mark.parametrize("n", [2, 3])
        @pytest.mark.parametrize("s", ["a::b", "[x]"])
        def test_it(n, s, capsys, caplog, monkeypatch, record_property):
            record_property("n", n)
            print("hello")
            logging.warning("hey")
            assert capsys.readouterr().out == "hello\\n"
            assert len(caplog.records) == 1
            assert source(range(n))[0] == 0 or n == 2

        def test_output():
            print("only-once")
            source([1, 2, 3])
        """
    )
    result, data = results(project, "-rP")
    result.assert_outcomes(passed=3, failed=2)
    assert {f["target"] for f in data["findings"]} == {"test_a.py::test_it[a::b-3]", "test_a.py::test_it[[x]-3]"}
    assert result.stdout.str().count("only-once") == 1


def test_warnings_are_not_repeated(project):
    project.makepyfile(
        test_a="""
        import warnings
        from source import source
        def test_it():
            warnings.warn("once")
            source([1, 2, 3])
        """
    )
    result = run(project)
    result.assert_outcomes(passed=1, warnings=1)


def test_subtests(project):
    if pytest.version_tuple < (9,):
        pytest.skip("subtests came with pytest 9")
    project.makepyfile(
        test_a="""
        import unittest
        from source import source

        def test_sub(subtests):
            rows = source([1, 2, 3])
            with subtests.test("s"):
                assert rows[0] == 1

        class T(unittest.TestCase):
            def test_unit(self):
                rows = source([1, 2, 3])
                with self.subTest(i=1):
                    self.assertEqual(rows[0], 1)

        def test_really_fails(subtests):
            rows = source([1, 2, 3])
            with subtests.test("s"):
                assert rows[0] == 7
        """
    )
    result, data = results(project)
    assert [f["culprits"][0]["line"] for f in data["findings"]] == [5, 11]
    assert result.stdout.str().count("SUBFAILED") == 1


def test_doctests(project):
    project.makepyfile(
        mod='''
        from source import source
        def f():
            """
            >>> f()
            [1, 2, 3]
            """
            return source([1, 2, 3])
        '''
    )
    result, data = results(project, "--doctest-modules", "mod.py")
    result.assert_outcomes(failed=1)
    assert data["findings"][0]["culprits"][0]["line"] == 7


def test_async_tests(project):
    pytest.importorskip("pytest_asyncio")
    project.makepyfile(
        test_a="""
        import asyncio, pytest, pytest_asyncio
        from source import source

        @pytest_asyncio.fixture
        async def f():
            await asyncio.sleep(0)
            yield asyncio.get_running_loop()

        @pytest_asyncio.fixture(scope="module", loop_scope="module")
        async def m():
            yield 1

        @pytest.mark.asyncio
        async def test_bad(f):
            assert asyncio.get_running_loop() is f
            assert source([1, 2, 3])[0] == 1

        @pytest.mark.asyncio(loop_scope="module")
        async def test_good(m):
            assert sorted(source([1, 2, 3]))[0] == 1
        """
    )
    result, data = results(project, "--strict-markers")
    result.assert_outcomes(passed=1, failed=1)
    assert data["checked"] == 2 and not data["skipped"]


# -- other plugins -------------------------------------------------------------------------


def test_exitfirst(project):
    project.makepyfile(
        test_a="""
        import pytest
        from source import source, note

        @pytest.fixture(scope="module")
        def m():
            yield
            note("m-")
            raise RuntimeError("late")

        def test_bad(m): assert source([1, 2, 3])[0] == 1
        def test_next(m): note("next")
        """
    )
    result = run(project, "-x")
    result.assert_outcomes(failed=1, errors=1)
    assert log(project) == ["m-"]


@pytest.mark.parametrize("extra", [[], ["--anyorder-isolate"]])
def test_xdist(project, extra):
    pytest.importorskip("xdist")
    project.makepyfile(test_a=BAD, test_b=BAD, test_c="def test_c(): pass")
    result, data = results(project, "-n", "2", *extra)
    result.assert_outcomes(passed=1, failed=2)
    assert (data["checked"], data["untouched"], len(data["findings"])) == (2, 1, 2)
    assert "-n" not in shlex.split(data["findings"][0]["repro"])
    result.stdout.fnmatch_lines(["Before *'a', 'b', 'c'*", "FAILED *depends on unspecified order at test_?.py:4*"])


def test_time_limit_applies_to_each_run(project):
    pytest.importorskip("pytest_timeout")
    project.makepyfile(
        test_a="""
        import time
        from source import source
        def test_slow():
            time.sleep(0.5)
            source([1, 2, 3])
        """
    )
    result, data = results(project, "--timeout=1.4")
    result.assert_outcomes(passed=1)
    assert data["checked"] == 1


def test_setup_only_runs_nothing(project):
    project.makepyfile(test_a=BAD)
    assert run(project, "--setup-only").ret == 0
    assert run(project, "--collect-only").ret == 0


# -- patching ------------------------------------------------------------------------------


def test_listdir_bound_at_import(project):
    project.makeconftest("from os import listdir")
    project.makepyfile(
        test_a="""
        from conftest import listdir

        from anyorder import core

        def fill(path):
            for name in "abcd":
                (path / name).touch()

        def test_bad(tmp_path):
            fill(tmp_path)
            with core.paused():
                first = listdir(tmp_path)
            assert listdir(tmp_path) == first

        def test_good(tmp_path):
            fill(tmp_path)
            assert sorted(listdir(tmp_path)) == list("abcd")
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=1, failed=1)
    (finding,) = data["findings"]
    assert finding["target"] == "test_a.py::test_bad"
    assert finding["culprits"][0]["kind"] == "fs.listdir"
    project.runpytest_subprocess(*shlex.split(finding["repro"])[1:]).assert_outcomes(failed=1)


def test_sets(project):
    project.makepyfile(
        app="""
        def names(rows):
            return [name for name in {r.lower() for r in rows}]
        """,
        test_a="""
        from anyorder import core
        from app import names

        def test_bad():
            with core.paused():
                first = names(["A", "B", "C", "D"])
            assert names(["A", "B", "C", "D"]) == first

        def test_good():
            assert sorted(names(["A", "B", "C", "D"])) == ["a", "b", "c", "d"]
        """,
    )
    for extra in ([], ["-n1"]):
        result, data = results(project, *extra)
        result.assert_outcomes(passed=1, failed=1)
        (culprit,) = data["findings"][0]["culprits"]
        assert culprit["kind"].startswith("set.") and culprit["file"].endswith("app.py")


READERS = """
def main():
    names = {str(n) for n in range(20)}
    total = len(",".join(names))
    rows = list(names)
    first = [n for n in names][0]
    return total, len(rows), first
"""


@pytest.mark.parametrize("extra", [[], ["-n1"], ["--anyorder-isolate"]])
def test_the_reader_that_depends_on_the_set_is_named(project, extra, monkeypatch):
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    (project.path / "app.py").write_text(READERS)
    project.makepyfile(
        test_a="""
        from anyorder import core
        from app import main

        def test_it():
            with core.paused():
                expected = main()
            assert main() == expected
        """
    )
    result, data = results(project, *extra)
    (finding,) = data["findings"]
    (culprit,) = finding["culprits"]
    assert (culprit["line"], culprit["kind"]) == (6, "set.iter")
    assert not any("!" in s["key"] for s in data["sites"])
    (first,) = [s for s in data["sites"] if s["line"] == 4]
    assert [r.rsplit(":", 1)[1] for r in first["readers"]] == ["5", "6"]
    result.stdout.no_fnmatch_line("*set.iter!*")
    assert "set.iter+@app.py:6" in finding["repro"] and "'" not in finding["repro"]
    replay = project.runpytest_subprocess(*shlex.split(finding["repro"])[1:])
    replay.assert_outcomes(failed=1)
    replay.stdout.fnmatch_lines(["*app.py:6 in main*[[]set.iter[]]"])


def test_scripts_are_rewritten_too_and_the_right_reader_is_named(project, monkeypatch):
    monkeypatch.setenv("PYTHONHASHSEED", "0")
    (project.path / "script.py").write_text(READERS + "\nprint(main())\n")
    result = project.run(sys.executable, "-m", "anyorder", "run", "script.py")
    result.stdout.fnmatch_lines(["*script.py:6 in main*"])
    result.stdout.no_fnmatch_line("script.py:4 *")
    result.stdout.no_fnmatch_line("*set.iter!*")
    result = project.run(
        sys.executable, "-m", "anyorder", "run", "--rounds=1", "--seed=0", "--strategy=reverse",
        "--only=script.py:6", "script.py",
    )  # fmt: skip
    result.stdout.fnmatch_lines(["*script.py:6 in main*"])
    assert result.ret == 1


def test_two_listings_of_one_directory_agree(project):
    project.makepyfile(
        test_a="""
        import os

        def test_pairs(tmp_path):
            for name in "abcd":
                (tmp_path / name).touch()
            left = os.listdir(tmp_path)
            right = os.listdir(tmp_path)
            assert left == right
        """
    )
    result, data = results(project)
    result.assert_outcomes(passed=1)
    assert data["checked"] == 1


def test_failure_after_repeated_tests_says_so(project):
    project.makepyfile(
        """
        from source import source

        def test_leaves_a_file():
            with open("state.txt", "a") as f:
                f.write("".join(source("ab")))

        def test_later():
            assert len(open("state.txt").read()) == 2
        """
    )
    result = run(project)
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*1 earlier test was run again in this process*", "anyorder: 1 test failed after*"])


def test_tests_that_change_shared_state_run_once_here(project):
    project.makepyfile(
        """
        import sqlite3
        from collections import Counter

        import pytest
        from source import source

        seen, counts = [], Counter()

        class Proxy:
            # like werkzeug's LocalProxy outside of a request
            @property
            def __class__(self):
                raise RuntimeError
            __dict__ = __class__

        proxy = Proxy()

        class Store:
            def __init__(self):
                self.rows = []

        @pytest.fixture(scope="module")
        def store():
            yield Store()

        @pytest.fixture(scope="session")
        def db():
            db = sqlite3.connect(":memory:")
            db.execute("create table t(x)")
            yield db
            db.close()

        def test_global():
            seen.extend(source("ab"))

        def test_counter():
            counts["x"] += len(source("ab"))

        def test_store(store):
            store.rows += source("ab")

        def test_db(db):
            db.executemany("insert into t values (?)", source("ab"))

        class TestClass:
            @classmethod
            def setup_class(cls):
                cls.n = 0

            def test_unchanged(self):
                assert self.n == 0
                source("ab")

            def test_attribute(self):
                type(self).n += len(source("ab"))

        def test_all_ran_once(store, db):
            assert (len(seen), counts["x"], len(store.rows), TestClass.n) == (2, 2, 2, 2)
            assert db.execute("select count(*) from t").fetchone() == (2,)
        """
    )
    result, data = results(project, "-v")
    result.assert_outcomes(passed=7)
    assert data["checked"] == 6 and not data["skipped"]


def test_reasons_are_short(project):
    project.makepyfile(
        """
        from source import source
        seen = []

        def test_leaks():
            assert not seen, "x" * 5000
            seen.append(source("ab"))
            note = open("log.txt", "a").write("x")
            assert open("log.txt").read() == "x", "y" * 5000
        """
    )
    _, data = results(project)
    (reason,) = data["skipped"].values()
    assert "yyy" in reason and len(reason) < 400


def test_rerunfailures_keeps_working(project):
    pytest.importorskip("pytest_rerunfailures")
    project.makepyfile(
        """
        from source import source
        runs = []

        def test_flaky():
            runs.append(source("ab"))
            assert len(runs) == 2
        """
    )
    result = run(project, "--reruns=2", "-v")
    assert result.parseoutcomes() == {"rerun": 1, "passed": 1}
    result.stdout.fnmatch_lines(["not checked: *test_flaky: pytest-rerunfailures*"])


# -- the runner on its own -----------------------------------------------------------------


def test_investigate_counts_runs():
    calls = []

    def target(plan):
        calls.append(plan)
        return Outcome("passed", sites={"k@f:1": {"permuted": int(plan is not None), "max_items": 5}})

    assert investigate(target, make_plans(3, 7)).status == "ok"
    assert [(p.strategy, p.seed) for p in calls] == [("reverse", 7), ("random", 8), ("random", 9)]
    assert investigate(target, []).status == "ok"


def test_investigate_moves_lines_of_one_source_together():
    def target(plan):
        keys = plan.only if plan and plan.only is not None else {"k@f:1", "k@f:2", "k@f:3"}
        sites = {k: {"permuted": 1, "max_items": 5, "salts": ["s"] if k != "k@f:3" else []} for k in sorted(keys)}
        # Lines 1 and 2 disagree only if one is shuffled alone, which cannot happen for real.
        failed = plan and ("k@f:3" in keys or len(keys & {"k@f:1", "k@f:2"}) == 1)
        return Outcome("failed" if failed else "passed", sites=sites)

    verdict = investigate(target, make_plans(1, 0))
    assert verdict.status == "finding"
    assert verdict.plan.only == {"k@f:3"}


def test_investigate_does_not_blame_a_test_that_fails_every_second_run():
    runs = [0]  # the normal run passed

    def target(plan):
        runs[0] += 1
        failed = runs[0] % 2
        sites = {"k@f:1": {"permuted": int(plan is not None), "max_items": 5}}
        return Outcome("failed" if failed else "passed", sites=sites)

    assert investigate(target, make_plans(3, 0)).status == "unstable"


def test_token_round_trip(tmp_path):
    keys = frozenset({f"fs.listdir@{tmp_path}/a, b%:é.py:12", f"set.iter!@{tmp_path.parent}/x.py:3"})
    plan = Plan("random", 42, keys)
    token = encode_token(plan, "all", str(tmp_path))
    assert str(tmp_path) not in token
    assert decode_token(token, str(tmp_path)) == (plan, "all")
    for bad in ("", "random:1:test:", "random:x:test:a@b:1", "odd:1:test:a@b:1", "random:1:test:ab"):
        with pytest.raises(ValueError):
            decode_token(bad, str(tmp_path))


def test_carried_args():
    args = "-xvs -n 4 -nauto --dist=loadfile -k foo tests -p my.plugin --ds=s --maxfail 1 -rA --cov=x -m slow --lf"
    assert carried_args(args.split(), ["tests"]) == shlex.split("-vs -k foo -p my.plugin --ds=s -rA -m slow")
    assert carried_args(args.split(), ["tests"], looks=False) == shlex.split("-k foo -p my.plugin --ds=s -m slow")
    assert carried_args(["-k", "a", "a", "-q"], ["a"]) == ["-k", "a", "-q"]
    assert carried_args(["--cov", "src", "tests", "-q"], ["tests"]) == ["-q"]
    assert carried_args(["--cov", "tests", "-q"], ["tests"]) == ["-q"]




def test_django_test_case_reruns_in_process(pytester):
    pytest.importorskip("django")
    pytester.makeconftest(
        """
        import django
        from django.conf import settings
        from anyorder import _checking

        settings.configure(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
        django.setup()

        def no_child(*a, **k):
            raise AssertionError("started a new process")

        import subprocess
        subprocess.run = subprocess.Popen = no_child
        """
    )
    pytester.makepyfile(
        """
        import os
        from django.test import TestCase

        class Tests(TestCase):
            def test_ok(self):
                assert len(os.listdir("/")) > 1

            def test_bad(self):
                assert os.listdir("/") == NATURAL

        NATURAL = os.listdir("/")
        """
    )
    pytester.runpytest_subprocess("--anyorder", "-p", "no:django").assert_outcomes(passed=1, failed=1)
