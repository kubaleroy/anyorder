import assert from "node:assert/strict";
import { test } from "node:test";
import { ignoreFix, orderFix, QuickFix } from "../src/logic/edits";

function apply(text: string, fix: QuickFix | null): string | null {
  if (!fix) return null;
  return [...fix.edits].sort((a, b) => b.start - a.start).reduce((t, e) => t.slice(0, e.start) + e.text + t.slice(e.end), text);
}

/** The code after the fix on the line that has `<<`, or null if none is offered. */
function fixed(kind: string, code: string, detail = ""): string | null {
  const line = code.split("\n").findIndex((l) => l.includes("<<"));
  assert.ok(line >= 0, "mark a line with <<");
  const text = code.replace("<<", "");
  return apply(text, orderFix(text, { kind, line, detail }));
}

const SORTED: [string, string, string | null][] = [
  ["fs.listdir", "for n in os.listdir(p):<<", "for n in sorted(os.listdir(p)):"],
  ["fs.listdir", "x = os.listdir(join(a, 'b)'))[-1]<<", "x = sorted(os.listdir(join(a, 'b)')))[-1]"],
  ["fs.listdir", "x = os.listdir(<<\n    p,  # why (\n)\n", "x = sorted(os.listdir(\n    p,  # why (\n))\n"],
  ["fs.listdir", "from os import path, listdir\nx = listdir(p)<<", "from os import path, listdir\nx = sorted(listdir(p))"],
  ["fs.listdir", "x = listdir(p)<<", null], // whose listdir?
  ["fs.listdir", "from os import listdir as ls\nx = listdir(p)<<", null],
  ["fs.listdir", "x = my.os.listdir(p)<<", null],
  ["fs.listdir", "x = os.listdir(a) + os.listdir(b)<<", null], // which one?
  ["fs.listdir", "x = sorted(os.listdir(p))<<", null],
  ["fs.listdir", "x = 'os.listdir(p)'  # os.listdir(p)<<", null],
  ["fs.listdir", "x = helper(p)<<", null],
  ["fs.listdir", "x = os.listdir(p<<", null], // does not parse
  ["fs.listdir", "def sorted(x): ...\nx = os.listdir(p)<<", null],
  ["fs.glob", "latest = glob.glob('*.txt')[-1]<<", "latest = sorted(glob.glob('*.txt'))[-1]"],
  ["fs.glob", "from glob import glob\nx = glob('*')<<", "from glob import glob\nx = sorted(glob('*'))"],
  ["fs.glob", "x = list(path.glob('*'))<<", null],
  ["fs.iterdir", "for p in Path('a').iterdir():<<", "for p in sorted(Path('a').iterdir()):"],
  ["fs.iterdir", "x = [p.stem for p in self.dirs[0].parent.iterdir() if p]<<", "x = [p.stem for p in sorted(self.dirs[0].parent.iterdir()) if p]"],
  ["fs.iterdir", "for p in (a / 'b').iterdir():<<", "for p in sorted((a / 'b').iterdir()):"],
  ["fs.iterdir", "x = list(d.iterdir())<<", "x = list(sorted(d.iterdir()))"],
  ["fs.iterdir", "x = [*d.iterdir()]<<", "x = [*sorted(d.iterdir())]"],
  ["fs.iterdir", "x = next(d.iterdir())<<", null], // a list is no iterator
  ["fs.iterdir", "return d.iterdir()<<", null],
  ["fs.iterdir", "it = d.iterdir()<<", null],
  ["fs.iterdir", "x = my.list(d.iterdir())<<", null],
  ["fs.iterdir", "async for p in d.iterdir():<<", null],
  ["fs.iterdir", "x = [p async for p in d.iterdir()]<<", null],
  ["fs.scandir", "for e in os.scandir(p):<<", null],
  ["sql.no-order-by", "cur.execute('SELECT 1')<<", null],
];

for (const [kind, code, expected] of SORTED) {
  test(`${kind}: ${JSON.stringify(code)}`, () => assert.equal(fixed(kind, code), expected));
}

test("no fix for a listing made inside a library", () => {
  assert.equal(fixed("fs.listdir", "x = os.listdir(p)<<", "/tmp (listed inside torch)"), null);
});

const PL = "import polars as pl\n";
const POLARS: [string, string, string | null][] = [
  ["group_by", 'df.group_by("a").len()<<', 'df.group_by("a", maintain_order=True).len()'],
  ["group_by", 'df.group_by("a", pl.col("b") % 2, k=[1, 2]).len()<<', 'df.group_by("a", pl.col("b") % 2, k=[1, 2], maintain_order=True).len()'],
  ["group_by", 'df.group_by("a",)<<', 'df.group_by("a", maintain_order=True)'],
  ["group_by", '(\n  df\n  .group_by(<<\n      "a",\n      "b",  # c\n  )\n)', '(\n  df\n  .group_by(\n      "a",\n      "b",\n      maintain_order=True,  # c\n  )\n)'],
  ["group_by", 'df.group_by("a", maintain_order=False)<<', null],
  ["group_by", "df.group_by(c for c in cols)<<", null], // would be a syntax error
  ["group_by", "df.group_by([c for c in cols])<<", "df.group_by([c for c in cols], maintain_order=True)"],
  ["group_by", "df.group_by(**kw)<<", null],
  ["group_by", "df.group_by(*cols)<<", "df.group_by(*cols, maintain_order=True)"],
  ["group_by", "a.group_by(1), b.group_by(1)<<", null],
  ["unique", "df.unique()<<", "df.unique(maintain_order=True)"],
  ["unique", 'df.unique("a")<<', null], // which of the duplicate rows stays is open too
  ["unique", 'df.unique("a", keep="any")<<', null],
  ["unique", 'df.unique("a", keep="first")<<', 'df.unique("a", keep="first", maintain_order=True)'],
];

for (const [method, code, expected] of POLARS) {
  test(`polars.${method}: ${JSON.stringify(code)}`, () =>
    assert.equal(fixed(`polars.${method}`, PL + code), expected && PL + expected));
}

test("no maintain_order for libraries that only look like Polars", () => {
  assert.equal(fixed("polars.group_by", 'df.group_by("a")<<'), null);
  assert.equal(fixed("polars.group_by", 'import polars\nimport narwhals as nw\ndf.group_by("a")<<'), null);
});

test("ignore comment", () => {
  const put = (text: string, line = 0) => apply(text, ignoreFix(text, line));
  assert.equal(put("x = f()  \r\ny = 1"), "x = f()  # anyorder: ignore  \r\ny = 1");
  assert.equal(put("a\nx = f()  # noqa", 1), "a\nx = f()  # noqa  # anyorder: ignore");
  assert.equal(put("x = f()  # AnyOrder: ignore"), null);
  assert.equal(put('x = f("""a\nb""")'), null); // it would become part of the string
  assert.equal(put('x = f("""a\nb""")', 1), 'x = f("""a\nb""")  # anyorder: ignore');
  assert.equal(put("x = 1 + \\\n  f()"), null);
  assert.equal(put("x = 1", 7), null);
});
