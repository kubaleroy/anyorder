"""Source transformer: routes every place that observes the order of a set through a helper.

Purely static. `list(s)` becomes `list(__anyorder__.arg(list, s, info))` and so on, where
`__anyorder__` is `anyorder.adapters.sets`, which decides at run time whether the value is a
set and whether an engine is active. No statement is added except one import, and new nodes
take the position of the code they wrap, so line numbers and carets in tracebacks stay the same.

Not rewritten, because the order cannot be seen or need not matter:
- any, all, len, set, frozenset, and sorted, min and max without a key, on a set;
- a set comprehension, or a comprehension given directly to one of those, over a set, if
  nothing in it could have a side effect;
- annotations, which `from __future__ import annotations` turns into text.
"""

from __future__ import annotations

import ast
import re
import string
from typing import Any, Sequence

HELPER = "__anyorder__"
HELPER_MODULE = "anyorder.adapters.sets"

# Callables whose positional arguments, from the given index on, are iterated in order.
# The runtime checks that the name really is this builtin or library function.
FIRST = {
    "list", "tuple", "dict", "enumerate", "sum", "deque", "Counter", "OrderedDict", "accumulate",
    "islice", "combinations", "combinations_with_replacement", "permutations", "cycle", "batched",
    "pairwise", "groupby",
}  # fmt: skip
SECOND = {"filter", "reduce", "starmap", "takewhile", "dropwhile", "filterfalse"}
KEYED = {"sorted": 0, "min": 0, "max": 0, "nlargest": 1, "nsmallest": 1}  # ties, with a key only
MANY = {"zip": 0, "map": 1, "chain": 0, "product": 0, "zip_longest": 0}
SHOWN = {"str", "repr", "ascii", "print", "format"}
LIBRARY_ROOTS = {"itertools", "it", "collections", "functools", "heapq"}
POOL_METHODS = {"map", "imap", "imap_unordered", "map_async", "starmap", "starmap_async"}
ORDER_FREE = {"any", "all", "len", "set", "frozenset", "sorted", "min", "max"}

_PURE_CALLS = {"isinstance", "issubclass", "len", "str", "int", "float", "abs", "type", "id", "ord", "chr", "bool"}
_SET_OPS = (ast.Sub, ast.BitOr, ast.BitAnd, ast.BitXor)
_SET_BUILDERS = {"union", "difference", "intersection", "symmetric_difference"}
_SET_METHODS = _SET_BUILDERS | {
    "add", "discard", "remove", "clear", "update", "difference_update", "intersection_update",
    "symmetric_difference_update", "issubset", "issuperset", "isdisjoint",
}  # fmt: skip
_BORROWING_METHODS = (_SET_METHODS - {"add", "remove", "discard"}) | {"join", "extend", "extendleft", "fromkeys"}
_STORING_METHODS = {"add", "append", "appendleft", "insert", "put", "get", "setdefault", "discard", "remove"}
_LIST_METHODS = {"append", "appendleft", "insert", "popleft", "extend", "extendleft", "sort", "popitem"}
# Names that never return a set (if shadowed by something that does, the site is just missed).
_NEVER_SETS = {
    "range", "sorted", "list", "tuple", "dict", "enumerate", "zip", "map", "filter", "reversed",
    "str", "repr", "bytes", "len", "int", "float", "sum", "open", "iter", "input", "vars", "dir",
}  # fmt: skip
_NEVER_SET_METHODS = {
    "items", "values", "split", "rsplit", "splitlines", "readlines", "strip", "lower", "upper",
    "replace", "format", "join", "encode", "decode", "glob", "rglob", "iterdir", "most_common",
}  # fmt: skip
_KNOWN_CALLS = (
    FIRST | SECOND | set(KEYED) | set(MANY) | SHOWN | ORDER_FREE | _PURE_CALLS
    | {"iter", "next", "hash", "callable", "hasattr", "getattr", "setattr"}
)  # fmt: skip
_IGNORE = re.compile(r"#\s*anyorder:\s*ignore\b", re.I)
_SPEC = re.compile(r"%(?:(%)|(\([^)]*\))?[#0\- +]*(\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?(.))", re.S)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_NO_SETS = tuple(
    getattr(ast, name)
    for name in ("Constant", "JoinedStr", "TemplateStr", "List", "Tuple", "Dict", "ListComp",
                 "DictComp", "GeneratorExp", "Lambda", "Compare")
    if hasattr(ast, name)
)  # fmt: skip


def transform(tree: ast.Module, text: str) -> bool:
    """Rewrite `tree` in place. Return whether anything changed.

    If the rewriting stops halfway (say, on an expression nested too deeply) the tree is still
    valid and equivalent, only with fewer places covered.
    """
    # Split on "\n" only: str.splitlines also splits on form feeds, which the parser does not.
    rewriter = _Rewriter(re.split(r"\r\n|\r|\n", text))
    try:
        rewriter.run(tree)
    except Exception:
        pass
    if rewriter.changed:
        _insert_import(tree)
    return rewriter.changed


def _insert_import(tree: ast.Module) -> None:
    at = 0
    for at, stmt in enumerate(tree.body):
        docstring = at == 0 and isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
        if not docstring and not (isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__"):
            break
    first = tree.body[at]
    line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
    node = ast.Import(names=[ast.alias(name=HELPER_MODULE, asname=HELPER)])
    for part in (node, node.names[0]):
        part.lineno = part.end_lineno = line
        part.col_offset = part.end_col_offset = 0
    tree.body.insert(at, node)


# -- what an expression can be ---------------------------------------------------------------


def dotted(node: ast.AST) -> "str | None":
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def _may_be_set(node: ast.expr) -> bool:
    if isinstance(node, _NO_SETS):
        return False
    if isinstance(node, ast.Set):
        return len(node.elts) > 1 or isinstance(node.elts[0], ast.Starred)
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id not in _NEVER_SETS
        if isinstance(func, ast.Attribute):
            return func.attr not in _NEVER_SET_METHODS
    return True


def _is_fresh_set(node: "ast.expr | None") -> bool:
    """Whether the value, if it is a set, was made by this very expression."""
    if isinstance(node, (ast.Set, ast.SetComp)):
        return True
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, _SET_OPS)
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in ("set", "frozenset")
        return isinstance(func, ast.Attribute) and func.attr in _SET_BUILDERS
    return False


def _is_pure(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
            return False
        if isinstance(sub, ast.Call) and not (isinstance(sub.func, ast.Name) and sub.func.id in _PURE_CALLS):
            return False
    return True


# -- what a scope does with its names --------------------------------------------------------


class _Scope:
    """Facts about one outermost function (nested ones included), or the module level.

    passed: name -> callees that were handed the value and may have read its natural order in
        code that is not rewritten. The runtime then does not start shuffling that set here.
    listlike: names used as only a list, deque or dict can be, so `.pop()` need not be wrapped.
    methods: name -> its methods that are called. They may read the sets that are its attributes.
    private: local names that hold only sets made here and that no other code gets to see.
    """

    def __init__(self, root: ast.AST) -> None:
        self.passed: dict[str, list[str]] = {}
        self.methods: dict[str, list[str]] = {}
        self.listlike: set[str] = set()
        self._made: set[str] = set()
        self._leaked: set[str] = set()
        self._parents: dict[ast.AST, ast.AST] = {}
        self._pytest_calls: list[ast.Call] = []
        self._pytest_funcs: dict[str, list[ast.expr]] = {}
        is_module = isinstance(root, ast.Module)
        todo: list[ast.AST] = [root]
        while todo:
            node = todo.pop()
            for child in ast.iter_child_nodes(node):
                if is_module and isinstance(child, _FUNCTIONS):
                    continue
                if not isinstance(child, (ast.expr_context, ast.operator, ast.cmpop)):
                    self._parents[child] = node
                    todo.append(child)
            self._look(node)
        for call in self._pytest_calls:
            for func in self._pytest_funcs.get(call.func.id, [call.func]):  # type: ignore[attr-defined]
                self._look_call(call, func)
        self.private = set() if is_module else self._made - self._leaked
        self._parents.clear()

    def _look(self, node: ast.AST) -> None:
        if isinstance(node, ast.Name):
            fine = self._borrowed(node) if isinstance(node.ctx, ast.Load) else self._makes(node)
            if not fine:
                self._leaked.add(node.id)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id.startswith("@py_assert"):
                self._pytest_calls.append(node)  # f = x.method; f(...), see _visit_name_call
            else:
                self._look_call(node, node.func)
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Slice) for t in node.targets):
                self._note_passed(node.value, "?")  # a[:] = s reads s, and only a knows how
            if isinstance(node.value, ast.Attribute):
                self._pytest_funcs.setdefault(dotted(node.targets[0]) or "", []).append(node.value)
            elif not _may_be_set(node.value) and not isinstance(node.value, ast.Constant):
                self._note_listlike(node.targets[0])
        elif isinstance(node, (ast.Dict, ast.List)):
            # Who gets the container may read the set in it: json.dumps({"tags": s}, default=list).
            for part in node.values if isinstance(node, ast.Dict) else node.elts:
                self._note_passed(part, "?")
        elif isinstance(node, ast.Subscript):
            self._note_listlike(node.value)
        elif isinstance(node, ast.Attribute):
            if node.attr in _LIST_METHODS:
                self._note_listlike(node.value)
        elif isinstance(node, ast.arg):
            self._leaked.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            self._leaked.update(node.names)
        elif isinstance(node, ast.alias):
            self._leaked.add(node.asname or node.name)
        else:  # except ... as name, case ... as name, def name, class name
            name = getattr(node, "name", None)
            if isinstance(name, str):
                self._leaked.add(name)

    def _note_listlike(self, node: ast.expr) -> None:
        name = dotted(node)
        if name:
            self.listlike.add(name)

    def _note_passed(self, node: ast.expr, callee: str) -> None:
        name = dotted(node)
        if name and callee not in self.passed.setdefault(name, []):
            self.passed[name].append(callee)

    def _look_call(self, node: ast.Call, func: ast.expr) -> None:
        callee = dotted(func) or "?"
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id not in ("self", "cls"):
                self.methods.setdefault(func.value.id, []).append(callee)
            if func.attr == "pop" and node.args:
                self._note_listlike(func.value)
            known = func.attr in _BORROWING_METHODS or func.attr in _STORING_METHODS or func.attr.startswith("assert")
            known = known or func.attr in POOL_METHODS
            known = known or (callee.split(".")[0] in LIBRARY_ROOTS and func.attr in _KNOWN_CALLS)
        else:
            known = callee in _KNOWN_CALLS
        if known or callee.split(".")[0] in ("self", "cls", "@pytest_ar", "@py_builtins"):
            return
        todo: list[ast.expr] = [*node.args, *(k.value for k in node.keywords)]
        while todo:
            arg = todo.pop()
            if isinstance(arg, (ast.List, ast.Tuple)):
                todo.extend(arg.elts)
            elif isinstance(arg, ast.Dict):
                todo.extend(arg.values)
            else:
                self._note_passed(arg, callee)

    def _makes(self, node: ast.Name) -> bool:
        parent = self._parents.get(node)
        if isinstance(parent, ast.Assign):
            made = len(parent.targets) == 1 and _is_fresh_set(parent.value)
        elif isinstance(parent, ast.AnnAssign):
            made = _is_fresh_set(parent.value)
        elif isinstance(parent, ast.AugAssign):
            return isinstance(parent.op, _SET_OPS)
        else:
            return isinstance(node.ctx, ast.Del)
        if made:
            self._made.add(node.id)
        return made

    def _borrowed(self, node: ast.expr) -> bool:
        """Whether this use neither keeps the value nor shows it to unknown code."""
        parent = self._parents.get(node)
        if isinstance(parent, ast.BoolOp):
            return self._borrowed(parent)
        if isinstance(parent, (ast.FormattedValue, ast.Compare, ast.BinOp, ast.UnaryOp, ast.AugAssign, ast.Starred)):
            return True
        if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            return parent.test is node
        if isinstance(parent, (ast.For, ast.comprehension)):
            return parent.iter is node
        if isinstance(parent, ast.Attribute):
            call = self._parents.get(parent)
            return isinstance(call, ast.Call) and call.func is parent and parent.attr in _SET_METHODS | {"pop"}
        if isinstance(parent, ast.Call) and parent.func is not node:
            func = parent.func
            if isinstance(func, ast.Attribute):
                return func.attr in _BORROWING_METHODS
            return isinstance(func, ast.Name) and func.id in _KNOWN_CALLS - {"setattr", "getattr"}
        return False


# -- the rewriter ----------------------------------------------------------------------------


class _Rewriter(ast.NodeTransformer):
    def __init__(self, lines: Sequence[str]) -> None:
        self.lines = lines
        self.changed = False
        self.ignored = {i for i, line in enumerate(lines, 1) if _IGNORE.search(line)}
        self._pytest_names: dict[str, str] = {}  # what pytest's variables hold at this point: @py_assert1 = x.tags
        self._order_free: set[ast.AST] = set()  # comprehensions whose own order cannot be seen

    def run(self, tree: ast.Module) -> None:
        self.scope = self.module = _Scope(tree)
        self.generic_visit(tree)

    # building nodes

    def _skip(self, *nodes: ast.AST) -> bool:
        if not self.ignored:
            return False
        return any(self.ignored.intersection(range(n.lineno, (n.end_lineno or n.lineno) + 1)) for n in nodes)

    def _text(self, node: ast.expr) -> str:
        """The source of a short one-line expression, else a placeholder."""
        if node.lineno == node.end_lineno and node.lineno <= len(self.lines):
            raw = self.lines[node.lineno - 1].encode("utf-8", "surrogatepass")
            text = raw[node.col_offset : node.end_col_offset].decode("utf-8", "replace")
            if 0 < len(text) <= 60:
                return text
        return "..."

    def _info(self, value: ast.expr, line: int, fix: str = "") -> "tuple[Any, ...]":
        """What the runtime needs: line, suggested fix, callees that may have read the set."""
        name = dotted(value) or ""
        name = self._pytest_names.get(name, name)
        passed = list(self.scope.passed.get(name, ()))
        owner = name.partition(".")[0]
        if owner != name:  # json.dumps(order) and order.to_json() may read order.tags
            passed += self.scope.passed.get(owner, []) + self.scope.methods.get(owner, [])
        return (line, fix or f"sort it: sorted({self._text(value)})", tuple(dict.fromkeys(passed)) or None)

    def _helper(self, name: str, at: ast.expr, *args: ast.expr, info: Any) -> ast.Call:
        self.changed = True

        def put(node: Any) -> Any:
            return ast.copy_location(node, at)

        func = put(ast.Attribute(value=put(ast.Name(id=HELPER, ctx=ast.Load())), attr=name, ctx=ast.Load()))
        # The compiler moves a method call to the line on which the method's name ends.
        func.end_lineno, func.end_col_offset = func.lineno, func.col_offset
        return put(ast.Call(func=func, args=[*args, put(ast.Constant(value=info))], keywords=[]))

    def _iterated(self, node: ast.expr, line: "int | None" = None, visit: bool = True) -> ast.expr:
        """Wrap an expression that is iterated right here."""
        wrap = _may_be_set(node) and not self._skip(node)
        info = self._info(node, line or node.lineno) if wrap else None
        if visit:
            node = self.visit(node)
        return self._helper("it", node, node, info=info) if wrap else node

    # scopes

    def _visit_function(self, node: Any) -> ast.AST:
        outer, self.scope = self.scope, self.scope if self.scope is not self.module else _Scope(node)
        try:
            for name in ("decorator_list", "body"):
                part = getattr(node, name, None)
                if isinstance(part, list):
                    self._visit_list(part)
                elif part is not None:
                    setattr(node, name, self.visit(part))
            self._visit_list(node.args.defaults)
            self._visit_list(node.args.kw_defaults)
        finally:
            self.scope = outer
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _visit_function

    def _visit_list(self, nodes: "list[Any]") -> None:
        for i, node in enumerate(nodes):
            if node is not None:
                nodes[i] = self.visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        for part in (node.decorator_list, node.bases, node.keywords, node.body):
            self._visit_list(part)
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        node.target = self.visit(node.target)
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    def visit_TypeAlias(self, node: ast.AST) -> ast.AST:
        return node

    # iteration

    def visit_For(self, node: ast.For) -> ast.AST:
        skip = bool(self.ignored) and not self.ignored.isdisjoint(range(node.lineno, node.iter.lineno + 1))
        node.target = self.visit(node.target)
        node.iter = self.visit(node.iter) if skip else self._iterated(node.iter)
        self._visit_list(node.body)
        self._visit_list(node.orelse)
        return node

    def _visit_comprehension(self, node: Any) -> ast.AST:
        free = node in self._order_free or (isinstance(node, ast.SetComp) and _is_pure(node))
        for gen in node.generators:
            if free or gen.is_async:
                gen.iter = self.visit(gen.iter)
            else:
                gen.iter = self._iterated(gen.iter)
            gen.target = self.visit(gen.target)
            self._visit_list(gen.ifs)
        for name in ("elt", "key", "value"):
            part = getattr(node, name, None)
            if part is not None:
                setattr(node, name, self.visit(part))
        return node

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _visit_comprehension

    def visit_YieldFrom(self, node: ast.YieldFrom) -> ast.AST:
        node.value = self._iterated(node.value)
        return node

    def visit_Starred(self, node: ast.Starred) -> ast.AST:
        node.value = self._iterated(node.value) if isinstance(node.ctx, ast.Load) else self.visit(node.value)
        return node

    def visit_Set(self, node: ast.Set) -> ast.AST:
        for i, elt in enumerate(node.elts):
            if isinstance(elt, ast.Starred):
                elt.value = self.visit(elt.value)
            else:
                node.elts[i] = self.visit(elt)
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.AST:
        unpacks = all(isinstance(t, (ast.Tuple, ast.List)) for t in node.targets)
        # `(x,) = s` and `a, = s` ask for the only item, so there is no order.
        if unpacks and any(_takes_many(t) for t in node.targets):
            node.value = self._iterated(node.value)
        else:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.startswith("@py_assert"):
                self._pytest_names[target.id] = dotted(node.value) or target.id
            node.value = self.visit(node.value)
        self._visit_list(node.targets)
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        wrap = (
            isinstance(node.op, ast.Add) and isinstance(node.target, ast.Name)
            and _is_fresh_set(node.value) and _may_be_set(node.value) and not self._skip(node)
        )  # fmt: skip
        info = self._info(node.value, node.lineno) if wrap else None
        node.value, node.target = self.visit(node.value), self.visit(node.target)
        if wrap:
            target = ast.copy_location(ast.Name(id=node.target.id, ctx=ast.Load()), node.value)
            node.value = self._helper("added", node.value, target, node.value, info=info)
        return node

    # text

    def _shown(self, node: ast.expr) -> bool:
        """Whether to shuffle the text of this set.

        Library code (logging, dataclass reprs, str(exception)) formats a set in its natural
        order, and correct tests compare such text with their own. So only sets that no other
        code can have seen are shown shuffled.
        """
        if self.scope is self.module and isinstance(node, ast.Name):
            return False
        private = isinstance(node, ast.Name) and node.id in self.scope.private
        return (private or _is_fresh_set(node)) and _may_be_set(node) and not self._skip(node)

    def _show(self, node: ast.expr) -> ast.expr:
        info = self._info(node, node.lineno, "format sorted(...) of the set, not the set itself")
        return self._helper("shown", node, self.visit(node), info=info)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> ast.AST:
        # A set rejects a format spec, unless it was converted to a string first.
        if (node.format_spec is None or node.conversion != -1) and self._shown(node.value):
            node.value = self._show(node.value)
        else:
            node.value = self.visit(node.value)
        if node.format_spec is not None:
            node.format_spec = self.visit(node.format_spec)
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        if isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            specs = [m for m in _SPEC.finditer(node.left.value) if not m[1]]
            if specs and all(m[4] in "sra" and m[2] is None and m[3] != "*" for m in specs):
                if isinstance(node.right, ast.Tuple):
                    self._show_or_visit(node.right.elts)
                elif self._shown(node.right):
                    node.right = self._show(node.right)
                else:
                    node.right = self.visit(node.right)
                return node
        return self.generic_visit(node)

    def _show_or_visit(self, nodes: "list[ast.expr]") -> None:
        for i, node in enumerate(nodes):
            nodes[i] = self._show(node) if self._shown(node) else self.visit(node)

    # calls

    def visit_Call(self, node: ast.Call) -> ast.AST:
        func = node.func
        if isinstance(func, ast.Name):
            return self._visit_name_call(node, func.id)
        if isinstance(func, ast.Attribute):
            return self._visit_method_call(node, func)
        return self.generic_visit(node)

    def _visit_name_call(self, node: ast.Call, name: str) -> ast.AST:
        args = node.args
        self._visit_list(node.keywords)
        if name in ORDER_FREE and len(args) == 1 and not node.keywords:
            if isinstance(args[0], (ast.GeneratorExp, ast.ListComp)) and _is_pure(args[0]):
                self._order_free.add(args[0])
            elif self._is_plain_copy(args[0]):  # sorted(list(s))
                inner = args[0].args  # type: ignore[attr-defined]
                self._visit_list(inner)
                return node
        if name.startswith("@py_assert"):
            # pytest splits `", ".join(s)` in an assert into f = ", ".join; f(s).
            return self._wrap_callee(node, args)
        shown = [name in SHOWN and self._shown(a) for a in args]
        wrap = [i in self._ordered_args(name, node) and _may_be_set(a) for i, a in enumerate(args)]
        if any(shown) or any(wrap):
            if self._skip(node):
                shown = wrap = [False] * len(args)
        for i, arg in enumerate(args):
            if not (shown[i] or wrap[i]):
                args[i] = self.visit(arg)
                continue
            fix = "" if wrap[i] else "format sorted(...) of the set, not the set itself"
            if name in KEYED:
                fix = f"break ties: {name}() keeps items with equal keys in the order of the set"
            info = self._info(arg, node.lineno, fix)
            arg = self.visit(arg)
            callee = ast.copy_location(ast.Name(id=name, ctx=ast.Load()), arg)
            args[i] = self._helper("arg", arg, callee, arg, info=info)
        return node

    @staticmethod
    def _is_plain_copy(node: ast.expr) -> bool:
        return (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("list", "tuple")
            and len(node.args) == 1 and not node.keywords and not isinstance(node.args[0], ast.Starred)
        )  # fmt: skip

    @staticmethod
    def _ordered_args(name: str, node: ast.Call) -> Sequence[int]:
        """Indices of the arguments that the named function iterates in order."""
        n = next((i for i, a in enumerate(node.args) if isinstance(a, ast.Starred)), len(node.args))
        if name in FIRST or (name == "iter" and len(node.args) == 1):
            return range(min(n, 1))
        if name in SECOND:
            return range(1, min(n, 2))
        if name in MANY:
            return range(MANY[name], n)
        if name in KEYED and any(k.arg == "key" for k in node.keywords):
            at = KEYED[name]
            return range(at, min(n, at + 1)) if len(node.args) == at + 1 else ()
        return ()

    def _visit_method_call(self, node: ast.Call, func: ast.Attribute) -> ast.AST:
        attr, args = func.attr, node.args
        if isinstance(func.value, ast.Constant) and isinstance(func.value.value, str):
            if attr == "join" and len(args) == 1 and not node.keywords and not self._skip(node):
                args[0] = self._iterated(args[0], node.lineno)
                return node
            if attr == "format" and _plain_fields(func.value.value) and not self._skip(node):
                self._show_or_visit(args)
                self._visit_list(node.keywords)
                return node
        if attr == "pop":
            if not args and not node.keywords and dotted(func.value) not in self.scope.listlike:
                return self._wrap_callee(node, [])
        elif node.keywords and attr != "map":
            pass
        elif attr in ("join", "extend", "extendleft", "fromkeys"):
            if args and _may_be_set(args[0]) and not isinstance(args[0], ast.Starred):
                return self._wrap_callee(node, args[:1])
        elif attr in POOL_METHODS and len(args) > 1:
            if any(_may_be_set(a) and not isinstance(a, ast.Starred) for a in args[1:]):
                return self._wrap_callee(node, args[1:])
        elif attr == "from_iterable":
            return self._wrap_callee(node, [])
        elif isinstance(func.value, ast.Name) and func.value.id in LIBRARY_ROOTS:
            if any(_may_be_set(args[i]) for i in self._ordered_args(attr, node)):
                return self._wrap_callee(node, args)
        return self.generic_visit(node)

    def _wrap_callee(self, node: ast.Call, ordered: Sequence[ast.expr]) -> ast.AST:
        """f(x) -> __anyorder__.fn(f, info)(x): the runtime needs to see which function it is.

        Evaluating f twice instead could run a property or a descriptor twice.
        """
        func, line = node.func, node.lineno
        if self._skip(node) or func.lineno != func.end_lineno:
            # A chain of calls over several lines has line events that a wrapper would disturb.
            return self.generic_visit(node)
        if isinstance(func, ast.Attribute) and func.attr == "pop":
            owner = func.value
            info = self._info(owner, line, f"choose the item: min({self._text(owner)}), not an arbitrary one")
        else:
            first = next((a for a in ordered if _may_be_set(a)), None)
            info = self._info(first, line) if first is not None else (line, "sort the set first", None)
        self.generic_visit(node)
        node.func = self._helper("fn", func, node.func, info=info)
        return node


def _takes_many(target: Any) -> bool:
    return len(target.elts) > 1 or any(isinstance(e, ast.Starred) for e in target.elts)


def _plain_fields(template: str) -> bool:
    """Whether every field of a str.format template is bare, like {} {0} {name!r}."""
    try:
        fields = [(name, spec) for _, name, spec, _ in string.Formatter().parse(template) if name is not None]
    except ValueError:
        return False
    return bool(fields) and all(not spec and not re.search(r"[.\[]", name) for name, spec in fields)
