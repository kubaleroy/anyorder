"""What order does a SQL statement promise? A small analyser without dependencies.

`analyse(sql, dialect)` answers with a Verdict:

* PROMISED   the order is fixed, or the statement returns at most one row;
* UNKNOWN    not a query, or nothing certain can be said: leave the result alone;
* UNORDERED  the rows may come back in any order;
* ORDERED_BY sorted by known output columns: only rows with equal keys may swap.

Whenever a construct is not understood the answer is UNKNOWN.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Iterator, NamedTuple, Sequence

PROMISED = "promised"
UNKNOWN = "unknown"
UNORDERED = "unordered"
ORDERED_BY = "ordered-by"

# "mysql-sorted" is MySQL before 8.0 and MariaDB, where GROUP BY also sorts.
DIALECTS = ("sqlite", "postgres", "mysql", "mysql-sorted", "duckdb")
MAX_SQL = 50_000


@dataclass(frozen=True)
class Key:
    """One sort key: an output column by position (from the end if negative) or by name.

    With both, the name must also be unique in the output.
    """

    index: int | None = None
    name: str | None = None
    absent: str | None = None  # a name that must not occur in the output


@dataclass(frozen=True)
class Verdict:
    status: str
    keys: tuple[Key, ...] = ()
    reason: str = ""
    verb: str = ""  # select, insert, update, ...
    catalog: bool = False  # reads the database's own catalog
    order_text: str = ""  # the text after ORDER BY
    width: int | None = None  # number of output columns, when the select list has no star

    def positions(self, names: Sequence[str]) -> tuple[int, ...] | None:
        """Column positions of the sort keys, given the names of the real output columns."""
        if self.status != ORDERED_BY or (self.width is not None and self.width != len(names)):
            return None
        folded = [n.casefold() if isinstance(n, str) else "" for n in names]
        out = []
        for key in self.keys:
            if key.name is not None and folded.count(key.name.casefold()) != 1:
                return None
            if key.absent is not None and key.absent.casefold() in folded:
                return None
            if key.index is not None:
                pos = key.index if key.index >= 0 else len(names) + key.index
                if not 0 <= pos < len(names):
                    return None
                out.append(pos)
            elif key.name is not None:
                out.append(folded.index(key.name.casefold()))
            else:
                return None
        return tuple(out)


@lru_cache(maxsize=512)
def analyse(sql: str, dialect: str = "sqlite") -> Verdict:
    if dialect not in DIALECTS:
        raise ValueError(f"unknown dialect {dialect!r}")
    if len(sql) > MAX_SQL:
        return Verdict(UNKNOWN, reason="too long")
    try:
        return _Analyser(sql, dialect).verdict()
    except _Unclear as exc:
        return Verdict(UNKNOWN, reason=str(exc))
    except (RecursionError, IndexError):
        return Verdict(UNKNOWN, reason="could not parse")


class _Unclear(Exception):
    pass


# -- tokens ----------------------------------------------------------------------------------


class Tok(NamedTuple):
    kind: str  # word, quoted, string, number, param, op, group, bracket
    text: str
    start: int
    end: int
    items: "tuple[Tok, ...]" = ()

    def is_word(self, *words: str) -> bool:
        return self.kind == "word" and self.text in words

    @property
    def is_name(self) -> bool:
        return self.kind in ("word", "quoted")


_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"[^\W\d][\w$]*")
_NUMBER = re.compile(r"0[xX][0-9a-fA-F_]+|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?")
_DOLLAR = re.compile(r"\$(?:[^\W\d]\w*)?\$")
_PERCENT = re.compile(r"%(?:[sbt]\b|\(([^)]*)\)[sbt])")
_NAMED_PARAM = re.compile(r"[:@$](?:[^\W\d]\w*|\d+)|\?\d+|\?")
_OPERATOR = re.compile(r"::|\|\||->>|->|#>>|#>|<=>|<=|>=|<>|!=|==|:=|<<|>>|[-+*/%<>=~!@#^&|.,;:?\\{}$]")


def _tokenize(sql: str, dialect: str) -> list[Tok]:
    pos, n = 0, len(sql)
    pg_like = dialect in ("postgres", "duckdb")
    mysql = dialect.startswith("mysql")
    stack: list[tuple[str, int, list[Tok]]] = [("", 0, [])]

    def add(kind: str, text: str, start: int, end: int) -> int:
        stack[-1][2].append(Tok(kind, text, start, end))
        return end

    while pos < n:
        ch = sql[pos]
        if ch.isspace():
            pos = _SPACE.match(sql, pos).end()  # type: ignore[union-attr]
        elif sql.startswith("--", pos) and not (mysql and sql[pos + 2 : pos + 3].strip()):
            pos = _line_end(sql, pos)
        elif ch == "#" and mysql:
            pos = _line_end(sql, pos)
        elif sql.startswith("/*", pos):
            if mysql and sql[pos + 2 : pos + 3] in ("!", "M"):
                raise _Unclear("conditional comment")
            pos = _comment_end(sql, pos, nested=pg_like)
        elif ch == "'":
            pos = add("string", *_quoted(sql, pos, "'", backslash=mysql))
        elif ch == '"':
            kind = "string" if mysql else "quoted"
            text, start, end = _quoted(sql, pos, '"', backslash=mysql)
            pos = add(kind, text if dialect == "postgres" or mysql else text.casefold(), start, end)
        elif ch == "`" and not pg_like:
            text, start, end = _quoted(sql, pos, "`", backslash=False)
            pos = add("quoted", text.casefold(), start, end)
        elif ch == "[" and dialect == "sqlite":
            end = sql.find("]", pos)
            if end < 0:
                raise _Unclear("unterminated quote")
            pos = add("quoted", sql[pos + 1 : end].casefold(), pos, end + 1)
        elif ch in "([{":
            stack.append((ch, pos, []))
            pos += 1
        elif ch in ")]}":
            opener, start, items = stack.pop()
            if opener + ch not in ("()", "[]", "{}"):
                raise _Unclear("unbalanced parentheses")
            kind = "group" if ch == ")" else "bracket"
            stack[-1][2].append(Tok(kind, "", start, pos + 1, tuple(items)))
            pos += 1
        elif ch == "$" and pg_like and (m := _DOLLAR.match(sql, pos)):
            close = sql.find(m.group(), m.end())
            if close < 0:
                raise _Unclear("unterminated quote")
            pos = add("string", sql[m.end() : close], pos, close + len(m.group()))
        elif ch == "%" and dialect != "sqlite" and (m := _PERCENT.match(sql, pos)):
            pos = add("param", m.group(1) or f"#{pos}", pos, m.end())
        elif ch.isdigit() or (ch == "." and sql[pos + 1 : pos + 2].isdigit()):
            m = _NUMBER.match(sql, pos)
            pos = add("number", m.group(), pos, m.end())  # type: ignore[union-attr]
        elif m := _WORD.match(sql, pos):
            pos = _word(sql, m, pg_like, add)
        elif (m := _NAMED_PARAM.match(sql, pos)) and not _is_cast_or_slice(sql, pos, stack[-1]):
            text = m.group()
            pos = add("param", f"#{pos}" if text == "?" else text, pos, m.end())
        elif m := _OPERATOR.match(sql, pos):
            pos = add("op", m.group(), pos, m.end())
        else:
            raise _Unclear(f"unexpected character {ch!r}")
    if len(stack) != 1:
        raise _Unclear("unbalanced parentheses")
    return stack[0][2]


def _is_cast_or_slice(sql: str, pos: int, scope: tuple[str, int, list[Tok]]) -> bool:
    return sql[pos] == ":" and (scope[0] in ("[", "{") or sql[pos - 1 : pos] == ":")


def _word(sql: str, m: "re.Match[str]", pg_like: bool, add) -> int:  # type: ignore[no-untyped-def]
    text, end = m.group(), m.end()
    prefix = text.lower()
    if sql[end : end + 1] == "'" and prefix in ("e", "b", "x", "n", "u", "_utf8", "_utf8mb4"):
        body, _, stop = _quoted(sql, end, "'", backslash=prefix == "e" and pg_like)
        return add("string", f"{prefix}'{body}", m.start(), stop)
    if pg_like and prefix == "u" and sql[end : end + 2] in ("&'", '&"'):
        raise _Unclear("unicode escapes")
    return add("word", text.casefold(), m.start(), end)


def _line_end(sql: str, pos: int) -> int:
    end = sql.find("\n", pos)
    return len(sql) if end < 0 else end + 1


def _comment_end(sql: str, pos: int, nested: bool) -> int:
    depth, pos = 1, pos + 2
    while depth:
        close = sql.find("*/", pos)
        if close < 0:
            return len(sql)
        inner = sql.find("/*", pos, close) if nested else -1
        if inner >= 0:
            depth, pos = depth + 1, inner + 2
        else:
            depth, pos = depth - 1, close + 2
    return pos


def _quoted(sql: str, start: int, quote: str, backslash: bool) -> tuple[str, int, int]:
    pos, out = start + 1, []
    while pos < len(sql):
        ch = sql[pos]
        if backslash and ch == "\\":
            out.append(sql[pos : pos + 2])
            pos += 2
        elif ch == quote:
            if sql[pos + 1 : pos + 2] != quote:
                return "".join(out), start, pos + 1
            out.append(quote)
            pos += 2
        else:
            out.append(ch)
            pos += 1
    raise _Unclear("unterminated quote")


# -- statements ------------------------------------------------------------------------------

_SET_OPS = ("union", "intersect", "except", "minus")
_QUERY_STARTS = ("select", "values", "table", "from", "with")
_DML = ("insert", "update", "delete", "merge", "replace")
_CLAUSES = {
    "from": 0, "where": 1, "group": 2, "having": 3, "window": 4, "qualify": 5, "order": 6,
    "limit": 7, "offset": 7, "fetch": 7, "for": 7, "into": 7, "lock": 7, "settings": 7,
}  # fmt: skip
_LOCK_WORDS = ("update", "share", "no", "key", "read")
_SELECT_MODIFIERS = ("all", "distinct", "distinctrow", "straight_join", "high_priority", "sql_no_cache",
                     "sql_calc_found_rows", "sql_small_result", "sql_big_result", "sql_buffer_result")  # fmt: skip
_AGGREGATES = frozenset(
    """count sum avg total group_concat string_agg array_agg json_agg jsonb_agg json_object_agg
    jsonb_object_agg json_group_array json_group_object jsonb_group_array jsonb_group_object json_arrayagg
    json_objectagg bool_and bool_or every bit_and bit_or bit_xor stddev stddev_pop stddev_samp std variance
    var_pop var_samp list first last any_value arg_max arg_min max_by min_by median mode quantile quantile_cont
    quantile_disc product histogram percentile_cont percentile_disc approx_count_distinct corr min max""".split()
)
# Functions that return several rows per call, in an order that people may rely on.
_ROW_SOURCES = frozenset(
    """unnest generate_series generate_subscripts range json_array_elements json_array_elements_text
    jsonb_array_elements jsonb_array_elements_text json_each json_each_text jsonb_each jsonb_each_text json_tree
    json_object_keys jsonb_object_keys json_path_query jsonb_path_query regexp_matches regexp_split_to_table
    string_to_table json_to_recordset jsonb_to_recordset json_populate_recordset jsonb_populate_recordset
    json_table""".split()
)
_VOLATILE = frozenset(
    "random rand randomblob uuid gen_random_uuid uuid_generate_v4 nextval clock_timestamp setseed newid".split()
)
_CATALOGS = ("sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema", "information_schema",
             "pg_catalog", "performance_schema", "mysql")  # fmt: skip

# What is known about the order of a source of rows.
_ONE = "one"  # at most one row
_FREE = "free"  # any order
_KEEP = "keep"  # an order that is promised, or that people may rightly expect


@dataclass
class _Select:
    """One SELECT, VALUES or parenthesised query between set operators."""

    kind: str  # select, values, group, dml
    distinct: bool = False
    columns: list[list[Tok]] = field(default_factory=list)
    clauses: dict[str, list[Tok]] = field(default_factory=dict)
    query: "_Query | None" = None  # for kind group


@dataclass
class _Query:
    branches: list[_Select]
    operators: list[str]  # "union all", "union", "except", ...
    order: list[Tok] | None
    limited: bool
    ctes: "dict[str, _Query | None]"  # None: recursive
    verb: str = "select"


class _Analyser:
    def __init__(self, sql: str, dialect: str) -> None:
        self.sql = sql
        self.dialect = dialect
        self.duck = dialect == "duckdb"
        self.catalog = False

    def verdict(self) -> Verdict:
        tokens = _tokenize(self.sql, self.dialect)
        while tokens and tokens[-1].text == ";" and tokens[-1].kind == "op":
            tokens.pop()
        if not tokens:
            raise _Unclear("empty")
        if any(t.kind == "op" and t.text == ";" for t in tokens):
            raise _Unclear("several statements")
        query = self.parse(tokens, {})
        while _is_wrapper(query):
            query = query.branches[0].query  # type: ignore[assignment]
        base = Verdict(UNKNOWN, verb=query.verb)
        if query.order is not None:
            return self.ordered(query, base)
        rows = self.rows(query)
        if rows == _ONE:
            return replace(base, status=PROMISED, reason="one row")
        if rows == _KEEP:
            return replace(base, reason="the source may have an order of its own")
        return replace(base, status=UNORDERED, catalog=self.catalog)

    # -- structure ---------------------------------------------------------------------------

    def parse(self, tokens: Sequence[Tok], outer: "dict[str, _Query | None]") -> _Query:
        ctes = dict(outer)
        if tokens and tokens[0].is_word("with"):
            tokens = self.read_ctes(tokens, ctes)
        if not tokens:
            raise _Unclear("empty query")
        head = tokens[0]
        if head.is_word(*_DML):
            if not any(t.is_word("returning") for t in tokens):
                raise _Unclear("returns no rows")
            return _Query([_Select("dml")], [], None, False, ctes, verb=head.text)
        if not (head.is_word(*_QUERY_STARTS) or head.kind == "group"):
            raise _Unclear("not a query")
        parts, operators = _split_set_operators(tokens)
        body, order, limited = _split_tail(parts[-1])
        parts[-1] = body
        for part in parts:
            if _has_order_by(part):
                raise _Unclear("unexpected ORDER BY")
        return _Query([self.read_select(p, ctes) for p in parts], operators, order, limited, ctes)

    def read_ctes(self, tokens: Sequence[Tok], ctes: "dict[str, _Query | None]") -> Sequence[Tok]:
        i = 2 if tokens[1].is_word("recursive") else 1
        while True:
            if not tokens[i].is_name:
                raise _Unclear("odd WITH")
            name = tokens[i].text
            i += 1
            while not tokens[i].is_word("as"):
                i += 1
            i += 1
            while tokens[i].is_word("not", "materialized"):
                i += 1
            if tokens[i].kind != "group":
                raise _Unclear("odd WITH")
            body = tokens[i].items
            ctes[name] = None if _mentions(body, name) else self.parse(body, ctes)
            i += 1
            if tokens[i].is_word("search", "cycle", "using"):
                raise _Unclear("odd WITH")
            if not (tokens[i].kind == "op" and tokens[i].text == ","):
                return tokens[i:]
            i += 1

    def read_select(self, tokens: Sequence[Tok], ctes: "dict[str, _Query | None]") -> _Select:
        if not tokens:
            raise _Unclear("empty query")
        head = tokens[0]
        if head.kind == "group":
            if len(tokens) > 1:
                raise _Unclear("text after a parenthesis")
            return _Select("group", query=self.parse(head.items, ctes))
        if head.is_word("values"):
            return _Select("values")
        if head.is_word("table"):
            return _Select("select", columns=[[_STAR]], clauses={"from": list(tokens[1:])})
        if head.is_word("from"):
            return self.read_from_first(tokens)
        if not head.is_word("select"):
            raise _Unclear("not a query")
        select = _Select("select")
        listed, select.clauses = _split_clauses(tokens[1:])
        while listed and listed[0].is_word(*_SELECT_MODIFIERS) and len(listed) > 1:
            if listed[0].text.startswith("distinct"):
                select.distinct = True
                if listed[1].is_word("on"):
                    listed = listed[2:]
            listed = listed[1:]
        select.columns = _split_commas(listed)
        if not all(select.columns):
            raise _Unclear("odd select list")
        return select

    def read_from_first(self, tokens: Sequence[Tok]) -> _Select:
        """DuckDB: FROM t [SELECT ...]."""
        at = next((i for i, t in enumerate(tokens) if t.is_word("select")), None)
        if at is not None:
            raise _Unclear("FROM before SELECT")
        _, clauses = _split_clauses(tokens)
        return _Select("select", columns=[[_STAR]], clauses=clauses)

    # -- does the source have an order? ----------------------------------------------------------

    def rows(self, query: _Query) -> str:
        if len(query.branches) == 1:
            return self.branch_rows(query.branches[0], query.ctes)
        found = [self.branch_rows(b, query.ctes) for b in query.branches]
        if self.duck:  # UNION ALL is promised to keep the order
            return _KEEP if "union all" in query.operators else _FREE
        if _FREE in found:
            return _FREE
        if _KEEP in found or not any("from" in b.clauses for b in query.branches):
            return _KEEP
        return _FREE

    def branch_rows(self, select: _Select, ctes: "dict[str, _Query | None]") -> str:
        if select.kind == "values":
            return _KEEP
        if select.kind == "dml":
            return _KEEP if self.duck else _FREE
        if select.kind == "group":
            assert select.query is not None
            if self.duck and select.query.order is not None:
                return _KEEP
            return self.rows(select.query)
        makes_rows = _makes_rows(select)
        source = select.clauses.get("from")
        if source is None:
            return _KEEP if makes_rows else _ONE
        found, special = self.from_rows(source, ctes)
        if "group" in select.clauses:
            return _KEEP if self.dialect == "mysql-sorted" else _FREE
        if any(_is_aggregate(c) for c in select.columns) or "having" in select.clauses:
            return _ONE
        if select.distinct:
            return _FREE
        if makes_rows or special:
            return _KEEP
        if all(f == _ONE for f in found):
            return _ONE
        if self.duck:
            columns = [*select.columns, select.clauses.get("qualify", [])]
            loses_order = len(found) > 1 or _FREE in found or any(_has_window(c) for c in columns)
            return _FREE if loses_order else _KEEP
        return _KEEP if _KEEP in found else _FREE

    def from_rows(self, tokens: Sequence[Tok], ctes: "dict[str, _Query | None]") -> tuple[list[str], bool]:
        """One answer per joined table, and whether a source with an order of its own takes part."""
        found: list[str] = []
        special = any(t.is_word("positional", "sample", "tablesample", "pivot", "unpivot") for t in tokens)
        i, expect = 0, True
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if not expect:
                expect = tok.is_word("join", "straight_join") or (tok.kind == "op" and tok.text == ",")
                continue
            if tok.is_word("lateral", "only"):
                continue
            expect = False
            if tok.kind == "group":
                if tok.items and (tok.items[0].is_word(*_QUERY_STARTS) or tok.items[0].kind == "group"):
                    found.append(self.subquery_rows(tok, ctes))
                else:
                    inner, inner_special = self.from_rows(tok.items, ctes)
                    found += inner
                    special = special or inner_special
                continue
            if tok.kind == "string" and self.duck:
                found.append(_KEEP)
                continue
            if not tok.is_name:
                raise _Unclear("odd FROM")
            parts = [tok.text]
            while i + 1 < len(tokens) and tokens[i].text == "." and tokens[i + 1].is_name:
                parts.append(tokens[i + 1].text)
                i += 2
            if i < len(tokens) and tokens[i].kind == "group":
                reader = self.duck and re.match(r"read_|.*_scan$|.*_scan_", parts[-1])
                special = special or not reader
                found.append(_KEEP)
                i += 1
            elif tok.is_word("rows") and i < len(tokens) and tokens[i].is_word("from"):
                raise _Unclear("ROWS FROM")
            else:
                found.append(self.table_rows(parts, ctes))
        if not found:
            raise _Unclear("odd FROM")
        return found, special

    def subquery_rows(self, group: Tok, ctes: "dict[str, _Query | None]") -> str:
        query = self.parse(group.items, ctes)
        return _KEEP if self.duck and query.order is not None else self.rows(query)

    def table_rows(self, parts: list[str], ctes: "dict[str, _Query | None]") -> str:
        name = parts[-1]
        if len(parts) == 1:
            if name in ctes:
                query = ctes[name]
                if query is None or (self.duck and query.order is not None):
                    return _KEEP
                return self.rows(query)
            if name == "dual" and self.dialect.startswith("mysql"):
                return _ONE
        if name.startswith("pragma_") and self.dialect == "sqlite":
            return _KEEP
        if any(p in _CATALOGS for p in parts) or (self.dialect == "postgres" and name.startswith("pg_")):
            self.catalog = True
        # DuckDB promises insertion order for a plain scan.
        return _KEEP if self.duck else _FREE

    def has_inner_order(self, select: _Select, ctes: "dict[str, _Query | None]") -> bool:
        """`SELECT id, unnest(tags) FROM t ORDER BY id`: people expect the tags in their order."""
        source = select.clauses.get("from")
        return _makes_rows(select) or (source is not None and self.from_rows(source, ctes)[1])

    # -- sort keys -------------------------------------------------------------------------------

    def ordered(self, query: _Query, base: Verdict) -> Verdict:
        assert query.order is not None
        tokens = query.order
        if not tokens:
            raise _Unclear("empty ORDER BY")
        text = " ".join(self.sql[tokens[0].start : tokens[-1].end].split())
        base = replace(base, order_text=text)
        if self.duck and tokens[0].is_word("all"):
            return replace(base, status=PROMISED, reason="sorted by every column")
        if any(self.has_inner_order(b, query.ctes) for b in query.branches):
            return replace(base, reason="ties may follow the order of a function's rows")
        first = query.branches[0]
        while first.kind == "group" and first.query is not None:
            first = first.query.branches[0]
        if first.kind != "select":
            return replace(base, reason="cannot map the sort keys to columns")
        columns = _Columns(first, self.dialect, compound=len(query.branches) > 1)
        keys = tuple(columns.find(k) for k in _split_commas(tokens))
        if any(k is None for k in keys):
            return replace(base, reason="a sort key is not in the output")
        return replace(base, status=ORDERED_BY, keys=keys, width=columns.width)  # type: ignore[arg-type]


def _makes_rows(select: _Select) -> bool:
    return any(_calls(c, _ROW_SOURCES) for c in select.columns)


_STAR = Tok("op", "*", 0, 0)


class _Column(NamedTuple):
    index: int
    path: tuple[str, ...]  # ("t", "name") for a plain column reference, else ()
    alias: str | None
    norm: tuple  # type: ignore[type-arg]

    @property
    def output(self) -> str | None:
        return self.alias or (self.path[-1] if self.path else None)


class _Columns:
    """The select list, and where in the output a sort key is found."""

    def __init__(self, select: _Select, dialect: str, compound: bool) -> None:
        self.dialect = dialect
        self.compound = compound
        source = select.clauses.get("from", [])
        self.merged = any(t.is_word("using", "natural") for t in source)
        self.stars: list[tuple[int, str | None]] = []
        self.columns: list[_Column] = []
        self.count = len(select.columns)
        for i, tokens in enumerate(select.columns):
            if tokens[-1].kind == "op" and tokens[-1].text == "*":
                path = _path(tokens[:-2]) if len(tokens) > 1 else ()
                if len(tokens) > 1 and not path:
                    raise _Unclear("odd star")
                self.stars.append((i, path[-1] if path else None))
            elif tokens[0].text == "*" or _calls(tokens, frozenset(["columns"])) or _starred(tokens):
                raise _Unclear("odd star")
            else:
                self.columns.append(_column(i, tokens))
        self.width = None if self.stars else self.count

    def find(self, tokens: Sequence[Tok]) -> Key | None:
        tokens, collated = _strip_modifiers(list(tokens))
        while len(tokens) == 1 and tokens[0].kind == "group" and tokens[0].items:
            if tokens[0].items[0].kind == "number":
                return None
            tokens = list(tokens[0].items)
        if not tokens:
            return None
        if len(tokens) == 1 and tokens[0].kind == "number":
            text = tokens[0].text
            return Key(int(text) - 1) if text.isdigit() and int(text) > 0 else None
        path = _path(tokens)
        # In PostgreSQL and others a bare name is an output column, but not inside an expression.
        if len(path) == 1 and not (collated and self.dialect != "sqlite"):
            return self.by_name(path[0])
        if len(path) > 1:
            return self.by_reference(path)
        return self.by_expression(tokens)

    def by_name(self, name: str) -> Key | None:
        for hits in (
            [c for c in self.columns if c.alias == name],
            [c for c in self.columns if c.alias is None and c.output == name],
        ):
            if hits:
                key = self.key(hits[0]) if len({c.norm for c in hits}) == 1 else None
                # Of two columns with this name, which one sorts depends on the database.
                return replace(key, name=name) if key else None
        if self.stars:
            return Key(name=name)
        if self.compound or self.merged:
            return None
        hits = [c for c in self.columns if c.path and c.path[-1] == name]
        key = self.key(hits[0]) if hits and len({c.path for c in hits}) == 1 else None
        # An expression without alias gets a name from the database; if it is this one, it wins.
        return replace(key, absent=name) if key else None

    def by_reference(self, path: tuple[str, ...]) -> Key | None:
        for column in self.columns:
            shared = min(len(column.path), len(path))
            if shared > 1 and column.path[-shared:] == path[-shared:]:
                return self.key(column)
        if self.merged and not self.stars:
            return None
        for column in self.columns:
            if len(column.path) == 1 and column.path[0] == path[-1] and not self.merged:
                return self.key(column)
        if any(star is None or star == path[-2] for _, star in self.stars):
            return Key(name=path[-1])
        return None

    def by_expression(self, tokens: Sequence[Tok]) -> Key | None:
        norm = _normal(tokens)
        for column in self.columns:
            if column.norm == norm:
                aliases = {c.alias for c in self.columns if c.alias and c.path != (c.alias,)}
                if _calls(tokens, _VOLATILE) or any(_mentions(tokens, a) for a in aliases):
                    return None
                return self.key(column)
        return None

    def key(self, column: _Column) -> Key | None:
        before = any(i < column.index for i, _ in self.stars)
        after = any(i > column.index for i, _ in self.stars)
        if before and after:
            return None
        return Key(column.index - self.count if before else column.index)


# -- helpers on token lists -------------------------------------------------------------------


def _is_wrapper(query: _Query) -> bool:
    """`(SELECT ...)`, possibly with a LIMIT after it."""
    return len(query.branches) == 1 and query.branches[0].kind == "group" and query.order is None


def _split_set_operators(tokens: Sequence[Tok]) -> tuple[list[list[Tok]], list[str]]:
    parts: list[list[Tok]] = [[]]
    operators = []
    i = 0
    while i < len(tokens):
        tok, after = tokens[i], i + 1
        if tok.is_word(*_SET_OPS) and parts[-1]:
            while after < len(tokens) and tokens[after].is_word("all", "distinct", "by", "name"):
                after += 1
            follower = tokens[after] if after < len(tokens) else None
            if follower is not None and (follower.is_word(*_QUERY_STARTS) or _holds_query(follower)):
                operators.append(tok.text + (" all" if any(t.text == "all" for t in tokens[i:after]) else ""))
                parts.append([])
                i = after
                continue
        parts[-1].append(tok)
        i += 1
    return parts, operators


def _holds_query(tok: Tok) -> bool:
    return tok.kind == "group" and bool(tok.items) and (
        tok.items[0].is_word(*_QUERY_STARTS) or _holds_query(tok.items[0])
    )


def _split_tail(tokens: list[Tok]) -> tuple[list[Tok], list[Tok] | None, bool]:
    """Cut ORDER BY and what follows it from the last branch: they apply to the whole query."""
    order: list[Tok] | None = None
    at = next((i for i in range(len(tokens)) if _order_by_at(tokens, i)), None)
    if at is None:
        if tokens and tokens[0].kind == "group" and len(tokens) > 1:
            if not tokens[1].is_word("limit", "offset", "fetch", "for"):
                raise _Unclear("text after a parenthesis")
            return tokens[:1], None, True
        return tokens, None, False
    rest = tokens[at + 2 :]
    end = next((i for i, t in enumerate(rest) if _CLAUSES.get(_keyword(rest, i), 0) == 7), len(rest))
    order = rest[:end]
    if _has_order_by(rest):
        raise _Unclear("unexpected ORDER BY")
    return tokens[:at], order, end < len(rest)


def _order_by_at(tokens: Sequence[Tok], i: int) -> bool:
    return tokens[i].is_word("order") and i + 1 < len(tokens) and tokens[i + 1].is_word("by")


def _has_order_by(tokens: Sequence[Tok]) -> bool:
    return any(_order_by_at(tokens, i) for i in range(len(tokens)))


def _keyword(tokens: Sequence[Tok], i: int) -> str:
    """The clause that starts at token i, or "" if it is an ordinary word."""
    tok = tokens[i]
    if tok.kind != "word" or tok.text not in _CLAUSES:
        return ""
    prev = tokens[i - 1] if i else None
    follower = tokens[i + 1] if i + 1 < len(tokens) else None
    if prev is not None and prev.kind == "op" and prev.text == ".":
        return ""
    if tok.text == "from" and i > 1 and prev.is_word("distinct") and tokens[i - 2].is_word("is", "not"):  # type: ignore[union-attr]
        return ""
    if tok.text in ("group", "order") and not (follower and follower.is_word("by")):
        return ""
    if tok.text == "for" and not (follower and follower.is_word(*_LOCK_WORDS)):
        return ""
    if tok.text in ("limit", "offset", "fetch", "window") and (follower is None or follower.text in (",", ".")):
        return ""
    return tok.text


def _split_clauses(tokens: Sequence[Tok]) -> tuple[list[Tok], dict[str, list[Tok]]]:
    start = next((i for i in range(len(tokens)) if _keyword(tokens, i) == "from"), None)
    if start is None:
        start = next((i for i in range(len(tokens)) if _keyword(tokens, i)), len(tokens))
    clauses: dict[str, list[Tok]] = {}
    current: list[Tok] = []
    rank = -1
    for i in range(start, len(tokens)):
        word = _keyword(tokens, i)
        if word and _CLAUSES[word] > rank or word and _CLAUSES[word] == 7:
            rank = _CLAUSES[word]
            current = clauses.setdefault(word, [])
        else:
            current.append(tokens[i])
    return list(tokens[:start]), clauses


def _split_commas(tokens: Sequence[Tok]) -> list[list[Tok]]:
    parts: list[list[Tok]] = [[]]
    for tok in tokens:
        if tok.kind == "op" and tok.text == ",":
            parts.append([])
        else:
            parts[-1].append(tok)
    if len(parts) > 1 and not parts[-1]:  # DuckDB allows a trailing comma
        parts.pop()
    return parts


def _strip_modifiers(tokens: list[Tok]) -> tuple[list[Tok], bool]:
    collated = False
    while len(tokens) > 1:
        if tokens[-1].is_word("asc", "desc"):
            tokens = tokens[:-1]
        elif len(tokens) > 2 and tokens[-2].is_word("nulls") and tokens[-1].is_word("first", "last"):
            tokens = tokens[:-2]
        elif len(tokens) > 2 and tokens[-2].is_word("collate"):
            tokens, collated = tokens[:-2], True
        elif len(tokens) > 2 and tokens[-2].is_word("using") and tokens[-1].kind == "op":
            tokens = tokens[:-2]
        else:
            break
    return tokens, collated


def _path(tokens: Sequence[Tok]) -> tuple[str, ...]:
    """("t", "name") for the tokens `t.name`; () if they are anything else."""
    if len(tokens) % 2 == 0:
        return ()
    for i, tok in enumerate(tokens):
        if not (tok.is_name if i % 2 == 0 else tok.kind == "op" and tok.text == "."):
            return ()
    if len(tokens) == 1 and tokens[0].is_word("null", "true", "false", "current_timestamp", "current_date"):
        return ()
    return tuple(t.text for t in tokens[::2])


def _column(index: int, tokens: Sequence[Tok]) -> _Column:
    alias = None
    if len(tokens) > 2 and tokens[-2].is_word("as") and (tokens[-1].is_name or tokens[-1].kind == "string"):
        alias, tokens = tokens[-1].text.casefold() if tokens[-1].kind == "string" else tokens[-1].text, tokens[:-2]
    elif len(tokens) > 1 and tokens[-1].is_name and _ends_operand(tokens[-2]) and not tokens[-1].is_word("end"):
        alias, tokens = tokens[-1].text, tokens[:-1]
    return _Column(index, _path(tokens), alias, _normal(tokens))


_NOT_OPERANDS = ("and", "or", "not", "is", "in", "like", "ilike", "between", "case", "when", "then", "else",
                 "collate", "distinct", "from", "escape", "similar", "to", "glob", "regexp", "div", "mod",
                 "over", "filter", "interval")  # fmt: skip


def _ends_operand(tok: Tok) -> bool:
    return tok.kind not in ("op",) and not tok.is_word(*_NOT_OPERANDS)


def _normal(tokens: Sequence[Tok]) -> tuple:  # type: ignore[type-arg]
    return tuple(
        (t.kind, _normal(t.items)) if t.kind in ("group", "bracket")
        else ("name", t.text) if t.is_name
        else (t.kind, t.text)
        for t in tokens
    )  # fmt: skip


def _walk(tokens: Sequence[Tok]) -> Iterator[Tok]:
    for tok in tokens:
        yield tok
        yield from _walk(tok.items)


def _mentions(tokens: Sequence[Tok], name: str) -> bool:
    return any(t.is_name and t.text == name for t in _walk(tokens))


def _calls(tokens: Sequence[Tok], names: "frozenset[str]") -> bool:
    """Is one of these functions called here, outside of subqueries?"""
    for i, tok in enumerate(tokens):
        if tok.kind in ("group", "bracket"):
            if not _holds_query(tok) and _calls(tok.items, names):
                return True
        elif tok.is_name and tok.text in names and i + 1 < len(tokens) and tokens[i + 1].kind == "group":
            return True
    return False


def _starred(tokens: Sequence[Tok]) -> bool:
    """`t.* EXCLUDE (...)` and similar."""
    return any(a.text == "." and b.kind == "op" and b.text == "*" for a, b in zip(tokens, tokens[1:]))


def _is_aggregate(tokens: Sequence[Tok]) -> bool:
    for i, tok in enumerate(tokens):
        if tok.kind in ("group", "bracket"):
            if not _holds_query(tok) and _is_aggregate(tok.items):
                return True
        elif tok.is_name and tok.text in _AGGREGATES and i + 1 < len(tokens) and tokens[i + 1].kind == "group":
            args = _split_commas(tokens[i + 1].items)
            scalar = tok.text in ("min", "max") and len(args) > 1
            if not scalar and not _over_at(tokens, i + 2):
                return True
    return False


def _over_at(tokens: Sequence[Tok], i: int) -> bool:
    while i < len(tokens) and (
        tokens[i].is_word("filter", "within", "group", "ignore", "respect", "nulls") or tokens[i].kind == "group"
    ):
        i += 1
    return i < len(tokens) and tokens[i].is_word("over")


def _has_window(tokens: Sequence[Tok]) -> bool:
    """A window function that partitions or sorts. With a bare frame the OVER clause is as good as empty."""
    for i, tok in enumerate(tokens):
        if tok.is_word("over") and i + 1 < len(tokens):
            spec = tokens[i + 1]
            if spec.kind != "group" or (spec.items and not spec.items[0].is_word("rows", "range", "groups")):
                return True
        elif tok.kind == "group" and not _holds_query(tok) and _has_window(tok.items):
            return True
    return False
