"""How the output of two runs differs: only in order, only in rounding, or in its values."""

from __future__ import annotations

import ast
import csv
import difflib
import io
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Hashable, Iterable

from .output import ORDER_DIFFERS, ROUNDING_DIFFERS, VALUES_DIFFER

SEVERITY = (ORDER_DIFFERS, ROUNDING_DIFFERS, VALUES_DIFFER)  # least serious first
_FLOAT = re.compile(r"(?<![\w.])-?\d+(?:\.\d+(?:[eE][-+]?\d+)?|[eE][-+]?\d+)(?![\w.])")
_TABLES = (".csv", ".tsv", ".tab")


@dataclass
class Difference:
    part: str  # "stdout" or a file name
    severity: str
    example: str
    diff: str = ""

    def __str__(self) -> str:
        return f"{self.part}: {self.example}"


def compare(part: str, old: bytes, new: bytes) -> "Difference | None":
    if old == new:
        return None
    suffix = "." + part.rpartition(".")[2].lower() if "." in part else ""
    if suffix == ".parquet":
        rows = _parquet(old), _parquet(new)
        if rows[0] is not None and rows[1] is not None:
            return _judge(part, _Rows(rows[0]), _Rows(rows[1]), "")
    try:
        a, b = old.decode("utf-8-sig"), new.decode("utf-8-sig")
    except UnicodeDecodeError:
        a = b = "\0"
    if "\0" in a or "\0" in b:
        return Difference(part, VALUES_DIFFER, "the bytes differ; this format cannot be compared by row")
    diff = _diff(a, b)
    if suffix in _TABLES:
        return _judge(part, _table(a, suffix), _table(b, suffix), diff)
    whole = _json(a), _json(b)
    if whole[0] is not None and whole[1] is not None:
        return _judge(part, _json_rows(whole[0][0]), _json_rows(whole[1][0]), diff)
    return _judge(part, _Rows(a.splitlines(), parse=True), _Rows(b.splitlines(), parse=True), diff)


class _Rows:
    """Rows as they are shown, with keys to match them by: exact, and with rounded floats."""

    def __init__(self, rows: Iterable[Any], parse: bool = False) -> None:
        self.shown = [r if isinstance(r, str) else _show(r) for r in rows]
        self.parse = parse

    def exact(self) -> "Counter[Hashable]":
        return Counter(_line_key(s) if self.parse else s for s in self.shown)

    def rounded(self) -> "Counter[Hashable]":
        shown = [_FLOAT.sub(lambda m: f"{float(m[0]):.9g}", s) for s in self.shown]
        return Counter(_line_key(s) if self.parse else s for s in shown)

    def only_here(self, other: "_Rows") -> "str | None":
        """The first row that the other output has fewer of."""
        theirs = other.rounded()
        for text in self.shown:
            single = _Rows([text], self.parse)
            (key,) = single.rounded()
            if theirs[key] <= 0:
                return text
            theirs[key] -= 1
        return None


def _judge(part: str, old: _Rows, new: _Rows, diff: str) -> Difference:
    if old.exact() == new.exact():
        return Difference(part, ORDER_DIFFERS, _first_moved(old.shown, new.shown, diff), diff)
    if old.rounded() == new.rounded():
        return Difference(part, ROUNDING_DIFFERS, _first_moved(old.shown, new.shown, diff), diff)
    gone, came = old.only_here(new), new.only_here(old)
    if gone is not None and came is not None:
        gone, came = _pair(gone, came)
        example = f"{gone} is gone, {came} appeared"
    elif gone is not None:
        example = f"{_quote(gone)} is gone"
    else:
        example = f"{_quote(came or '')} appeared"
    return Difference(part, VALUES_DIFFER, example, diff)


def _first_moved(old: list[str], new: list[str], diff: str) -> str:
    for i, (a, b) in enumerate(zip(old, new), 1):
        if a != b:
            a, b = _pair(a, b)
            return f"row {i} was {a}, now {b}"
    # The order differs inside one row, for example in a nested JSON list.
    lines = diff.splitlines()[2:]
    gone = next((x[1:] for x in lines if x.startswith("-")), None)
    came = next((x[1:] for x in lines if x.startswith("+")), None)
    if gone is None or came is None:
        return "the layout differs"
    gone, came = _pair(gone.strip(), came.strip())
    return f"was {gone}, now {came}"


def _pair(a: str, b: str, width: int = 70) -> tuple[str, str]:
    """Both texts quoted. Long ones start shortly before the place where they part."""
    if max(len(a), len(b)) > width:
        same = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        if same > width // 2:
            a, b = ("..." + x[same - 20 :] for x in (a, b))
    return _quote(a, width), _quote(b, width)


def _quote(text: str, width: int = 70) -> str:
    text = text.strip()
    return "`" + (text if len(text) <= width else text[: width - 3] + "...") + "`"


# -- formats -------------------------------------------------------------------------------


def _table(text: str, suffix: str) -> _Rows:
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "," if suffix == ".csv" else "\t"
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    except csv.Error:
        rows = [[line] for line in text.splitlines()]
    return _Rows([delimiter.join(r) for r in rows])


def _json(text: str) -> "tuple[Any] | None":
    """The document in a tuple, because null is a document too. None for a plain scalar."""
    if text.lstrip()[:1] not in ("[", "{"):
        return None
    try:
        return (json.loads(text),)
    except ValueError:
        return None


def _json_rows(document: Any) -> _Rows:
    if isinstance(document, list):
        return _Rows([_show(_canonical(x)) for x in document])
    value = _canonical(document)
    if isinstance(value, dict):
        return _Rows([f"{_show(k)}: {_show(v)}" for k, v in value.items()])
    return _Rows([_show(value)])


def _line_key(line: str) -> Hashable:
    """Lines that print a list, set or dict match whatever the order inside it."""
    text = line.strip()
    if text[:1] in ("[", "{") or text.startswith(("set(", "frozenset(")):
        try:
            return _show(_canonical(json.loads(text)))
        except ValueError:
            pass
        try:
            return _show(_canonical(ast.literal_eval(text)))
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            pass
    return line


def _canonical(value: Any) -> Any:
    """The value with lists sorted. Tuples are records, so they keep their order."""
    if isinstance(value, dict):
        columns = [v for v in value.values() if isinstance(v, list)]
        if len(columns) > 1 and len({len(c) for c in columns}) == 1 and len(columns[0]) > 1:
            # A table by columns: rows may move, but only as a whole.
            names = sorted((k for k in value if isinstance(value[k], list)), key=repr)
            rows = [[_canonical(value[k][i]) for k in names] for i in range(len(columns[0]))]
            rest = {k: v for k, v in value.items() if not isinstance(v, list)}
            return [names, sorted(rows, key=_show), _canonical(rest)]
        return {k: _canonical(value[k]) for k in sorted(value, key=repr)}
    if isinstance(value, (list, set, frozenset)):
        return sorted((_canonical(v) for v in value), key=_show)
    if isinstance(value, tuple):
        return tuple(_canonical(v) for v in value)
    return value


def _show(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(value)


def _parquet(data: bytes) -> "list[str] | None":
    """Rows of a Parquet file, if a library that can read it is installed."""
    try:
        import polars

        frame = polars.read_parquet(io.BytesIO(data))
        return [repr(tuple(frame.columns)), *(repr(r) for r in frame.iter_rows())]
    except Exception:
        pass
    try:
        import pyarrow.parquet as pq

        table = pq.read_table(io.BytesIO(data))
        columns = [c.to_pylist() for c in table.columns]
        return [repr(tuple(table.column_names)), *(repr(r) for r in zip(*columns))]
    except Exception:
        return None


def _diff(old: str, new: str, limit: int = 60) -> str:
    a, b = old.splitlines()[:5000], new.splitlines()[:5000]
    lines = list(difflib.unified_diff(a, b, "normal", "shuffled", lineterm="", n=1))
    more = [f"... {len(lines) - limit} more lines"] if len(lines) > limit else []
    return "\n".join(lines[:limit] + more)
