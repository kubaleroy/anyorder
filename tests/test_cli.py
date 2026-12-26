"""The command line, always as a real process on real scripts."""

import json
import os
import subprocess
import sys
import textwrap

import pytest

# A stand-in for an adapter: the line that calls source() is the culprit.
FAKE = """
import sys
from anyorder import core

def source(items, kind="fake.source", **kw):
    engine, items, frame = core.current(), list(items), sys._getframe(1)
    if engine is None:
        return items
    site = core.Site(kind, frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name)
    return engine.apply(kind, items, site=site, fix="sort it", **kw)
"""


def adapter(name):
    return pytest.mark.skipif(
        __import__("importlib.util").util.find_spec(f"anyorder.adapters.{name}") is None, reason=f"no {name} adapter"
    )


@pytest.fixture
def cli(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "fakesource.py").write_text(FAKE)
    work = tmp_path / "work"
    work.mkdir()

    def run(*args, script=None, name="script.py", env=None, **kw):
        if script is not None:
            (work / name).parent.mkdir(exist_ok=True, parents=True)
            (work / name).write_text(textwrap.dedent(script))
        full = {k: v for k, v in os.environ.items() if k not in ("PYTHONHASHSEED", "NO_COLOR", "COLUMNS")}
        full.update(PYTHONPATH=str(lib), **(env or {}))
        done = subprocess.run(
            [sys.executable, "-m", "anyorder", *args], cwd=work, env=full, capture_output=True, text=True, timeout=120, **kw
        )
        assert "Traceback (most recent call last)" not in done.stderr or done.returncode, done.stderr
        return done

    run.dir = work
    return run


def report(done):
    assert done.stdout.startswith("{"), done.stdout + done.stderr
    return json.loads(done.stdout)


# -- run: verdicts -------------------------------------------------------------------------


def test_changed_values_name_the_line(cli):
    done = cli("run", "script.py", script="""
        from fakesource import source
        harmless = source("abc")
        print(len(harmless))
        rows = source([("ann", 3), ("bob", 5), ("cy", 1)])
        print("first", rows[0][0])
    """)
    assert done.returncode == 1, done.stderr
    assert "Prints or writes different values" in done.stdout
    assert "script.py:5\n" in done.stdout and "script.py:3" not in done.stdout
    assert "`first ann` is gone, `first cy` appeared" in done.stdout
    assert max(map(len, done.stdout.splitlines())) <= 80
    assert "\x1b" not in done.stdout and done.stderr == ""


def test_the_repro_command_reproduces(cli):
    done = cli("run", "--format", "json", "script.py", "a b", script="""
        import sys
        from fakesource import source
        print(sys.argv[1], *source(range(4)))
    """)
    (found,) = report(done)["findings"]
    assert found["repro"].startswith("anyorder run ") and found["repro"].endswith(" script.py 'a b'")
    import shlex

    again = cli(*shlex.split(found["repro"])[1:])
    assert again.returncode == 1 and "script.py:4" in again.stdout


def test_only_the_order_changed(cli):
    done = cli("run", "script.py", script="""
        from fakesource import source
        for x in source("abc"):
            print(x)
    """)
    assert done.returncode == 1
    assert "Same values, but in a different order" in done.stdout.replace("\n", " ")
    assert "row 1 was `a`, now `c`" in done.stdout


def test_a_script_that_does_not_care_is_clean(cli):
    done = cli("run", "script.py", script="""
        from fakesource import source
        print(sorted(source("abc")), sum(source([1, 2, 3])))
    """)
    assert (done.returncode, done.stderr) == (0, "")
    assert "No order dependency found" in done.stdout


def test_a_script_without_sources(cli):
    done = cli("run", "script.py", script="print('hi')")
    assert done.returncode == 0 and "Nothing to shuffle" in done.stdout


def test_two_separate_causes_are_two_findings_and_the_serious_one_comes_first(cli):
    data = report(cli("run", "--format=json", "script.py", script="""
        from fakesource import source
        for x in source("abc"):
            print(x)
        print("top", source([10, 20])[0])
    """))
    assert [[c["line"] for c in f["culprits"]] for f in data["findings"]] == [[5], [3]]
    assert [f["note"] for f in data["findings"]] == ["different values", "output rows in different order"]
    assert data["checked"] == 1 and len(data["sites"]) == 2


def test_two_lines_that_only_fail_together(cli):
    data = report(cli("run", "--format=json", "script.py", script="""
        from fakesource import source
        a = source([1, 2])[0]
        b = source([1, 2])[0]
        print("both" if a == b == 2 else "not both")
    """))
    (found,) = data["findings"]
    assert [c["line"] for c in found["culprits"]] == [3, 4]


def test_a_crash_under_shuffling(cli):
    done = cli("run", "script.py", script="""
        from fakesource import source
        def main():
            assert source("ab")[0] == "a", "wanted a"
        main()
    """)
    assert done.returncode == 1
    assert "different exit code" in done.stdout and "AssertionError: wanted a" in done.stdout
    assert "script.py:4 in main" in done.stdout


def test_a_sudden_end(cli):
    done = cli("run", "script.py", script="""
        import os
        from fakesource import source
        if source("ab")[0] == "b":
            os._exit(7)
    """)
    assert done.returncode == 1, done.stderr
    assert "exit code 7 instead of 0" in done.stdout and "script.py:4" in done.stdout
    done = cli("run", "script.py", script="import os; os._exit(0)")
    assert done.returncode == 2 and "abruptly" in done.stderr


def test_a_failure_of_ours_is_never_a_clean_result(cli):
    (cli.dir.parent / "lib" / "sitecustomize.py").write_text(
        "import sys\nif '_bootstrap' in ' '.join(sys.orig_argv): import anyorder.adapters as a; a.install_all = None"
    )
    done = cli("run", "script.py", script="print(1)")
    assert done.returncode == 2 and "could not start" in done.stderr


def test_ties(cli):
    data = report(cli("run", "--format=json", "script.py", script="""
        from fakesource import source
        rows = source([("a", 9), ("b", 5), ("c", 5)], kind="sql.ties", ties=[9, 5, 5])
        print(rows[:2])
    """))
    (found,) = data["findings"]
    assert found["culprits"][0]["before"] == ["('b', 5)", "('c', 5)"]


# -- run: when it must not judge -----------------------------------------------------------


def test_a_script_that_varies_by_itself_is_refused(cli):
    script = """
        import time
        from fakesource import source
        print(time.time_ns())
        open("out.csv", "w").write("\\n".join(source("ab")))
    """
    done = cli("run", "script.py", script=script)
    assert done.returncode == 2 and done.stdout == ""
    assert "Two normal runs" in done.stderr and "--compare" in done.stderr
    assert cli("run", "--compare", "exit", "script.py").returncode == 0
    done = cli("run", "--compare", "files:*.csv", "script.py")
    assert done.returncode == 1 and "out.csv: row 1 was" in done.stdout


def test_normal_runs_that_differ_because_of_the_order_are_a_finding(cli):
    script = """
        import random
        from anyorder import core
        import fakesource
        def parallel(items):  # an adapter for a source with another order in every process
            if core.current().mode == "record":
                random.shuffle(items)
            return items
        rows = fakesource.source(parallel(list(range(50))))
        fine = fakesource.source("abc")
        print("first", rows[0])
    """
    done = cli("run", "script.py", script=script)
    assert done.returncode == 1, done.stderr
    text = " ".join(done.stdout.split())
    assert "script.py:9" in text and "script.py:10" not in text
    assert "Normal runs of this script already differ from each other" in text


@adapter("polars_")
def test_real_polars_group_by(cli):
    pytest.importorskip("polars")
    done = cli("run", "script.py", script="""
        import polars as pl
        n = 300_000
        df = pl.DataFrame({"key": pl.arange(0, n, eager=True) % 50_000, "n": pl.arange(0, n, eager=True)})
        groups = df.group_by("key").agg(pl.col("n").sum())
        print("biggest", groups.sort("key").tail(1).rows())
        print("first", groups.row(0))
    """)
    assert done.returncode == 1, done.stderr
    assert "script.py:5" in done.stdout and "different values" in done.stdout


def test_a_script_that_fails_by_itself(cli):
    done = cli("run", "script.py", script="raise ValueError('no')")
    assert done.returncode == 2
    assert "fails without any shuffling: ValueError: no" in done.stderr
    assert "_bootstrap" not in done.stderr


def test_a_steady_exit_code_is_not_a_failure(cli):
    done = cli("run", "script.py", script="""
        import sys
        from fakesource import source
        source("ab")
        sys.exit(3)
    """)
    assert done.returncode == 0, done.stderr


def test_timeout(cli):
    done = cli("run", "--timeout", "0.5", "script.py", script="import time; time.sleep(30)")
    assert done.returncode == 2 and "0.5 seconds" in done.stderr


def test_a_timeout_only_when_shuffled_is_not_a_finding(cli):
    done = cli("run", "--timeout", "3", "--rounds", "1", "script.py", script="""
        import time
        from fakesource import source
        if source("ab")[0] == "b":
            time.sleep(60)
    """)
    assert done.returncode == 2 and "did not finish within 3 seconds" in done.stdout.replace("\n", " ")


def test_ignore_comment_and_ignore_kind(cli):
    script = """
        import os
        from anyorder import core
        def source(items):
            e = core.current()
            return e.apply("fake.source", items) if e else items  # anyorder: ignore
        print(source("abc"))
    """
    assert cli("run", "script.py", script=script).returncode == 0
    script = script.replace("# anyorder: ignore", "")
    assert cli("run", "script.py", script=script).returncode == 1
    assert cli("run", "--ignore", "fake", "script.py").returncode == 0


# -- run: it runs the script like python does ----------------------------------------------


def test_same_environment_as_python(cli):
    script = """
        import sys, os, atexit, threading
        import core  # a module of the user with the name of one of ours
        if __name__ == "__main__":
            print(__file__, __name__, sys.argv, sys.path[0], __spec__, core.x, sys.modules["__main__"].__dict__ is globals())
            print(repr(sys.stdin.read()), sorted(k for k in globals() if k.startswith("__") and k != "__anyorder__"))
            atexit.register(print, "bye")
            threading.Timer(0.1, lambda: print("late", len(threading.enumerate()))).start()
    """
    (cli.dir / "sub").mkdir()
    (cli.dir / "sub" / "core.py").write_text("x = 42")
    (cli.dir / "in.txt").write_text("hello")
    cli("explain", script=script, name="sub/s.py")
    from anyorder import script_run

    env = {**os.environ, "PYTHONHASHSEED": "0"}
    env.pop("PYTHONPATH", None)
    plain = subprocess.run([sys.executable, "sub/s.py", "-x", "--rounds"], cwd=cli.dir, env=env, input=b"hello", capture_output=True)
    here = os.getcwd()
    os.chdir(cli.dir)
    try:
        check = script_run.ScriptCheck(script_run.Options("sub/s.py", ["-x", "--rounds"], stdin="in.txt"))
        ours = check._run("record")
    finally:
        os.chdir(here)
    assert ours.stderr == plain.stderr == b""
    assert ours.stdout == plain.stdout


def test_tracebacks_do_not_show_our_frames(cli):
    done = cli("run", "script.py", script="def f():\n    1 / 0\nf()")
    assert done.stderr.count("File ") == 2


def test_modules_and_packages(cli):
    cli("explain", name="pkg/__init__.py", script="")
    cli("explain", name="pkg/helper.py", script="from fakesource import source\ndef go(): return source('ab')[0]")
    done = cli("run", "-m", "pkg", "--rounds", "9", name="pkg/__main__.py", script="""
        import sys
        from .helper import go
        print(go(), sys.argv[1:])
    """)
    assert done.returncode == 1, done.stderr
    assert os.path.join("pkg", "helper.py") + ":2 in go" in done.stdout
    assert "-m pkg --rounds 9" in done.stdout.replace("\\\n", "").replace("           ", "")


def test_string_sets_do_not_make_the_normal_runs_differ(cli):
    done = cli("run", "--ignore", "set", "script.py", script="print(set('abcdefghij'))")
    assert done.returncode == 0, done.stderr


def test_pickles_of_main_and_multiprocessing(cli):
    done = cli("run", "script.py", script="""
        import multiprocessing as mp
        def double(x): return x * 2
        class A: pass
        if __name__ == "__main__":
            import pickle
            assert isinstance(pickle.loads(pickle.dumps(A())), A)
            with mp.get_context("spawn").Pool(1) as pool:
                print(pool.map(double, [1, 2]))
    """)
    assert done.returncode == 0, done.stderr


# -- run: files ----------------------------------------------------------------------------


def test_files_are_left_as_a_normal_run_leaves_them(cli):
    (cli.dir / "log.csv").write_text("h\n")
    done = cli("run", "--compare", "files:*.csv", "script.py", script="""
        from fakesource import source
        with open("log.csv", "a") as f:  # appending is fine: the file is put back before each run
            f.write("".join(f"{x}\\n" for x in source("abc")))
        open("other.txt", "w").write("".join(source("abc")))
    """)
    assert done.returncode == 1, done.stderr
    assert "script.py:4" in done.stdout and "script.py:5" not in done.stdout
    assert (cli.dir / "log.csv").read_text() == "h\na\nb\nc\n"
    assert (cli.dir / "other.txt").read_text() == "abc"


def test_a_file_that_is_not_written(cli):
    data = report(cli("run", "--format=json", "--compare", "files:*.out", "script.py", script="""
        from fakesource import source
        open(source(["a.out", "b.out"])[0], "w").close()
    """))
    assert data["findings"][0]["note"] == "different values"
    assert sorted(p.name for p in cli.dir.glob("*.out")) == ["a.out"]


# -- real sources --------------------------------------------------------------------------


@adapter("fs")
def test_real_listdir(cli):
    for name in "abcd":
        (cli.dir / f"{name}.log").write_text(name)
    done = cli("run", "--ignore", "sql", "script.py", script="""
        import os
        logs = [n for n in os.listdir(".") if n.endswith(".log")]
        print("latest", logs[-1])
    """)
    assert done.returncode == 1, done.stderr
    assert "script.py:3" in done.stdout and "different values" in done.stdout


@adapter("sqlite")
def test_real_sqlite(cli):
    done = cli("run", "--compare", "files:out.csv", "script.py", script="""
        import csv, sqlite3
        con = sqlite3.connect(":memory:")
        con.execute("create table t(id integer primary key, name text, amount int)")
        con.executemany("insert into t(name, amount) values(?, ?)", [("ann", 1), ("bob", 5), ("cy", 9)])
        safe = con.execute("select name from t order by id").fetchall()
        total = 0
        with open("out.csv", "w", newline="") as f:
            out = csv.writer(f)
            out.writerow(["name", "running total"])
            for name, amount in con.execute("select name, amount from t"):
                total += amount
                out.writerow([name, total])
    """)
    assert done.returncode == 1, done.stderr
    assert "script.py:11" in done.stdout and "script.py:6" not in done.stdout
    assert "different values" in done.stdout and "select name, amount from t" in done.stdout


# -- formats and usage ---------------------------------------------------------------------


def test_output_file_and_text_together(cli):
    done = cli("run", "--format", "sarif", "-o", "r.sarif", "script.py", script="""
        from fakesource import source
        print(source("ab"))
    """)
    assert done.returncode == 1 and "1 order dependency found" in done.stdout
    log = json.loads((cli.dir / "r.sarif").read_text())
    place = log["runs"][0]["results"][0]["locations"][0]["physicalLocation"]
    assert place["artifactLocation"]["uri"] == "script.py" and place["region"]["startLine"] == 3
    assert cli("run", "--format", "github", "script.py").stdout.startswith("::warning file=script.py,line=3,")
    assert cli("run", "--format", "html", "script.py").stdout.startswith("<!doctype html>")


@pytest.mark.parametrize(
    "args, text",
    [
        (["run"], "name a script"),
        (["run", "missing.py"], "no file 'missing.py'"),
        (["run", "json"], "anyorder run -m json"),
        (["run", "--compare", "stderr", "x.py"], "files:GLOB"),
        (["run", "--rounds", "0", "x.py"], "1 or more"),
        (["run", "--only", "x.py", __file__], "--only"),
        (["nonsense"], "unknown command 'nonsense'"),
        (["explain", "nonsense"], "no kind 'nonsense'"),
        (["--nonsense"], "nonsense"),
        ([], ""),
    ],
)
def test_usage_problems_exit_with_2(cli, args, text):
    done = cli(*args, script="", name="x.py")
    assert done.returncode == 2
    assert text in " ".join(done.stderr.split())


def test_help_version_and_explain(cli):
    assert cli("--version").stdout.startswith("anyorder ")
    assert "not at production" in cli("run", "--help").stdout
    listing = cli("explain")
    assert listing.returncode == 0 and "sql.no-order-by" in listing.stdout
    done = cli("explain", "sql.no", "fs.glob")
    assert "ORDER BY id" in done.stdout and "sorted(glob.glob" in done.stdout


# -- test ----------------------------------------------------------------------------------

SUITE = """
    import os
    from pathlib import Path

    def test_bad(tmp_path):
        for n in "abc":
            (tmp_path / n).touch()
        assert os.listdir(tmp_path) == NORMAL(tmp_path)

    def test_good(tmp_path):
        assert sorted(os.listdir(tmp_path)) == []

    def NORMAL(path):  # the true order on this file system, seen without the adapter
        import subprocess, sys
        code = "import os, sys; print(','.join(os.listdir(sys.argv[1])))"
        return subprocess.check_output([sys.executable, "-c", code, str(path)], text=True).strip().split(",")
"""


@adapter("fs")
def test_the_pytest_wrapper(cli):
    done = cli("test", "-q", "-p", "no:cacheprovider", script=SUITE, name="test_x.py")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "test_x.py:8" in done.stdout
    done = cli("test", "--format=json", "--rounds", "2", "-q", "-k", "bad or good")
    data = report(done)
    assert len(data["findings"]) == 1 and data["findings"][0]["target"] == "test_x.py::test_bad"
    assert "test_x.py" in done.stderr  # what pytest printed
    done = cli("test", "--format=github", "-o", "gh.txt", "-q")
    assert (cli.dir / "gh.txt").read_text().startswith("::error file=test_x.py,line=8,")
    assert "test_x.py" in done.stdout
    assert cli("test", "-k", "good").returncode == 0


def test_the_pytest_wrapper_passes_on_usage_problems(cli):
    assert cli("test", "--format=json", "--no-such-flag").returncode == 2
    assert cli("test", "nothing_here.py").returncode == 2
