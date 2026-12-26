import assert from "node:assert/strict";
import { test } from "node:test";
import { shellOf, terminalCommand, problem } from "../src/logic/command";
import { topicFor } from "../src/logic/explain";
import { lineOfTest, splitNodeId, testAt } from "../src/logic/nodeids";
import { breaking, hover, message, sample } from "../src/logic/present";
import { causes, covers, merge, moved, parseReport, summary } from "../src/logic/report";
import { anchor, Anchor, Change, follow } from "../src/logic/stale";

const culprit = {
  kind: "sql.no-order-by", file: "app.py", line: 3, source: "con.execute(q)", detail: "SELECT 1", fix: "add ORDER BY",
  before: ["1", "2"], after: ["2", "1"], max_items: 9,
};
const report = (...targets: string[]) => parseReport(JSON.stringify({
  version: 1, checked: 4, findings: targets.map((target) => ({ target, culprits: [culprit], error: "AssertionError", repro: "pytest x" })),
}));

// -- report --------------------------------------------------------------------------------

test("tests with the same culprits are one cause", () => {
  const r = report("t.py::a", "t.py::b");
  const [cause, ...rest] = causes(r.findings);
  assert.equal(rest.length, 0);
  assert.deepEqual(breaking(cause).map((b) => b.target), ["t.py::a", "t.py::b"]);
  assert.equal(summary(r), "1 order dependency in 2 tests; 4 tests checked.");
});

test("a report without statements gets the ones that anyorder would give", () => {
  assert.equal(report("a").findings[0].statement, "Passes normally, fails when the rows of this query arrive in another order.");
});

test("what is no report is refused, what is odd inside one is dropped", () => {
  assert.throws(() => parseReport("{"), /not valid JSON/);
  assert.throws(() => parseReport("[]"), /not an Anyorder report/);
  assert.throws(() => parseReport('{"version": 2, "findings": []}'), /update/);
  const odd = parseReport('{"findings": [null, {"target": 1, "culprits": [{"file": "a.py", "line": 0}, 5]}]}');
  assert.deepEqual(odd.findings.map((f) => [f.target, f.culprits.length]), [["", 0]]);
  assert.equal(causes(odd.findings).length, 0);
});

test("a partial run replaces only what it covered", () => {
  assert.ok(covers("t/a.py", "t/a.py::x"));
  assert.ok(covers("sub/t/a.py", "t/a.py::x"));
  assert.ok(!covers("t/ba.py", "a.py::x"));
  assert.ok(covers("a.py::x", "a.py::x[1-2]"));
  assert.ok(!covers("a.py::x", "a.py::xy"));
  assert.ok(covers("a.py::T", "a.py::T::x"));
  const old = report("a.py::x", "b.py::y");
  assert.deepEqual(merge(old, report(), "a.py").findings.map((f) => f.target), ["b.py::y"]);
  assert.deepEqual(merge(old, report(), null).findings, []);
  assert.deepEqual(moved(old, (c) => c.line + 2).findings.map((f) => f.culprits[0].line), [5, 5]);
});

// -- texts ---------------------------------------------------------------------------------

test("message has the sample, the SQL and the fix, and no control characters", () => {
  const [cause] = causes(report("a").findings);
  assert.equal(message(cause.culprits[0], cause), [
    "Passes normally, fails when the rows of this query arrive in another order.",
    "Before: 1, 2, ... (9 items)", "After: 2, 1, ... (9 items)", "SQL: SELECT 1", "Fix: add ORDER BY",
  ].join("\n"));
  assert.equal(sample(["a\u001b[31m"], 1), "a\ufffd[31m");
  assert.ok(sample(["x".repeat(500)], 1).length < 140);
});

test("kinds fall back to their family", () => {
  assert.equal(topicFor("set.join").kind, "set");
  assert.equal(topicFor("constructor").subject, "the items of this result");
  assert.match(hover("sql.no-order-by"), /^\*\*SQL query without ORDER BY\*\*[^]*```python\ncur\.execute/);
});

// -- stale ---------------------------------------------------------------------------------

/** Applies changes the way VS Code reports them, and follows them. */
function edit(text: string, a: Anchor, ...changes: Change[]): [string, Anchor] {
  for (const c of changes) {
    const lines = text.split("\n");
    const at = (l: number, ch: number) => lines.slice(0, l).reduce((n, s) => n + s.length + 1, 0) + ch;
    text = text.slice(0, at(c.startLine, c.startChar)) + c.text + text.slice(at(c.endLine, c.endChar));
  }
  return [text, follow(a, changes, text)];
}
const change = (startLine: number, startChar: number, endLine: number, endChar: number, text: string): Change =>
  ({ startLine, startChar, endLine, endChar, text });

// Two equal statements, so that the position alone has to tell them apart.
const TWINS = "a\n    q(x)\nb\n    q(x)\nc";

test("anchor needs the line as it was", () => {
  assert.equal(anchor(TWINS, 0, "q(x)"), null);
  assert.equal(anchor(TWINS, 9, "q(x)"), null);
  assert.equal(anchor(TWINS, 3, "q(x)")?.start, 3);
});

test("edits elsewhere move the anchor, also without a unique text", () => {
  const a = anchor(TWINS, 3, "q(x)")!;
  const cases: [Change, number][] = [
    [change(0, 0, 0, 0, "new\n"), 4],
    [change(0, 0, 1, 0, ""), 2],
    [change(3, 0, 3, 0, "\n"), 4], // Enter at the start of the line
    [change(3, 4, 3, 4, "\n    "), 4], // Enter after the indentation
    [change(2, 1, 2, 1, "\n"), 4], // Enter at the end of the line above
    [change(3, 8, 3, 8, "\n    "), 3], // Enter at the end of the line
    [change(4, 0, 4, 1, "d"), 3],
    [change(3, 0, 3, 0, "    "), 3], // more indentation
  ];
  for (const [c, start] of cases) {
    const [, b] = edit(TWINS, a, c);
    assert.deepEqual([b.start, b.live], [start, true], JSON.stringify(c));
  }
});

test("an edit of the line hides the result, undo brings it back", () => {
  let [text, a] = edit(TWINS, anchor(TWINS, 3, "q(x)")!, change(3, 4, 3, 4, "sorted("), change(3, 15, 3, 15, ")"));
  assert.equal(a.live, false);
  assert.equal(a.start, 3);
  [text, a] = edit(text, a, change(3, 15, 3, 16, ""), change(3, 4, 3, 11, ""));
  assert.deepEqual([text, a.live, a.start], [TWINS, true, 3]);
});

test("another line of the same statement counts as well", () => {
  const text = 'rows = con.execute(\n    "SELECT a"\n).fetchall()\nx';
  const a = anchor(text, 0, "rows = con.execute(")!;
  assert.equal(edit(text, a, change(1, 13, 1, 13, " ORDER BY a"))[1].live, false);
  assert.equal(edit(text, a, change(3, 0, 3, 1, "y"))[1].live, true);
});

test("a unique statement is found again after the whole text was replaced; a twin is not taken for it", () => {
  const text = "a\nq(1)\nb";
  const a = follow(anchor(text, 1, "q(1)")!, [change(0, 0, 2, 1, "x\ny\na\nq(1)\nb")], "x\ny\na\nq(1)\nb");
  assert.deepEqual([a.start, a.live], [3, true]);
  const gone = edit(TWINS, anchor(TWINS, 1, "q(x)")!, change(1, 4, 1, 8, "r(x)"))[1];
  assert.equal(gone.live, false);
});

// -- node ids ------------------------------------------------------------------------------

const TESTS = `
import pytest

@pytest.mark.parametrize("a", ["""
def test_fake():
"""])
def test_one(a):
    def helper():
        return 1
    assert a

class TestB:
    x = 1

    async def test_two(self):
        pass

    def helper(self):
        pass

def fixture():
    pass
`;

test("the test at the cursor", () => {
  const at = (needle: string) => testAt(TESTS, TESTS.slice(0, TESTS.indexOf(needle)).split("\n").length - 1);
  assert.equal(at("@pytest"), "test_one");
  assert.equal(at("def test_fake"), "test_one");
  assert.equal(at("return 1"), "test_one");
  assert.equal(at("async def"), "TestB::test_two");
  assert.equal(at("x = 1"), "TestB");
  assert.equal(at("def fixture"), null);
  assert.equal(at("import"), null);
  assert.equal(testAt("def test_x(:", 0), null);
});

test("the line of a node id", () => {
  assert.deepEqual(splitNodeId("t/a.py::TestB::test_two[a::b]"), { file: "t/a.py", names: ["TestB", "test_two"] });
  assert.equal(lineOfTest(TESTS, ["test_one"]), 6);
  assert.equal(lineOfTest(TESTS, ["TestB", "test_two"]), 14);
  assert.equal(lineOfTest(TESTS, ["inherited"]), 0);
});

// -- commands ------------------------------------------------------------------------------

test("the repro is run by the interpreter that found it", () => {
  assert.equal(terminalCommand("pytest a.py", "/v/bin/python", "posix"), "/v/bin/python -m pytest a.py");
  assert.equal(terminalCommand("pytest a.py", "/my v/python", "posix"), "'/my v/python' -m pytest a.py");
  assert.equal(terminalCommand("anyorder run a.py", "C:\\my v\\python.exe", "powershell"), "& 'C:\\my v\\python.exe' -m anyorder run a.py");
  assert.equal(terminalCommand("make test", "/v/python", "posix"), "make test");
  assert.equal(terminalCommand("pytest a\nrm -rf x", null, "posix"), null);
  assert.equal(shellOf("C:\\Windows\\System32\\cmd.exe", "win32"), "cmd");
  assert.equal(shellOf("C:\\Program Files\\Git\\bin\\bash.exe", "win32"), "posix");
  assert.equal(shellOf("", "win32"), "powershell");
});

test("what went wrong, in one line", () => {
  assert.match(problem("/usr/bin/python3: No module named anyorder", "/usr/bin/python3"), /^anyorder is not installed for \/usr\/bin/);
  assert.equal(problem("x\nERROR: file or directory not found: a.py\n\n", "p"), "Anyorder could not finish: ERROR: file or directory not found: a.py");
});
