/** Reading the JSON of `anyorder test --format json` and `pytest --anyorder-json`. */
import { topicFor } from "./explain";

export interface Culprit {
  kind: string;
  /** Absolute, or relative to the folder the command ran in. */
  file: string;
  /** 1-based */
  line: number;
  source: string;
  detail: string;
  fix: string;
  before: string[];
  after: string[];
  maxItems: number;
}

export interface Finding {
  target: string;
  culprits: Culprit[];
  error: string;
  confirmed: boolean;
  repro: string;
  note: string;
  statement: string;
}

export interface Report {
  findings: Finding[];
  checked: number;
  untouched: number;
  skipped: Record<string, string>;
}

/** One order dependency: the lines, and every test that breaks because of them. */
export interface Cause {
  culprits: Culprit[];
  findings: Finding[];
}

export const EMPTY: Report = { findings: [], checked: 0, untouched: 0, skipped: {} };

type Json = Record<string, unknown>;

const isObject = (v: unknown): v is Json => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string => (typeof v === "string" ? v : "");
const num = (v: unknown): number => (typeof v === "number" && Number.isFinite(v) ? v : 0);
const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);

/** Throws an Error with a message for people if the text is no Anyorder report. */
export function parseReport(text: string): Report {
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error("This is not valid JSON.");
  }
  if (!isObject(data) || !Array.isArray(data.findings)) throw new Error("This is not an Anyorder report.");
  if (num(data.version) > 1) {
    throw new Error(`The report has version ${num(data.version)}. This extension reads version 1; update it.`);
  }
  const skipped: Record<string, string> = {};
  if (isObject(data.skipped)) for (const [k, v] of Object.entries(data.skipped)) skipped[k] = str(v);
  return {
    findings: data.findings.filter(isObject).map(finding),
    checked: num(data.checked),
    untouched: num(data.untouched),
    skipped,
  };
}

function finding(data: Json): Finding {
  const culprits = (Array.isArray(data.culprits) ? data.culprits : []).filter(isObject).map(culprit);
  const usable = culprits.filter((c) => c.file && c.line >= 1);
  return {
    target: str(data.target),
    culprits: usable,
    error: str(data.error),
    confirmed: data.confirmed !== false,
    repro: str(data.repro),
    note: str(data.note),
    statement: str(data.statement) || statement(usable),
  };
}

function culprit(data: Json): Culprit {
  const before = strings(data.before);
  return {
    kind: str(data.kind),
    file: str(data.file),
    line: Math.floor(num(data.line)),
    source: str(data.source),
    detail: str(data.detail),
    fix: str(data.fix),
    before,
    after: strings(data.after),
    maxItems: Math.max(num(data.max_items), before.length),
  };
}

/** Reports written by the pytest plugin itself have no statement. Mirrors output.statement. */
function statement(culprits: Culprit[]): string {
  const subjects = [...new Set(culprits.map((c) => topicFor(c.kind).subject))];
  let clause = "results of unspecified order arrive";
  if (culprits.length === 1) clause = `${subjects[0]} arrive`;
  else if (subjects.length === 1) clause = `the results of these ${culprits.length} lines, together, arrive`;
  else if (subjects.length) clause = `these ${culprits.length} results, together, arrive`;
  return `Passes normally, fails when ${clause} in another order.`;
}

export function causes(findings: Finding[]): Cause[] {
  const groups = new Map<string, Cause>();
  for (const f of findings) {
    if (!f.culprits.length) continue;
    const key = JSON.stringify(f.culprits.map((c) => `${c.kind}@${c.file}:${c.line}`).sort());
    const group = groups.get(key);
    if (group) group.findings.push(f);
    else groups.set(key, { culprits: f.culprits, findings: [f] });
  }
  return [...groups.values()];
}

export const samePlace = (a: Culprit, b: Culprit): boolean =>
  a.kind === b.kind && a.file === b.file && a.line === b.line;

/** The same report with every culprit on the line that `lineNow` gives. */
export function moved(report: Report, lineNow: (c: Culprit) => number): Report {
  const findings = report.findings.map((f) => ({ ...f, culprits: f.culprits.map((c) => ({ ...c, line: lineNow(c) })) }));
  return { ...report, findings };
}

/**
 * The state after a run that covered only `scope`, a node id such as "tests/a.py" or
 * "tests/a.py::test_b". Null means that the run covered everything.
 */
export function merge(old: Report, fresh: Report, scope: string | null): Report {
  if (scope === null) return fresh;
  return { ...fresh, findings: [...old.findings.filter((f) => !covers(scope, f.target)), ...fresh.findings] };
}

export function covers(scope: string, target: string): boolean {
  const [scopeFile, ...scopeNames] = scope.split("::");
  const [file, ...names] = target.split("::");
  // Pytest names files from its root folder, which can be below the folder it ran in.
  if (scopeFile !== file && !scopeFile.endsWith(`/${file}`)) return false;
  return scopeNames.every((s, i) => names[i] === s || (i === names.length - 1 && !!names[i]?.startsWith(`${s}[`)));
}

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function summary(report: Report): string {
  const n = causes(report.findings).length;
  const skipped = Object.keys(report.skipped).length;
  const parts = [];
  if (n) {
    parts.push(`${count(n, "order dependency", "order dependencies")} in ${count(report.findings.length, "test")}`);
  } else if (report.checked) parts.push("No order dependency found");
  else if (report.untouched && !skipped) return "Nothing to shuffle: the tests met no result of unspecified order.";
  else parts.push("Nothing was shuffled");
  parts.push(`${count(report.checked, "test")} checked`);
  if (skipped) parts.push(`${skipped} not checked`);
  return `${parts.join("; ")}.`;
}
