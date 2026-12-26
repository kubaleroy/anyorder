/** Between places in a test file and pytest node ids. */
import { scan } from "./python";

interface Definition {
  names: string[];
  isClass: boolean;
  /** 0-based: first decorator, the def itself, last line of the body */
  from: number;
  line: number;
  to: number;
}

/** Classes, and functions outside of functions. */
function definitions(text: string): Definition[] {
  const source = scan(text);
  if (!source) return [];
  const out: Definition[] = [];
  const stack: { indent: number; def: Definition }[] = [];
  let decorator = -1;
  for (const l of source.lines) {
    while (stack.length && stack[stack.length - 1].indent >= l.indent) stack.pop();
    for (const s of stack) s.def.to = l.endLine;
    const words = source.tokens.slice(l.from, l.from + 3).map((t) => t.text);
    if (words[0] === "@") {
      if (decorator < 0) decorator = l.startLine;
      continue;
    }
    if (words[0] === "async") words.shift();
    const from = decorator < 0 ? l.startLine : decorator;
    decorator = -1;
    if (words[0] !== "def" && words[0] !== "class") continue;
    const parent = stack[stack.length - 1]?.def;
    const def = {
      names: [...(parent?.names ?? []), words[1]], isClass: words[0] === "class", from, line: l.startLine, to: l.endLine,
    };
    if (!parent || parent.isClass) out.push(def);
    stack.push({ indent: l.indent, def });
  }
  return out;
}

/** "test_a", "TestB::test_c" or, on a class but in none of its tests, "TestB". */
export function testAt(text: string, line: number): string | null {
  const around = definitions(text).filter((d) => d.from <= line && line <= d.to);
  const inner = around[around.length - 1];
  if (!inner) return null;
  if (!inner.isClass && inner.names[inner.names.length - 1].startsWith("test")) return inner.names.join("::");
  const cls = [...around].reverse().find((d) => d.isClass);
  return cls && /^Test|Tests?$|TestCase$/.test(cls.names[cls.names.length - 1]) ? cls.names.join("::") : null;
}

/** "tests/a.py::TestB::test_c[x::y]" -> file and names, without the parameters. */
export function splitNodeId(id: string): { file: string; names: string[] } {
  const bracket = id.indexOf("[", id.indexOf("::"));
  const [file, ...names] = (id.includes("::") && bracket >= 0 ? id.slice(0, bracket) : id).split("::");
  return { file, names };
}

/** 0-based line of the test's def, or 0 if it's inherited or generated. */
export function lineOfTest(text: string, names: string[]): number {
  const wanted = names.join("::");
  return definitions(text).findLast((d) => d.names.join("::") === wanted)?.line ?? 0;
}
