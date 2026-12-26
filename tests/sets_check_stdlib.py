"""Rewrite every file under the given directories (default: the standard library) and check it.

Run by hand: python tests/sets_check_stdlib.py [DIR...]
For each file: the rewritten tree compiles, and each code object has the same names, variables,
flags and line numbers as the original.
"""

import ast
import sys
import sysconfig
import time
import types
import warnings
from importlib.util import decode_source
from pathlib import Path

from anyorder import _rewrite


def codes(code):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from codes(const)


def facts(code):
    lines = {line for _, _, line in code.co_lines() if line}
    return code.co_name, code.co_firstlineno, code.co_varnames, code.co_freevars, code.co_cellvars, code.co_flags, lines


def differences(source, filename):
    """(was it rewritten, how the compiled code differs beyond the helper calls)."""
    before = compile(source, filename, "exec", dont_inherit=True)
    tree = ast.parse(source, filename)
    if not _rewrite.transform(tree, decode_source(source)):
        return False, []
    after = compile(tree, filename, "exec", dont_inherit=True)
    old, new = list(codes(before)), list(codes(after))
    if len(old) != len(new):
        return True, [f"{len(old)} code objects became {len(new)}"]
    return True, [
        f"{a.co_qualname if hasattr(a, 'co_qualname') else a.co_name}: {x - y if isinstance(x, set) else x} -> {y - x if isinstance(y, set) else y}"
        for a, b in zip(old, new)
        for x, y in zip(facts(a), facts(b))
        if x != y and not (isinstance(x, set) and _harmless(source, x, y))
    ]


def _harmless(source, before, after):
    """The peephole optimizer drops the line entry of some jumps, depending on code size."""
    lines = decode_source(source).split("\n")
    return all(lines[n - 1].split("#")[0].strip() in ("break", "continue", "else:", "try:", "pass") for n in before ^ after)


def main(roots):
    warnings.simplefilter("ignore")
    files = rewritten = bad = 0
    start = time.perf_counter()
    for path in sorted(p for root in roots for p in Path(root).rglob("*.py")):
        source = path.read_bytes()
        try:
            compile(source, str(path), "exec", dont_inherit=True)
        except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError):
            continue
        files += 1
        changed, found = differences(source, str(path))
        rewritten += changed
        if found:
            bad += 1
            print(path, *found[:3], sep="\n   ")
    print(f"{files} files, {rewritten} rewritten, {bad} differ, {time.perf_counter() - start:.0f} s")
    return bad


if __name__ == "__main__":
    sys.exit(bool(main(sys.argv[1:] or [sysconfig.get_path("stdlib")])))
