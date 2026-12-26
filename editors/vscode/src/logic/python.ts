/**
 * As much of Python's lexical structure as the edits need: tokens, brackets, logical lines.
 * Text that does not scan cleanly gives null, and callers then offer no edit.
 */

export interface Token {
  type: "name" | "number" | "string" | "op" | "comment";
  text: string;
  start: number;
  end: number;
  /** 0-based line of the first character */
  line: number;
  /** For a bracket: index of its partner. Else -1. */
  match: number;
}

export interface LogicalLine {
  /** 0-based, inclusive */
  startLine: number;
  endLine: number;
  /** Column of the first token, tabs counted to multiples of 8 as Python does. */
  indent: number;
  /** Range in Source.tokens */
  from: number;
  to: number;
}

export interface Source {
  text: string;
  tokens: Token[];
  lines: LogicalLine[];
}

const NAME = /[\p{L}\p{Nl}_][\p{L}\p{Nl}\p{Mn}\p{Mc}\p{Nd}\p{Pc}]*/uy;
const NUMBER = /\d[\w.]*/y;
const STRING = /(?:[bBrRuUfFtT]{1,2})?('''|"""|'|")/y;
const PAIR: Record<string, string> = { ")": "(", "]": "[", "}": "{" };

export function scan(text: string): Source | null {
  const tokens: Token[] = [];
  const lines: LogicalLine[] = [];
  const open: number[] = [];
  let line = 0;
  let first = -1; // first token of the current logical line
  let pos = 0;

  const at = (re: RegExp) => {
    re.lastIndex = pos;
    return re.exec(text);
  };
  const push = (type: Token["type"], end: number) => {
    if (first < 0 && type !== "comment") first = tokens.length;
    tokens.push({ type, text: text.slice(pos, end), start: pos, end, line, match: -1 });
    pos = end;
  };
  const finish = () => {
    if (first < 0) return;
    const token = tokens[first];
    const from = text.lastIndexOf("\n", token.start - 1) + 1;
    lines.push({
      startLine: token.line, endLine: line, indent: width(text.slice(from, token.start)), from: first, to: tokens.length,
    });
    first = -1;
  };

  if (text.charCodeAt(0) === 0xfeff) pos = 1;
  while (pos < text.length) {
    const c = text[pos];
    if (c === "\n") {
      if (!open.length) finish();
      pos++;
      line++;
    } else if (c === " " || c === "\t" || c === "\r" || c === "\f") {
      pos++;
    } else if (c === "\\") {
      const next = /\\\r?\n/y;
      next.lastIndex = pos;
      if (!next.test(text)) return null;
      pos = next.lastIndex;
      line++;
    } else if (c === "#") {
      const end = text.indexOf("\n", pos);
      push("comment", end < 0 ? text.length : text[end - 1] === "\r" ? end - 1 : end);
    } else {
      const quote = at(STRING);
      if (quote) {
        const end = stringEnd(text, STRING.lastIndex, quote[1]);
        if (end < 0) return null;
        push("string", end);
        for (const ch of tokens[tokens.length - 1].text) if (ch === "\n") line++;
      } else if (at(NAME)) {
        push("name", NAME.lastIndex);
      } else if (at(NUMBER)) {
        push("number", NUMBER.lastIndex);
      } else {
        push("op", pos + 1);
        const index = tokens.length - 1;
        if (c === "(" || c === "[" || c === "{") open.push(index);
        else if (c in PAIR) {
          const partner = open.pop();
          if (partner === undefined || tokens[partner].text !== PAIR[c]) return null;
          tokens[partner].match = index;
          tokens[index].match = partner;
        }
      }
    }
  }
  if (open.length) return null;
  finish();
  return { text, tokens, lines };
}

function stringEnd(text: string, from: number, quote: string): number {
  for (let i = from; i < text.length; i++) {
    if (text[i] === "\\") {
      if (text[i + 1] === "\r" && text[i + 2] === "\n") i++;
      i++;
    } else if (text.startsWith(quote, i)) return i + quote.length;
    else if (text[i] === "\n" && quote.length === 1) return -1;
  }
  return -1;
}

function width(space: string): number {
  let n = 0;
  for (const c of space) n = c === "\t" ? n - (n % 8) + 8 : c === "\ufeff" ? n : n + 1;
  return n;
}

export function logicalLineAt(source: Source, line: number): LogicalLine | undefined {
  return source.lines.find((l) => l.startLine <= line && line <= l.endLine);
}

const KEYWORDS = new Set(
  ("False None True and as assert async await break class continue def del elif else except finally for from " +
    "global if import in is lambda nonlocal not or pass raise return try while with yield").split(" "),
);
export const isKeyword = (t: Token | undefined): boolean => t?.type === "name" && KEYWORDS.has(t.text);

/**
 * Index of the first token of the expression that ends right before `dot`: for the last dot of
 * `Path(a).b[0].iterdir` that is `Path`. -1 if it isn't plain names, calls and subscripts.
 */
export function receiverStart(tokens: Token[], dot: number): number {
  let i = dot - 1;
  for (;;) {
    const t = tokens[i];
    if (!t) return -1;
    if (t.text === ")" || t.text === "]") {
      i = t.match;
      const before = tokens[i - 1];
      const called = before && ((before.type === "name" && !isKeyword(before)) || before.text === ")" || before.text === "]");
      if (!called) return i;
      i--;
    } else if (t.type === "name" && !isKeyword(t)) {
      if (tokens[i - 1]?.text !== ".") return i;
      i -= 2;
    } else return -1;
  }
}
