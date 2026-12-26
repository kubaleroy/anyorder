/** With the real anyorder. ANYORDER_PYTHON names an interpreter that has it. */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { test } from "node:test";
import { run, testArgs } from "../src/logic/command";
import { ignoreFix, orderFix } from "../src/logic/edits";
import { causes, parseReport, Report } from "../src/logic/report";

const python = process.env.ANYORDER_PYTHON ?? "python3";
const skip = spawnSync(python, ["-c", "import anyorder, pytest"]).status !== 0 && "anyorder is not installed; set ANYORDER_PYTHON";

const APP = `import glob, os

def names(p):
    return os.listdir(p)

def paths(p):
    return [q.name for q in p.iterdir()]
`;
const TESTS = `import app, pytest, os

@pytest.fixture
def d(tmp_path, monkeypatch):
    real = list("abc")
    for n in real:
        (tmp_path / n).write_text("")
    return tmp_path

def test_names(d):
    with os.scandir(d) as it:  # anyorder: ignore
        order = [e.name for e in it]
    assert app.names(d) in (order, sorted(order))

def test_paths(d):
    with os.scandir(d) as it:  # anyorder: ignore
        order = [e.name for e in it]
    assert app.paths(d) in (order, sorted(order))
`;

function project(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "anyorder-vscode-"));
  fs.writeFileSync(path.join(dir, "app.py"), APP);
  fs.writeFileSync(path.join(dir, "test_app.py"), TESTS);
  return dir;
}

async function check(dir: string, target: string | null): Promise<Report> {
  const out = path.join(dir, "out.json");
  fs.rmSync(out, { force: true });
  const result = await run(python, testArgs(out, [], target), dir, () => undefined).done;
  assert.ok(fs.existsSync(out), result.output);
  return parseReport(fs.readFileSync(out, "utf8"));
}

test("the quick fixes turn findings into passing tests", { skip }, async () => {
  const dir = project();
  const app = path.join(dir, "app.py");
  try {
    const report = await check(dir, null);
    const found = causes(report.findings).flatMap((c) => c.culprits);
    assert.deepEqual(found.map((c) => c.kind).sort(), ["fs.iterdir", "fs.listdir"]);
    assert.equal((await check(dir, "test_app.py::test_paths")).checked, 1);

    for (const fixOf of [
      (text: string, c: (typeof found)[0]) => orderFix(text, { kind: c.kind, line: c.line - 1, detail: c.detail }),
      (text: string, c: (typeof found)[0]) => ignoreFix(text, c.line - 1),
    ]) {
      fs.writeFileSync(app, APP);
      for (const c of found) {
        let text = fs.readFileSync(app, "utf8");
        const fix = fixOf(text, c);
        if (!fix) return assert.fail(c.source);
        for (const e of [...fix.edits].reverse()) text = text.slice(0, e.start) + e.text + text.slice(e.end);
        fs.writeFileSync(app, text);
      }
      assert.deepEqual((await check(dir, null)).findings, []);
    }
  } finally {
    fs.rmSync(dir, { recursive: true });
  }
});

test("stopping a run also stops pytest", { skip: skip || process.platform === "win32" }, async () => {
  const dir = project();
  try {
    fs.writeFileSync(path.join(dir, "test_app.py"),
      "import os, time\ndef test_slow():\n    open('pid', 'w').write(str(os.getpid()))\n    time.sleep(60)\n");
    const running = run(python, testArgs(path.join(dir, "o.json"), [], null), dir, () => undefined);
    const pid = path.join(dir, "pid");
    while (!fs.existsSync(pid) || !fs.readFileSync(pid, "utf8")) await new Promise((r) => setTimeout(r, 50));
    running.stop();
    assert.equal((await running.done).code, null);
    // An orphan can stay in the process table as a zombie (Z) until init collects it.
    const state = spawnSync("ps", ["-o", "stat=", "-p", fs.readFileSync(pid, "utf8")], { encoding: "utf8" }).stdout;
    assert.match(state, /^(Z.*)?\s*$/);
  } finally {
    fs.rmSync(dir, { recursive: true });
  }
});

test("hovers say what anyorder explain says", { skip: !fs.existsSync("scripts/topics.py") }, () => {
  const result = spawnSync(python, ["scripts/topics.py", "--check"], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
});
