/**
 * A result is about a statement as it was when the test ran. An Anchor follows that statement
 * while the document changes, and is live only as long as its text is the same.
 */
import { logicalLineAt, scan } from "./python";

export interface Change {
  startLine: number;
  startChar: number;
  endLine: number;
  endChar: number;
  text: string;
}

export interface Anchor {
  /** 0-based first line of the statement */
  start: number;
  /** The culprit line, counted from start */
  offset: number;
  /** The statement's lines without indentation */
  lines: string[];
  /** Characters of indentation of the first line now */
  indent: number;
  /** Characters of indentation of the culprit line now */
  column: number;
  /** The document had this statement once, so it can be found again wherever it went. */
  unique: boolean;
  live: boolean;
}

export const splitLines = (text: string): string[] => text.split(/\r\n|\n|\r/);

const indentOf = (line: string | undefined): number => (line === undefined ? 0 : line.length - line.trimStart().length);

/** Null if the document no longer has `source` at this line (0-based): the report is older. */
export function anchor(text: string, line: number, source: string): Anchor | null {
  const doc = splitLines(text);
  if (line < 0 || line >= doc.length || (source && doc[line].trim() !== source.trim())) return null;
  const scanned = scan(text);
  const statement = scanned ? logicalLineAt(scanned, line) : undefined;
  const start = statement?.startLine ?? line;
  const end = statement?.endLine ?? line;
  const lines = doc.slice(start, end + 1).map((l) => l.trim());
  return {
    start, offset: line - start, lines, indent: indentOf(doc[start]), column: indentOf(doc[line]),
    unique: places(doc, lines).length === 1, live: true,
  };
}

/** Where the anchor is after the changes of one event, given the text after all of them. */
export function follow(a: Anchor, changes: readonly Change[], text: string): Anchor {
  const doc = splitLines(text);
  let start = a.start;
  let indent = a.indent;
  for (const c of changes) {
    const added = splitLines(c.text).length - 1;
    const before = c.endLine < start || (c.endLine === start && c.endChar <= indent);
    if (before && c.endLine === start && c.startLine === start && !added) indent += c.text.length - (c.endChar - c.startChar);
    else if (before) start += added - (c.endLine - c.startLine);
    else if (c.startLine < start) start = c.startLine;
  }
  let live = matches(doc, start, a.lines);
  if (!live && a.unique) {
    const found = places(doc, a.lines);
    if (found.length === 1) {
      start = found[0];
      live = true;
    }
  }
  return { ...a, start, indent: indentOf(doc[start]), column: indentOf(doc[start + a.offset]), live };
}

const matches = (doc: string[], at: number, lines: string[]): boolean =>
  at >= 0 && at + lines.length <= doc.length && lines.every((l, i) => doc[at + i].trim() === l);

function places(doc: string[], lines: string[]): number[] {
  const out = [];
  for (let i = 0; i + lines.length <= doc.length; i++) if (matches(doc, i, lines)) out.push(i);
  return out;
}
