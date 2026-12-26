"""The `anyorder` command: test, run, explain. Exit codes: 0 nothing found, 1 findings, 2 a problem."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from typing import Sequence

from . import __version__, explain, output
from .model import Report

_DESCRIPTION = """\
Shuffles every result whose order was never promised, and names the line that relied on it.

  anyorder test             rerun your pytest tests with shuffled results
  anyorder run script.py    do the same for a script that has no tests
  anyorder explain sql      what a kind of finding means, and how to fix it"""

_RUN_NOTES = """\
The script really runs, many times, with all its effects: about 2 normal runs, one per round, and
a few more for each finding. Point it at test data, not at production.

Files that match --compare files:GLOB are put back before each run and end up as a normal run
left them; files that did not exist before are removed between runs."""

_TEST_NOTES = """\
All other arguments go to pytest, for example: anyorder test tests/unit -k users -x
-o is the output file here. For pytest's own -o, write --override-ini, or put it after --."""


class _Parser(argparse.ArgumentParser):
    def __init__(self, **kw: object) -> None:
        super().__init__(allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter, **kw)  # type: ignore[arg-type]


def main(argv: "Sequence[str] | None" = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    commands = {"test": _test, "run": _run, "explain": _explain}
    if args and args[0] in commands:
        try:
            return commands[args[0]](args[1:])
        except KeyboardInterrupt:
            print("\nInterrupted.", file=sys.stderr)
            return 2
        except BrokenPipeError:  # `anyorder explain | head`
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return 2
        except OSError as exc:
            return _problem(str(exc))
    parser = _Parser(prog="anyorder", description=_DESCRIPTION, usage="anyorder {test,run,explain} ...")
    parser.add_argument("--version", action="version", version=f"anyorder {__version__}")
    if args:
        parser.parse_args(args[:1] if args[0].startswith("-") else [])
        parser.error(f"unknown command {args[0]!r}; use test, run or explain")
    parser.print_help()
    return 2


def _problem(text: str, quoted: str = "") -> int:
    """Say what is wrong. `quoted` is output of another program, shown unwrapped."""
    lines = []
    for line in f"anyorder: {text}".splitlines():
        indent = line[: len(line) - len(line.lstrip())]
        lines += textwrap.wrap(line, 80, break_on_hyphens=False, break_long_words=False, subsequent_indent=indent) or [""]
    if quoted.strip():
        lines += ["", quoted.rstrip()]
    output.write("\n".join(lines) + "\n", sys.stderr)
    return 2


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--format", choices=list(output.FORMATS), default=None, help="format of the report (default: text)")
    parser.add_argument("-o", "--output", metavar="FILE", help="write the report to FILE")


def _show(report: Report) -> None:
    width = min(100, shutil.get_terminal_size((80, 24)).columns) if sys.stdout.isatty() else 80
    output.write(output.render_text(report, output.use_colour(sys.stdout), width))


def _write_file(report: Report, fmt: str, path: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(output.FORMATS[fmt](report))


# -- anyorder test -------------------------------------------------------------------------


def _test(argv: list[str]) -> int:
    parser = _Parser(
        prog="anyorder test", usage="anyorder test [options] [pytest arguments]", epilog=_TEST_NOTES,
        description="Run pytest, and rerun each passing test with shuffled results.",
    )
    parser.add_argument("--rounds", type=_positive, metavar="N", help="shuffled reruns of each test")
    parser.add_argument("--seed", type=int, metavar="N", help="seed of the first shuffle")
    _add_output_options(parser)
    cut = argv.index("--") if "--" in argv else len(argv)
    opt, rest = parser.parse_known_args(argv[:cut])
    if importlib.util.find_spec("pytest") is None:
        return _problem("pytest is not installed here. Install Anyorder in the same environment as your tests: "
                        f"{sys.executable} -m pip install anyorder pytest")
    command = [sys.executable, "-m", "pytest", "--anyorder"]
    if opt.rounds is not None:
        command.append(f"--anyorder-rounds={opt.rounds}")
    if opt.seed is not None:
        command.append(f"--anyorder-seed={opt.seed}")
    fmt = opt.format or "text"
    wants_report = opt.output is not None or fmt != "text"
    with tempfile.TemporaryDirectory(prefix="anyorder-") as folder:
        path = os.path.join(folder, "report.json")
        if wants_report:
            command.append(f"--anyorder-json={path}")
        # Without a file, stdout belongs to the report alone, so that it can be piped.
        to_stderr = wants_report and opt.output is None
        code = subprocess.call([*command, *rest, *argv[cut + 1 :]], stdout=sys.stderr if to_stderr else None)
        code = code if code in (0, 1) else 2
        if wants_report:
            try:
                with open(path, encoding="utf-8") as f:
                    report = Report.from_dict(json.load(f))
            except (OSError, ValueError, TypeError) as exc:
                if code == 2:  # pytest has already said why
                    return 2
                return _problem(f"pytest ended without an Anyorder report ({exc}).")
            if opt.output is not None:
                _write_file(report, fmt, opt.output)
            else:
                output.write(output.FORMATS[fmt](report))
    return code


# -- anyorder run --------------------------------------------------------------------------


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _compare_part(text: str) -> str:
    if text in ("exit", "stdout") or (text.startswith("files:") and len(text) > 6):
        return text
    raise argparse.ArgumentTypeError(f"use exit, stdout or files:GLOB, not {text!r}")


def _run_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="anyorder run", usage="anyorder run [options] (script.py | -m module) [arguments of the script]",
        description="Run a script normally, then with shuffled results, and compare what it produces.",
        epilog=_RUN_NOTES,
    )
    parser.add_argument("--rounds", type=_positive, default=5, metavar="N", help="shuffled runs (default: 5)")
    parser.add_argument("--compare", type=_compare_part, action="append", default=[], metavar="PART",
                        help="stdout, files:GLOB or exit; repeatable (default: stdout). The exit code always counts")
    parser.add_argument("--ignore", action="append", default=[], metavar="KIND",
                        help="leave this kind alone, for example set or fs.listdir; repeatable")
    parser.add_argument("--only", action="append", default=[], metavar="FILE:LINE", help="shuffle only this line; repeatable")
    parser.add_argument("--seed", type=int, default=0, metavar="N", help="seed of the first round (default: 0)")
    parser.add_argument("--strategy", choices=["reverse", "random"],
                        help="how to shuffle (default: reverse in the first round, then random)")
    parser.add_argument("--root", action="append", default=[], metavar="DIR",
                        help="folder of your own code; repeatable (default: here and the script's folder)")
    parser.add_argument("--stdin", metavar="FILE", help="give FILE to the script as its standard input")
    parser.add_argument("--timeout", type=float, metavar="SECONDS", help="limit for each run")
    _add_output_options(parser)
    return parser


def _split_command(parser: argparse.ArgumentParser, argv: list[str]) -> tuple[list[str], list[str]]:
    """Options of ours, and the script or -m module with everything after it."""
    takes_value = {s for a in parser._actions if a.nargs != 0 for s in a.option_strings}
    i = 0
    while i < len(argv):
        word = argv[i]
        if word == "--":
            return argv[:i], argv[i + 1 :]
        if word == "-m" or not word.startswith("-"):
            break
        i += 2 if word in takes_value else 1
    return argv[:i], argv[i:]


def _run(argv: list[str]) -> int:
    from .script_run import CannotCheck, Options, ScriptCheck

    parser = _run_parser()
    ours, command = _split_command(parser, argv)
    opt = parser.parse_args(ours)
    is_module = command[:1] == ["-m"]
    command = command[1:] if is_module else command
    if not command:
        parser.error("name a script, or -m and a module")
    if not is_module and not os.path.exists(command[0]):
        hint = f" To run an installed module: anyorder run -m {command[0]}" if command[0].isidentifier() else ""
        return _problem(f"There is no file {command[0]!r}.{hint}")
    tty = sys.stderr.isatty()

    def progress(text: str) -> None:
        if tty:
            sys.stderr.write(f"\r\x1b[K{text}")
            sys.stderr.flush()

    options = Options(
        target=command[0], args=command[1:], is_module=is_module, rounds=opt.rounds, seed=opt.seed,
        strategy=opt.strategy, compare=tuple(opt.compare), only=tuple(opt.only), ignore=tuple(opt.ignore),
        roots=tuple(opt.root), timeout=opt.timeout, stdin=opt.stdin,
    )
    try:
        report = ScriptCheck(options, progress).check()
    except CannotCheck as exc:
        progress("")
        return _problem(str(exc), exc.quoted)
    progress("")
    if opt.output is not None:
        _write_file(report, opt.format or "text", opt.output)
    if opt.output is not None or opt.format in (None, "text"):
        _show(report)
    else:
        output.write(output.FORMATS[opt.format](report))
    if report.findings:
        return 1
    return 2 if report.skipped else 0


# -- anyorder explain ----------------------------------------------------------------------


def _explain(argv: list[str]) -> int:
    parser = _Parser(prog="anyorder explain", description="Explain a kind of finding, with a fix.")
    parser.add_argument("kind", nargs="*", help="for example sql.no-order-by, or a family such as fs; none lists all")
    kinds = parser.parse_args(argv).kind
    colour = output.use_colour(sys.stdout)
    if not kinds:
        width = max(map(len, explain.TOPICS)) + 2
        output.write("".join(f"{k.ljust(width)}{t.title}\n" for k, t in explain.TOPICS.items() if "." in k or not
                             any(o.startswith(k + ".") for o in explain.TOPICS)))
        return 0
    topics = []
    for kind in kinds:
        found = explain.matching(kind)
        if not found:
            return _problem(f"There is no kind {kind!r}. `anyorder explain` lists them all.")
        topics += [t for t in found if t not in topics]
    output.write("\n\n".join(output.render_topic(t, colour) for t in topics) + "\n")
    return 0
