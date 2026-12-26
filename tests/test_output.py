import io
import json
import re
import sys

import pytest

from anyorder import explain, output
from anyorder.compare import compare
from anyorder.model import Finding, Report
from anyorder.output import ORDER_DIFFERS, ROUNDING_DIFFERS, VALUES_DIFFER, render_finding


def culprit(tmp="/project", **kw):
    base = dict(
        key="k", kind="sql.no-order-by", file=f"{tmp}/app/report.py", line=12, func="top_users",
        source='rows = con.execute("SELECT name FROM users").fetchall()', events=1, permuted=1, max_items=3,
        detail="SELECT name FROM users", fix="add ORDER BY with a unique key, e.g. ORDER BY id",
        before=["('ann',)", "('bob',)", "('cy',)"], after=["('cy',)", "('ann',)", "('bob',)"],
    )
    return {**base, **kw}


def finding(*culprits, **kw):
    base = dict(
        target="tests/test_a.py::test_top", error="AssertionError: assert ['cy'] == ['ann']",
        repro="pytest tests/test_a.py::test_top --anyorder --anyorder-seed=3",
    )
    return Finding(culprits=list(culprits), **{**base, **kw})


def test_the_text_of_a_finding(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert render_finding(finding(culprit(tmp_path))) == """\
Passes normally, fails when the rows of this query arrive in another order.

app/report.py:12 in top_users
    rows = con.execute("SELECT name FROM users").fetchall()

Source     SQL query without ORDER BY [sql.no-order-by]
SQL        SELECT name FROM users
Before     ('ann',), ('bob',), ('cy',)
After      ('cy',), ('ann',), ('bob',)
Fix        add ORDER BY with a unique key, e.g. ORDER BY id

Error      AssertionError: assert ['cy'] == ['ann']
Reproduce  pytest tests/test_a.py::test_top --anyorder --anyorder-seed=3""".replace("/", __import__("os").sep, 1)


@pytest.mark.parametrize("width", [60, 80, 120])
def test_text_stays_within_the_width(width):
    c = culprit(
        source="x = " + "very_long_name + " * 20, detail="SELECT " + ", ".join(f"column_{i}" for i in range(60)),
        before=[repr("a" * 50 + str(i)) for i in range(6)], after=[repr("b" * 50 + str(i)) for i in range(6)],
        max_items=5000, fix="sort " * 40,
    )
    text = render_finding(finding(c, culprit(), error="E" * 500, repro="pytest " + "a/b.py::c " * 30 + "-q", note="n " * 90), width=width)
    assert max(map(len, text.splitlines())) <= width
    assert "(5000 items)" in text
    assert "\x1b" not in text


def test_a_wrapped_command_is_still_the_same_command():
    import shlex
    import subprocess

    command = "pytest 'tests/a b.py::test_x[one two]' --anyorder " + " ".join(f"--deselect=t{i}" for i in range(20))
    lines = output._wrap_command(command, 60)
    assert len(lines) > 2
    if sys.platform != "win32":
        seen = subprocess.check_output(["sh", "-c", "printf '%s\\n' " + "\n".join(lines)], text=True)
        assert seen.splitlines() == shlex.split(command)
    odd = "a  'b\nc'"
    assert "\n".join(output._wrap_command(odd, 60)) == odd


def test_colour_only_wraps_the_plain_text():
    f = finding(culprit(), culprit(kind="fs.listdir", detail=""))
    coloured = render_finding(f, colour=True)
    assert "\x1b[" in coloured
    assert re.sub(r"\x1b\[\d+m", "", coloured) == render_finding(f)


def test_control_characters_never_reach_the_terminal():
    text = render_finding(finding(culprit(detail="SELECT '\x1b[31m\x07\x1b]0;x'"), error="\x1b[31mE  boom\x1b[0m\r"))
    assert "\x1b" not in text and "\x07" not in text and "\r" not in text
    assert "E  boom" in text or "E boom" in text


def test_statements_tell_order_from_values():
    say = lambda note: output.statement(finding(culprit(), note=note))  # noqa: E731
    assert say(VALUES_DIFFER).startswith("Prints or writes different values when the rows of this query")
    assert say(ORDER_DIFFERS).startswith("Same values, but in a different order")
    assert "rounding" in say(ROUNDING_DIFFERS)
    assert "2 lines, together," in output.statement(finding(culprit(), culprit(line=13)))
    assert "another order" in output.statement(finding())


def test_several_tests_with_one_cause_are_shown_once():
    report = Report([finding(culprit(), target=f"t.py::test_{i}") for i in range(3)], checked=9, untouched=2)
    text = output.render_text(report)
    assert text.count("Fix  ") == 1
    assert "t.py::test_1" in text and "t.py::test_2" in text
    assert "1 order dependency found; 9 checked with shuffled results; 2 met no result" in text.replace("\n", " ")
    assert "anyorder explain sql.no-order-by" in text


def test_an_unconfirmed_finding_says_so():
    f = finding(culprit(), confirmed=False)
    assert "Not confirmed" in render_finding(f)
    assert '"level": "warning"' in output.render_sarif(Report([f]))


def test_colour_is_for_terminals(monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert output.use_colour(Tty()) and not output.use_colour(io.StringIO())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not output.use_colour(Tty())


def test_write_survives_a_narrow_encoding():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii", newline="\n")
    output.write("caf\u00e9 \u2192\n", stream)
    assert raw.getvalue() == b"caf\\xe9 \\u2192\n"


def test_json_is_a_report_with_relative_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = json.loads(output.render_json(Report([finding(culprit(tmp_path))], checked=1, sites=[culprit(tmp_path)])))
    assert data["version"] == 1
    assert data["findings"][0]["culprits"][0]["file"] == data["sites"][0]["file"] == "app/report.py"
    assert data["findings"][0]["statement"].startswith("Passes normally")


def test_sarif(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spaced = culprit(tmp_path, file=f"{tmp_path}/a b/x.py", kind="fs.listdir")
    outside = culprit("/elsewhere", kind="set.iter")
    report = Report([finding(culprit(tmp_path), spaced), finding(outside), finding(outside, target="other")])
    run = json.loads(output.render_sarif(report))["runs"][0]
    rules = run["tool"]["driver"]["rules"]
    assert [r["id"] for r in rules] == ["fs.listdir", "set.iter", "sql.no-order-by"]
    assert "sorted(" in rules[0]["help"]["markdown"]
    first, second = run["results"]
    assert rules[first["ruleIndex"]]["id"] == first["ruleId"] == "sql.no-order-by"
    place = first["locations"][0]["physicalLocation"]
    assert place["artifactLocation"] == {"uri": "app/report.py", "uriBaseId": "%SRCROOT%"}
    assert place["region"]["startLine"] == 12
    assert first["relatedLocations"][0]["physicalLocation"]["artifactLocation"]["uri"] == "a%20b/x.py"
    assert second["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].startswith("file:///")
    assert "and 1 more" in second["message"]["text"]


def test_github_annotations_are_escaped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    c = culprit(tmp_path, file=f"{tmp_path}/a,b.py")
    (line,) = output.render_github(Report([finding(c, error="100% ::error:: a\nb")])).splitlines()
    head, _, message = line[2:].partition("::")
    assert head.startswith("error file=a%2Cb.py,line=12,title=Depends on an unspecified order%3A SQL")
    assert "%0AFix: add ORDER BY" in message and "100%25 ::error:: a%0Ab" in message


def test_html_is_one_safe_file():
    f = finding(culprit(source="x = '<script>alert(1)</script>'"), failure="<b>\x1b[31mred\x1b[0m")
    page = output.render_html(Report([f], sites=[culprit()], skipped={"t::a": "a & b"}))
    assert "<script" not in page and "&lt;b&gt;red" in page and "a &amp; b" in page
    assert "http" not in page.replace("http-equiv", "")
    assert "prefers-color-scheme:dark" in page and "width=device-width" in page


# -- explain -------------------------------------------------------------------------------


def test_every_sample_is_valid_python_and_fits():
    for topic in explain.TOPICS.values():
        for sample in (topic.bad, topic.good):
            compile(sample, topic.kind, "exec", flags=__import__("ast").PyCF_ALLOW_TOP_LEVEL_AWAIT)
        assert topic.bad != topic.good
        assert max(map(len, output.render_topic(topic).splitlines())) <= 90, topic.kind


def test_lookup_by_prefix():
    kinds = lambda q: [t.kind for t in explain.matching(q)]  # noqa: E731
    assert kinds("sql.no") == ["sql.no-order-by"]
    assert kinds("fs.*") == kinds("fs") and "fs.glob" in kinds("fs")
    assert kinds("set.iter") == ["set"]
    assert kinds("fs.something-new") == ["fs"]
    assert kinds("nonsense") == kinds("") == []
    assert explain.topic_for("nonsense.x").subject


# -- compare -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, old, new, severity",
    [
        ("stdout", "a 1\nb 2\n", "b 2\na 1\n", ORDER_DIFFERS),
        ("stdout", "a 1\nb 2\n", "a 2\nb 1\n", VALUES_DIFFER),
        ("stdout", "['a', 'b']\n", "['b', 'a']\n", ORDER_DIFFERS),
        ("stdout", "('a', 1)\n", "(1, 'a')\n", VALUES_DIFFER),
        ("stdout", "{'b', 'a'}\n", "{'a', 'b'}\n", ORDER_DIFFERS),
        ("stdout", "sum 0.30000000000000004\n", "sum 0.3\n", ROUNDING_DIFFERS),
        ("stdout", "sum 0.31\n", "sum 0.3\n", VALUES_DIFFER),
        ("stdout", "a\na\nb\n", "a\nb\nb\n", VALUES_DIFFER),
        ("out.csv", "h\n1\n2\n", "h\n2\n1\n", ORDER_DIFFERS),
        ("out.csv", "h,n\na,1\nb,2\n", "h,n\nb,1\na,2\n", VALUES_DIFFER),
        ("o.json", '[{"a":1,"b":2},{"a":3,"b":4}]', '[{"b":4,"a":3},{"a":1,"b":2}]', ORDER_DIFFERS),
        ("o.json", '{"n":["a","b"],"v":[1,2]}', '{"n":["b","a"],"v":[2,1]}', ORDER_DIFFERS),
        ("o.json", '{"n":["a","b"],"v":[1,2]}', '{"n":["b","a"],"v":[1,2]}', VALUES_DIFFER),
        ("o.json", '{"top":"a","all":["a","b"]}', '{"top":"b","all":["b","a"]}', VALUES_DIFFER),
        ("o.jsonl", '{"a":[1,2]}\n{"a":[3]}\n', '{"a":[3]}\n{"a":[2,1]}\n', ORDER_DIFFERS),
        ("o.txt", "a\nb", "a\nb\n", ORDER_DIFFERS),
    ],
)
def test_order_and_values_are_told_apart(name, old, new, severity):
    found = compare(name, old.encode(), new.encode())
    assert found.severity == severity, found
    assert found.example


def test_same_binary_and_example():
    assert compare("x", b"a", b"a") is None
    assert "cannot be compared" in compare("x.bin", b"\x00\xff", b"\xff\x00").example
    long = "same " * 40
    example = compare("stdout", (long + "one\n").encode(), (long + "two\n").encode()).example
    assert "one`" in example and "two`" in example and len(example) < 200


def test_parquet_rows():
    pl = pytest.importorskip("polars")

    def data(rows):
        out = io.BytesIO()
        pl.DataFrame(rows, schema=["a", "b"], orient="row").write_parquet(out)
        return out.getvalue()

    a = data([(1, "x"), (2, "y")])
    assert compare("o.parquet", a, data([(2, "y"), (1, "x")])).severity == ORDER_DIFFERS
    assert compare("o.parquet", a, data([(2, "x"), (1, "y")])).severity == VALUES_DIFFER


def test_the_module_needs_no_third_party_import():
    import subprocess

    code = "import sys, anyorder.cli, anyorder.compare; sys.exit('polars' in sys.modules or 'pytest' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
