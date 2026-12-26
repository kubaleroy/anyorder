"""Turn findings into text for people and into formats for machines."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import textwrap
from pathlib import Path
from typing import Any, Callable, Iterable, TextIO
from urllib.parse import quote

from .explain import Topic, topic_for
from .model import Finding, Report

# How the output of a script changed. The CLI starts Finding.note with one of these.
VALUES_DIFFER = "different values"
ORDER_DIFFERS = "output rows in different order"
ROUNDING_DIFFERS = "different rounding"
CRASHES = "different exit code"

_STATEMENTS = {
    VALUES_DIFFER: "Prints or writes different values when {} in another order.",
    ORDER_DIFFERS: "Same values, but in a different order, when {} in another order.",
    ROUNDING_DIFFERS: "Same numbers up to float rounding, but not the same digits, when {} in another order.",
    CRASHES: "Ends with a different exit code when {} in another order.",
}

_CODES = {"bold": "1", "red": "31", "green": "32", "dim": "2"}
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_LABEL = 11


# -- shared helpers ------------------------------------------------------------------------


def use_colour(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def short_path(path: str) -> str:
    """Relative to the current directory if the file is below it, else unchanged."""
    try:
        rel = os.path.relpath(path)
    except (ValueError, OSError):  # another drive on Windows, or a deleted directory
        return path
    return path if rel == os.pardir or rel.startswith(os.pardir + os.sep) else rel


def severity(finding: Finding) -> str:
    """One of the four constants above for a script, "" for a test."""
    return next((s for s in _STATEMENTS if finding.note.startswith(s)), "")


def statement(finding: Finding) -> str:
    subjects = list(dict.fromkeys(topic_for(c["kind"]).subject for c in finding.culprits))
    if len(finding.culprits) == 1:
        clause = f"{subjects[0]} arrive"
    elif len(subjects) == 1 and len(finding.culprits) > 1:
        clause = f"the results of these {len(finding.culprits)} lines, together, arrive"
    elif subjects:
        clause = f"these {len(finding.culprits)} results, together, arrive"
    else:
        clause = "results of unspecified order arrive"
    template = _STATEMENTS.get(severity(finding), "Passes normally, fails when {} in another order.")
    return template.format(clause)


def group(findings: Iterable[Finding]) -> list[list[Finding]]:
    """Findings with the same culprit lines belong together: one bug, several tests."""
    groups: dict[Any, list[Finding]] = {}
    for f in findings:
        lines = frozenset((c["kind"], c["file"], c["line"]) for c in f.culprits)
        groups.setdefault((lines or f.target, severity(f)), []).append(f)
    return list(groups.values())


def _clean(text: str) -> str:
    return _CONTROL.sub(lambda m: f"\\x{ord(m[0]):02x}", text.expandtabs(4))


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(width - 3, 0)] + "..."


def _sample(items: list[str], total: int, width: int) -> str:
    """As many whole items as fit, then how many there are in all."""
    tail = f", ... ({total} items)" if total > len(items) else ""
    out = ""
    for i, item in enumerate(items):
        piece = (", " if i else "") + _clean(item)
        rest = tail if i == len(items) - 1 else f", ... ({max(total, len(items))} items)"
        if len(out) + len(piece) + len(rest) > width:
            tail = f", ... ({max(total, len(items))} items)"
            break
        out += piece
    return out + tail if out else _cut(_clean(items[0]), width)


def _wrap_command(command: str, width: int) -> list[str]:
    """Break a shell command between words with backslashes, so that it can still be pasted."""
    if os.name == "nt" or "\n" in command:
        return command.splitlines()
    words = re.findall(r"(?:[^\s'\"\\]|\\.|'[^']*'|\"(?:\\.|[^\"\\])*\")+", command)
    if " ".join(words) != command:  # unusual quoting or spacing: leave it whole
        return [command]
    lines = [""]
    for word in words:
        if lines[-1] and len(lines[-1]) + 1 + len(word) + 2 > width:
            lines.append(word)
        else:
            lines[-1] += (" " if lines[-1] else "") + word
    return [line + " \\" for line in lines[:-1]] + lines[-1:]


# -- text ----------------------------------------------------------------------------------


class _Text:
    def __init__(self, colour: bool, width: int) -> None:
        self.colour = colour
        self.width = max(width, 40)
        self.lines: list[str] = []

    def paint(self, text: str, style: str) -> str:
        return f"\x1b[{_CODES[style]}m{text}\x1b[0m" if self.colour and style and text else text

    def add(self, text: str = "", style: str = "") -> None:
        self.lines.append(self.paint(text, style))

    def para(self, text: str, indent: int = 0, style: str = "") -> None:
        for line in _wrap(text, self.width - indent):
            self.lines.append(" " * indent + self.paint(line, style))

    def row(self, label: str, lines: list[str], style: str = "") -> None:
        for i, line in enumerate(lines):
            head = self.paint((label if i == 0 else "").ljust(_LABEL), "dim")
            self.lines.append(f"{head}{self.paint(line, style)}".rstrip())

    def field(self, label: str, text: str, style: str = "", max_lines: int = 6) -> None:
        if text.strip():
            lines = _wrap(text, self.width - _LABEL)
            if len(lines) > max_lines:
                lines = [*lines[: max_lines - 1], "..."]
            self.row(label, lines, style)


def _wrap(text: str, width: int) -> list[str]:
    out: list[str] = []
    for line in _clean(text).splitlines():
        out += textwrap.wrap(line, width, break_on_hyphens=False) or [""]
    return out


def render_finding(finding: Finding, colour: bool = False, width: int = 80) -> str:
    """The explanation of one finding, without a trailing newline. No line exceeds `width`,
    except for a path or a word in the repro command that is longer than that."""
    t = _Text(colour, width)
    t.para(statement(finding), style="bold")
    for c in finding.culprits:
        t.add()
        where = f"{short_path(c['file'])}:{c['line']}"
        func = c.get("func") or ""
        t.add(t.paint(where, "bold") + (f" in {func}" if func and not func.startswith("<") else ""))
        if c.get("source"):
            t.add("    " + _cut(_clean(c["source"]), t.width - 4))
        t.add()
        t.field("Source", f"{topic_for(c['kind']).title} [{c['kind']}]")
        t.field("SQL" if c["kind"].startswith("sql") else "Detail", c.get("detail") or "", max_lines=5)
        if c.get("before") and c.get("after"):
            room, total = t.width - _LABEL, max(c.get("max_items") or 0, len(c["before"]))
            t.row("Before", [_sample(c["before"], total, room)])
            t.row("After", [_sample(c["after"], total, room)])
        t.field("Fix", c.get("fix") or "", "green")
    t.add()
    t.field("Error", finding.error, "red")
    t.field("Note", _free_note(finding))
    if finding.repro:
        t.row("Reproduce", _wrap_command(finding.repro, t.width - _LABEL))
    return "\n".join(t.lines).rstrip()


def _free_note(finding: Finding) -> str:
    """The note without the severity, which the statement already tells."""
    note = finding.note[len(severity(finding)) :].lstrip(":;. ")
    note = note[:1].upper() + note[1:]
    if not finding.confirmed:
        note = "Not confirmed: a rerun did not give a clear answer. " + note
    return note.strip()
