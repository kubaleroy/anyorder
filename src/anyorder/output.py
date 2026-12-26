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

from .explain import Topic, matching, topic_for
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
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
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
    return _CONTROL.sub(lambda m: f"\\x{ord(m[0]):02x}", _ANSI.sub("", text).expandtabs(4))


def _cut(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(width - 3, 0)] + "..."


def _sample(items: list[str], total: int, width: int) -> str:
    """As many whole items as fit, then how many there are in all."""
    tail = f", ... ({max(total, len(items))} items)"
    shown = [_clean(item) for item in items]
    for n in range(len(shown), 0, -1):
        text = ", ".join(shown[:n]) + (tail if n < total else "")
        if len(text) <= width:
            return text
    return _cut(shown[0], width - len(tail)) + tail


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
            head = self.paint(label.ljust(_LABEL), "dim") if i == 0 else " " * _LABEL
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
        for text in c.get("also") or ():
            t.field("or SQL", text, max_lines=3)
        if c.get("before") and c.get("after"):
            room, total = t.width - _LABEL, max(c.get("max_items") or 0, len(c["before"]))
            t.row("Before", [_sample(c["before"], total, room)])
            t.row("After", [_sample(c["after"], total, room)])
        t.field("Fix", c.get("fix") or "", "green")
    t.add()
    t.field(_outcome_label(finding), finding.error, "red")
    t.field("Note", _free_note(finding))
    if finding.repro:
        t.row("Reproduce", _wrap_command(finding.repro, t.width - _LABEL))
    return "\n".join(t.lines).rstrip()


def _outcome_label(finding: Finding) -> str:
    return "Error" if severity(finding) in ("", CRASHES) else "Change"


def _free_note(finding: Finding) -> str:
    """The note without the severity, which the statement already tells."""
    note = finding.note[len(severity(finding)) :].lstrip(":;. ")
    note = note[:1].upper() + note[1:]
    if not finding.confirmed:
        note = "Not confirmed: a rerun did not give a clear answer. " + note
    return note.strip()


def render_topic(topic: Topic, colour: bool = False, width: int = 80) -> str:
    t = _Text(colour, width)
    t.add(f"{topic.title[:1].upper()}{topic.title[1:]} [{topic.kind}]", "bold")
    t.add()
    t.para(topic.why)
    for label, code in (("Depends on the order:", topic.bad), ("Does not:", topic.good)):
        t.add()
        t.add(label, "dim")
        t.lines += [f"    {line}" for line in code.split("\n")]
    return "\n".join(t.lines)


def render_text(report: Report, colour: bool = False, width: int = 80) -> str:
    t = _Text(colour, width)
    for findings in group(report.findings):
        first = findings[0]
        t.add(_clean(first.target), "bold")
        t.add("-" * min(len(first.target), t.width), "dim")
        t.lines += render_finding(first, colour, width).split("\n")
        others = [_clean(f.target) for f in findings[1:]]
        if others:
            t.add()
            t.para(f"The same cause also changes the result of {_count(len(others), 'other target')}:")
            t.lines += [f"  {name}" for name in others[:10]]
            if len(others) > 10:
                t.add(f"  ... and {len(others) - 10} more")
        t.add()
        t.add()
    for target, reason in report.skipped.items():
        t.para(f"Not checked: {target}")
        t.para(reason, indent=2)
        t.add()
    t.para(summary(report))
    kinds = [k for k in _kinds(report) if matching(k)]
    if kinds:
        t.add(f"More about this kind: anyorder explain {kinds[0]}" if len(kinds) == 1
              else f"More about these kinds: anyorder explain {' '.join(kinds)}")
    return "\n".join(t.lines) + "\n"


def summary(report: Report) -> str:
    causes = len(group(report.findings))
    if causes:
        parts = [f"{_count(causes, 'order dependency', 'order dependencies')} found"]
    elif report.checked:
        parts = ["No order dependency found"]
    elif report.untouched and not report.skipped:
        return "Nothing to shuffle: no result of unspecified order was met."
    else:
        parts = ["Nothing was shuffled"]
    parts.append(f"{report.checked} checked with shuffled results")
    if report.untouched:
        parts.append(f"{report.untouched} met no result of unspecified order")
    if report.skipped:
        parts.append(f"{len(report.skipped)} not checked")
    return "; ".join(parts) + "."


def _count(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _kinds(report: Report) -> list[str]:
    return sorted({c["kind"] for f in report.findings for c in f.culprits})


# -- json ----------------------------------------------------------------------------------


def render_json(report: Report) -> str:
    data = report.to_dict()
    for entry in [c for f in data["findings"] for c in f["culprits"]] + data["sites"]:
        entry["file"] = Path(short_path(entry["file"])).as_posix()
    for f in data["findings"]:
        f["statement"] = statement(Finding.from_dict(f))
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


# -- SARIF ---------------------------------------------------------------------------------


def _artifact(path: str) -> dict[str, str]:
    short = short_path(path)
    if os.path.isabs(short):
        return {"uri": Path(short).as_uri()}
    return {"uri": quote(Path(short).as_posix()), "uriBaseId": "%SRCROOT%"}


def _location(culprit: dict[str, Any]) -> dict[str, Any]:
    region: dict[str, Any] = {"startLine": max(1, culprit["line"])}
    if culprit.get("source"):
        region["snippet"] = {"text": culprit["source"]}
    return {"physicalLocation": {"artifactLocation": _artifact(culprit["file"]), "region": region}}


def _rule(kind: str) -> dict[str, Any]:
    t: Topic = topic_for(kind)
    title = t.title[:1].upper() + t.title[1:]
    return {
        "id": kind,
        "name": "".join(w[:1].upper() + w[1:] for w in re.split(r"[^A-Za-z0-9]+", kind)),
        "shortDescription": {"text": f"Depends on the order of: {title}"},
        "fullDescription": {"text": t.why},
        "help": {
            "text": f"{t.why}\n\nDepends on the order:\n{t.bad}\n\nDoes not:\n{t.good}",
            "markdown": f"{t.why}\n\nDepends on the order:\n```python\n{t.bad}\n```\n\n"
            f"Does not:\n```python\n{t.good}\n```",
        },
        "defaultConfiguration": {"level": "error"},
        "properties": {"tags": ["correctness", "flaky"], "precision": "very-high"},
    }


def _level(finding: Finding) -> str:
    if not finding.confirmed or severity(finding) in (ORDER_DIFFERS, ROUNDING_DIFFERS):
        return "warning"
    return "error"


def _message(findings: list[Finding]) -> str:
    """The same content for SARIF and for GitHub annotations: short, several lines."""
    first = findings[0]
    lines = [statement(first), f"Seen in: {first.target}"]
    if len(findings) > 1:
        lines[-1] += f" and {len(findings) - 1} more"
    lines += [f"Fix: {c['fix']}" for c in first.culprits if c.get("fix")]
    if first.error:
        lines.append(f"{_outcome_label(first)}: {first.error}")
    if first.repro:
        lines.append(f"Reproduce: {first.repro}")
    return _clean("\n".join(lines))


def render_sarif(report: Report) -> str:
    from . import __version__

    kinds = _kinds(report)
    results = []
    for findings in group(report.findings):
        first = findings[0]
        if not first.culprits:
            continue
        main, *rest = first.culprits
        identity = "|".join(
            f"{c['kind']}:{Path(short_path(c['file'])).as_posix()}:{c.get('source', '')}" for c in first.culprits
        )
        result: dict[str, Any] = {
            "ruleId": main["kind"],
            "ruleIndex": kinds.index(main["kind"]),
            "level": _level(first),
            "message": {"text": _message(findings)},
            "locations": [_location(main)],
            "partialFingerprints": {"anyorder/v1": hashlib.sha256(identity.encode()).hexdigest()[:32]},
        }
        if rest:
            result["relatedLocations"] = [
                {**_location(c), "id": i, "message": {"text": f"Also needed: {topic_for(c['kind']).title}"}}
                for i, c in enumerate(rest, 1)
            ]
        results.append(result)
    log = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "Anyorder",
                "version": __version__,
                "rules": [_rule(k) for k in kinds],
            }},
            "results": results,
            "columnKind": "unicodeCodePoints",
        }],
    }
    return json.dumps(log, indent=2, ensure_ascii=False) + "\n"


# -- GitHub workflow annotations -----------------------------------------------------------


def _gh_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gh_property(text: str) -> str:
    return _gh_data(text).replace(":", "%3A").replace(",", "%2C")


def render_github(report: Report) -> str:
    out = []
    for findings in group(report.findings):
        first = findings[0]
        for c in first.culprits:
            path = _gh_property(Path(short_path(c["file"])).as_posix())
            title = _gh_property(f"Depends on an unspecified order: {topic_for(c['kind']).title}")
            out.append(
                f"::{_level(first)} file={path},line={c['line']},title={title}::{_gh_data(_message(findings))}"
            )
    for target, reason in report.skipped.items():
        out.append(f"::notice title=Anyorder did not check a target::{_gh_data(f'{target}: {reason}')}")
    return "".join(line + "\n" for line in out)


# -- html ----------------------------------------------------------------------------------

_CSS = """
:root{color-scheme:light dark;--bg:#fbfbfa;--card:#fff;--text:#1d2125;--soft:#5a636d;--line:#dcdfe3;
--code:#f1f2f4;--mark:#b3261e;--good:#1b6e3c}
@media (prefers-color-scheme:dark){:root{--bg:#15181b;--card:#1d2125;--text:#e6e8ea;--soft:#a3abb3;
--line:#363c42;--code:#262b30;--mark:#ff9c94;--good:#7fd3a0}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,sans-serif}
main{max-width:52rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.5rem;line-height:1.25;margin:0 0 .25rem}
h2{font-size:1.125rem;line-height:1.4;margin:0 0 .75rem;text-wrap:balance}
h3{font-size:1rem;margin:2rem 0 .5rem}
p{margin:0 0 .75rem}
.soft{color:var(--soft)}
article{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:1rem;margin:1rem 0}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.875rem}
code{overflow-wrap:anywhere}
pre{background:var(--code);border-radius:6px;padding:.625rem .75rem;margin:.25rem 0 .75rem;overflow-x:auto}
dl{display:grid;grid-template-columns:6rem minmax(0,1fr);gap:.375rem .75rem;margin:0 0 .75rem}
dt{color:var(--soft)}
dd{margin:0;overflow-wrap:anywhere}
.fix{color:var(--good)}.err{color:var(--mark)}
details{margin:.5rem 0}
summary{cursor:pointer;padding:.25rem 0}
ul{padding-left:1.25rem;margin:.25rem 0 .75rem}
li{overflow-wrap:anywhere}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.875rem}
th,td{text-align:left;padding:.375rem .75rem .375rem 0;border-bottom:1px solid var(--line);vertical-align:top}
@media (max-width:30rem){dl{grid-template-columns:1fr;gap:0}dd{margin-bottom:.5rem}}
"""


def _e(text: Any) -> str:
    return html.escape(_clean(str(text)))


def _dl(rows: list[tuple[str, str]]) -> str:
    return "<dl>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows if v) + "</dl>"


def _code(text: str) -> str:
    return f"<code>{_e(text)}</code>" if text else ""


def _html_culprit(c: dict[str, Any]) -> str:
    topic = topic_for(c["kind"])
    return (
        f"<p><strong><code>{_e(short_path(c['file']))}:{c['line']}</code></strong></p>"
        f"<pre>{_e(c.get('source') or '(source not available)')}</pre>"
        + _dl([
            ("Source", f"{_e(topic.title)} <span class=soft>({_e(c['kind'])})</span>"),
            ("SQL" if c["kind"].startswith("sql") else "Detail", _code(c.get("detail") or "")),
            ("Before", _code(", ".join(c.get("before") or []))),
            ("After", _code(", ".join(c.get("after") or []))),
            ("Fix", f"<span class=fix>{_e(c['fix'])}</span>" if c.get("fix") else ""),
        ])
        + f"<details><summary>Why this order is not promised</summary><p>{_e(topic.why)}</p>"
        f"<p class=soft>Depends on the order</p><pre>{_e(topic.bad)}</pre>"
        f"<p class=soft>Does not</p><pre>{_e(topic.good)}</pre></details>"
    )


def _html_finding(findings: list[Finding]) -> str:
    first = findings[0]
    targets = "".join(f"<li><code>{_e(f.target)}</code></li>" for f in findings)
    parts = [
        f"<article><h2>{_e(statement(first))}</h2>",
        *map(_html_culprit, first.culprits),
        _dl([
            (_outcome_label(first), f"<code class=err>{_e(first.error)}</code>" if first.error else ""),
            ("Note", _e(_free_note(first))),
        ]),
        f"<p class=soft>Seen in</p><ul>{targets}</ul>",
    ]
    if first.repro:
        parts.append(f"<p class=soft>Reproduce</p><pre>{_e(first.repro)}</pre>")
    if first.failure:
        parts.append(f"<details><summary>Full failure</summary><pre>{_e(first.failure)}</pre></details>")
    return "".join(parts) + "</article>"


def _html_sites(sites: list[dict[str, Any]]) -> str:
    if not sites:
        return ""
    rows = "".join(
        f"<tr><td><code>{_e(short_path(s['file']))}:{s['line']}</code></td>"
        f"<td>{_e(topic_for(s['kind']).title)}</td><td>{s['events']}</td></tr>"
        for s in sorted(sites, key=lambda s: (s["file"], s["line"]))
    )
    return (
        f"<details><summary>All {_count(len(sites), 'line')} that received a result of unspecified order</summary>"
        "<p class=soft>Most of these are fine: the program does not depend on their order.</p><div class=scroll>"
        f"<table><thead><tr><th>Line</th><th>Source</th><th>Times</th></tr></thead><tbody>{rows}</tbody></table>"
        "</div></details>"
    )


def render_html(report: Report) -> str:
    body = "".join(_html_finding(g) for g in group(report.findings))
    if report.skipped:
        items = "".join(f"<li><code>{_e(t)}</code>: {_e(r)}</li>" for t, r in report.skipped.items())
        body += f"<h3>Not checked</h3><ul>{items}</ul>"
    return (
        "<!doctype html>\n<html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>Anyorder report</title><style>{_CSS}</style></head><body><main>"
        f"<h1>Anyorder report</h1><p class=soft>{_e(summary(report))}</p>"
        f"{body}{_html_sites(report.sites)}</main></body></html>\n"
    )


# -- choosing one --------------------------------------------------------------------------

FORMATS: dict[str, Callable[[Report], str]] = {
    "text": render_text,
    "json": render_json,
    "sarif": render_sarif,
    "github": render_github,
    "html": render_html,
}


def write(text: str, stream: "TextIO | None" = None) -> None:
    """Print text even if the terminal's encoding lacks some of its characters."""
    stream = stream or sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    stream.write(text.encode(encoding, "backslashreplace").decode(encoding))
    stream.flush()
