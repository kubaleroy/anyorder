/** What the editor shows for a culprit. Plain data; extension.ts turns it into vscode objects. */
import { topicFor } from "./explain";
import { Cause, Culprit } from "./report";

const CONTROL = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g;
const clean = (s: string) => s.replace(CONTROL, "\ufffd");
const cut = (s: string, n: number) => (s.length <= n ? s : `${s.slice(0, n - 3)}...`);

/** As many whole items as fit, then how many there are in all. */
export function sample(items: string[], total: number, room = 100): string {
  const tail = `, ... (${Math.max(total, items.length)} items)`;
  for (let n = items.length; n > 0; n--) {
    const text = items.slice(0, n).join(", ") + (n < total ? tail : "");
    if (text.length <= room || n === 1) return clean(cut(text, room + tail.length));
  }
  return "";
}

export function message(culprit: Culprit, cause: Cause): string {
  const [first] = cause.findings;
  const lines = [first.statement];
  if (culprit.before.length && culprit.after.length) {
    lines.push(`Before: ${sample(culprit.before, culprit.maxItems)}`, `After: ${sample(culprit.after, culprit.maxItems)}`);
  }
  if (culprit.detail) lines.push(`${culprit.kind.startsWith("sql") ? "SQL" : "Detail"}: ${cut(culprit.detail, 300)}`);
  if (culprit.fix) lines.push(`Fix: ${culprit.fix}`);
  if (!first.confirmed) lines.push("Not confirmed: a rerun did not give a clear answer.");
  if (first.note) lines.push(`Note: ${cut(first.note, 300)}`);
  return lines.map(clean).join("\n");
}

const MAX_TESTS = 10;

/** The tests that break, each with its error. */
export function breaking(cause: Cause): { target: string; message: string }[] {
  const out = cause.findings.slice(0, MAX_TESTS).map((f) => ({
    target: f.target,
    message: clean(cut(`Breaks ${f.target}${f.error ? `: ${f.error}` : ""}`, 300)),
  }));
  const more = cause.findings.length - out.length;
  if (more) out[out.length - 1].message += ` (and ${more} more)`;
  return out;
}

/** The same text as `anyorder explain KIND`, as Markdown. All of it is ours, none is from the report. */
export function hover(kind: string): string {
  const t = topicFor(kind);
  const title = t.title[0].toUpperCase() + t.title.slice(1);
  const block = (code: string) => `\`\`\`python\n${code}\n\`\`\``;
  return [
    `**${escape(title)}**`, escape(t.why), "Depends on the order:", block(t.bad), "Does not:", block(t.good),
  ].join("\n\n");
}

const escape = (s: string) => s.replace(/[\\`*_{}[\]<>#|~]/g, "\\$&");
