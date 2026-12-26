/** Edits that are right without knowing anything but the text. When in doubt there is none. */
import { isKeyword, receiverStart, scan, Source, Token } from "./python";

export interface TextEdit {
  start: number;
  end: number;
  text: string;
}

export interface QuickFix {
  title: string;
  edits: TextEdit[];
}

export interface Place {
  kind: string;
  /** 0-based */
  line: number;
  detail?: string;
}

/** The edit that gives the result a promised order, or null if it takes a human decision. */
export function orderFix(text: string, place: Place): QuickFix | null {
  // A library made the call on behalf of this line, so nothing on the line is the call itself.
  if (place.detail?.includes("(listed inside ")) return null;
  const source = scan(text);
  if (!source) return null;
  switch (place.kind) {
    case "fs.listdir":
      return moduleCall(source, place.line, "os", "listdir");
    case "fs.glob":
      return moduleCall(source, place.line, "glob", "glob");
    case "fs.iterdir":
      return iterdir(source, place.line);
    case "polars.group_by":
      return maintainOrder(source, place.line, "group_by");
    case "polars.unique":
      return maintainOrder(source, place.line, "unique");
    default:
      return null;
  }
}

const IGNORE = /#\s*anyorder:\s*ignore\b/i;

/** Appends `# anyorder: ignore` to the line, unless a comment can't go there. */
export function ignoreFix(text: string, line: number): QuickFix | null {
  const source = scan(text);
  if (!source) return null;
  const start = lineStart(text, line);
  if (start < 0) return null;
  let end = text.indexOf("\n", start);
  if (end < 0) end = text.length;
  while (end > start && /\s/.test(text[end - 1])) end--;
  const code = text.slice(start, end);
  if (!code || IGNORE.test(code)) return null;
  if (source.tokens.some((t) => t.type === "string" && t.start < end && t.end > end)) return null;
  const comment = source.tokens.some((t) => t.type === "comment" && t.end === end);
  if (code.endsWith("\\") && !comment) return null;
  return { title: "Ignore this line: # anyorder: ignore", edits: [{ start: end, end, text: "  # anyorder: ignore" }] };
}

function lineStart(text: string, line: number): number {
  let pos = 0;
  for (; line > 0; line--) {
    pos = text.indexOf("\n", pos) + 1;
    if (!pos) return -1;
  }
  return pos;
}

// -- sorted(...) ---------------------------------------------------------------------------

/** os.listdir(...) and glob.glob(...) return lists, so sorted() fits wherever they stand. */
function moduleCall(source: Source, line: number, module: string, func: string): QuickFix | null {
  const { tokens, text } = source;
  const imported = new RegExp(String.raw`^[ \t]*from[ \t]+${module}[ \t]+import[ \t(][^#;\n]*\b${func}\b(?![ \t]+as\b)`, "m");
  const bare = imported.test(text);
  const found: [number, number][] = [];
  tokens.forEach((t, i) => {
    if (t.line !== line || t.type !== "name" || [".", "def"].includes(tokens[i - 1]?.text)) return;
    const dotted = t.text === module && tokens[i + 1]?.text === "." && tokens[i + 2]?.text === func;
    const paren = dotted ? i + 3 : i + 1;
    if ((dotted || (bare && t.text === func)) && tokens[paren]?.text === "(") found.push([i, tokens[paren].match]);
  });
  return found.length === 1 ? wrapSorted(source, ...found[0]) : null;
}

/** Path.iterdir() returns an iterator, so sorted() fits only where any iterable will do. */
function iterdir(source: Source, line: number): QuickFix | null {
  const { tokens } = source;
  const names = tokens.flatMap((t, i) => (t.line === line && t.text === "iterdir" && tokens[i - 1]?.text === "." ? [i] : []));
  if (names.length !== 1) return null;
  const [name] = names;
  if (tokens[name + 1]?.text !== "(" || tokens[name + 2]?.text !== ")") return null;
  const start = receiverStart(tokens, name - 1);
  if (start < 0 || !takesAnyIterable(tokens, start, name + 2)) return null;
  return wrapSorted(source, start, name + 2);
}

function takesAnyIterable(tokens: Token[], start: number, end: number): boolean {
  const before = tokens[start - 1];
  const next = tokens[end + 1]?.text ?? "";
  if (next === "." || next === "[" || next === "(") return false;
  if (before?.text === "in") return !isAsyncLoop(tokens, start - 1);
  if (before?.text === "(") {
    const callee = tokens[start - 2];
    const plain = tokens[start - 3]?.text !== "." && ["list", "tuple", "enumerate"].includes(callee?.text);
    return plain && (next === ")" || next === ",");
  }
  return before?.text === "*" && ["[", ","].includes(tokens[start - 2]?.text);
}

function isAsyncLoop(tokens: Token[], from: number): boolean {
  for (let i = from - 1; i >= 0; i--) {
    if ([")", "]", "}"].includes(tokens[i].text)) i = tokens[i].match;
    else if (tokens[i].text === "for") return tokens[i - 1]?.text === "async";
    else if (["(", "[", "{"].includes(tokens[i].text)) return false;
  }
  return false;
}

function wrapSorted(source: Source, first: number, last: number): QuickFix | null {
  const { tokens, text } = source;
  const redefined = tokens.some(
    (t, i) => t.text === "sorted" && (["def", "as", "import"].includes(tokens[i - 1]?.text) ||
      (tokens[i + 1]?.text === "=" && tokens[i + 2]?.text !== "=")),
  );
  const already = tokens[first - 1]?.text === "(" && tokens[first - 2]?.text === "sorted";
  if (redefined || already) return null;
  const start = tokens[first].start;
  const end = tokens[last].end;
  const call = text.slice(start, end).replace(/\s*\n\s*/g, " ");
  return {
    title: `Sort it: sorted(${call.length > 50 ? `${call.slice(0, 47)}...` : call})`,
    edits: [{ start, end: start, text: "sorted(" }, { start: end, end, text: ")" }],
  };
}

// -- maintain_order=True -------------------------------------------------------------------

const POLARS = /^[ \t]*(?:import|from)[ \t]+polars\b/m;
// Their group_by and unique may end in Polars, but have other parameters.
const LOOKALIKES = /^[ \t]*(?:import|from)[ \t]+(?:narwhals|ibis|sqlframe|duckdb\.experimental)\b/m;

function maintainOrder(source: Source, line: number, method: string): QuickFix | null {
  const { tokens, text } = source;
  if (!POLARS.test(text) || LOOKALIKES.test(text)) return null;
  const calls = tokens.flatMap((t, i) =>
    t.line === line && t.text === method && tokens[i - 1]?.text === "." && tokens[i + 1]?.text === "(" ? [i + 1] : []);
  if (calls.length !== 1) return null;
  const open = calls[0];
  const args = topLevel(tokens, open);
  if (args.some((t) => t.text === "maintain_order" || t.text === "for")) return null;
  if (args.some((t, i) => t.text === "*" && args[i + 1]?.text === "*")) return null;
  if (method === "unique" && args.length && !keepsOneRow(args)) return null;

  const title = "Keep first-seen order: maintain_order=True";
  const last = args[args.length - 1];
  if (!last) return { title, edits: [insert(tokens[open].end, "maintain_order=True")] };
  if (last.text !== ",") return { title, edits: [insert(last.end, ", maintain_order=True")] };
  const start = text.lastIndexOf("\n", last.start) + 1;
  const indent = /^[ \t]*/.exec(text.slice(start))![0];
  const newline = text[start - 2] === "\r" ? "\r\n" : "\n";
  const ownLine = tokens[tokens[open].match].line > last.line;
  return { title, edits: [insert(last.end, ownLine ? `${newline}${indent}maintain_order=True,` : " maintain_order=True")] };
}

const insert = (at: number, text: string): TextEdit => ({ start: at, end: at, text });

/** The tokens between a bracket and its partner, with nested brackets but not what is in them. */
function topLevel(tokens: Token[], open: number): Token[] {
  const out: Token[] = [];
  for (let i = open + 1; i < tokens[open].match; i++) {
    if (tokens[i].type !== "comment") out.push(tokens[i]);
    if (tokens[i].match > i) {
      i = tokens[i].match;
      out.push(tokens[i]);
    }
  }
  return out;
}

/** With a subset, keep="any" may still pick another of the duplicate rows. */
function keepsOneRow(args: Token[]): boolean {
  return args.some((t, i) =>
    t.text === "keep" && !isKeyword(t) && args[i + 1]?.text === "=" && /^["'](first|last|none)["']$/.test(args[i + 2]?.text ?? ""));
}
