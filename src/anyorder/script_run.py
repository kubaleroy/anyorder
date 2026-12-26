"""Check a script that has no tests: run it normally, then with shuffled results, and compare."""

from __future__ import annotations

import glob
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .compare import SEVERITY, Difference, compare
from .model import Finding, Report
from .output import CRASHES, VALUES_DIFFER, short_path
from .runner import exact_key, is_exact, refine_sets
from .search import minimize

_BOOTSTRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_bootstrap.py")
_MAX_FINDINGS = 20


class CannotCheck(Exception):
    """The script cannot be judged. The message tells the user why and what to do."""

    def __init__(self, message: str, quoted: str = "") -> None:
        super().__init__(message)
        self.quoted = quoted  # output of the script, to be shown as it is


@dataclass
class Options:
    target: str  # script path or module name
    args: list[str] = field(default_factory=list)
    is_module: bool = False
    rounds: int = 5
    seed: int = 0
    strategy: "str | None" = None  # None: reverse first, then random
    compare: tuple[str, ...] = ()  # "exit", "stdout", "files:GLOB"; empty: exit and stdout
    only: tuple[str, ...] = ()  # FILE:LINE
    ignore: tuple[str, ...] = ()
    roots: tuple[str, ...] = ()
    timeout: "float | None" = None
    stdin: "str | None" = None

    @property
    def command(self) -> str:
        return _join([*(["-m"] if self.is_module else []), self.target, *self.args])

    @property
    def patterns(self) -> list[str]:
        return [c[len("files:") :] for c in self.compare if c.startswith("files:")]

    @property
    def use_stdout(self) -> bool:
        return not self.compare or "stdout" in self.compare


@dataclass
class Outcome:
    code: int
    stdout: bytes
    stderr: bytes
    files: dict[str, bytes]
    exception: str
    sites: list[dict[str, Any]]
    seconds: float
    ended: bool  # false if it was killed or called os._exit(), which hides its sites


@dataclass
class Change:
    severity: str
    error: str
    failure: str


def _join(words: list[str]) -> str:
    return subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)


class ScriptCheck:
    def __init__(self, options: Options, progress: Callable[[str], None] = lambda text: None) -> None:
        self.opt = options
        self.progress = progress
        self.runs = 0
        self.last_mode = ""
        self.calm = False
        self.timed_out = 0
        self.base: Outcome | None = None
        self.limit = options.timeout
        self.seen: dict[str, dict[str, Any]] = {}
        if options.stdin is not None:
            with open(options.stdin, "rb") as f:
                self.stdin = f.read()
        else:
            self.stdin = b""
        self.initial = self._files()

    # -- the check -----------------------------------------------------------------------

    def check(self) -> Report:
        report = Report()
        try:
            self._baseline()
            keys = self._candidates()
            if keys:
                report.checked = 1
                self._search(keys, report)
                if self.timed_out:
                    report.skipped[f"{self.opt.command} ({self.timed_out} shuffled runs)"] = (
                        f"These runs did not finish within {self.limit:g} seconds. Raise it with --timeout."
                    )
                if self.last_mode == "shuffle":  # leave the script's own files as a normal run does
                    self.progress("last normal run")
                    self._normal()
                if self.calm and not report.findings:
                    report.skipped.setdefault(self.opt.command, (
                        "Two normal runs of this script differ, and agree once results keep one order. Shuffling "
                        "did not show which line is the reason. Try more rounds."
                    ))
            else:
                report.untouched = 1
        finally:
            if self.base is not None:
                self._restore(self.base.files)
            report.findings.sort(key=lambda f: _rank(f.note), reverse=True)
            report.sites = sorted(self.seen.values(), key=lambda s: (s["file"], s["line"], s["kind"]))
        return report

    def _baseline(self) -> None:
        self.progress("normal run 1 of 2")
        first = self._run("record")
        if first is None:
            raise CannotCheck(f"The script did not finish within {self.limit:g} seconds.")
        if first.exception:
            raise CannotCheck(f"The script fails without any shuffling: {first.exception}", _tail(first.stderr))
        if not first.ended:
            raise CannotCheck(
                f"The script ended abruptly with exit code {first.code} (by os._exit() or a signal), "
                "so Anyorder could not see which lines received results of unspecified order."
            )
        self.base = first
        self.progress("normal run 2 of 2")
        second = self._run("record")
        change = self._change(second)
        if second is None or change:
            what = change.error if change else "it did not finish the second time"
            self._calm_baseline(what)
        if self.limit is None:
            self.limit = max(60.0, 20 * max(first.seconds, second.seconds))

    def _calm_baseline(self, what: str) -> None:
        """Normal runs differ, which can be the very bug we look for: Polars, for one, returns
        groups in another order every time. An engine that shuffles nothing makes such sources keep
        one order. If the runs agree then, they are a baseline to compare with.
        """
        self.calm = True
        self.progress("normal runs differ; trying with a fixed order")
        runs = [self._normal() for _ in range(3)] if self.seen else [None]
        if None in runs or any(self._change(run, runs[0]) for run in runs):
            raise CannotCheck(self._not_deterministic(what))
        self.base = runs[0]

    def _normal(self) -> "Outcome | None":
        return self._run("shuffle", only=frozenset()) if self.calm else self._run("record")

    def _not_deterministic(self, what: str) -> str:
        text = (
            "Two normal runs of this script already differ, so a difference after shuffling would "
            f"prove nothing.\n\n  {what}\n\n"
        )
        if self.seen:
            lines = list(dict.fromkeys(f"{short_path(s['file'])}:{s['line']}" for s in self.seen.values()))
            text += "It may come from a line that received results of unspecified order:\n\n"
            text += "".join(f"  {x}\n" for x in lines[:10]) + ("  ...\n" if len(lines) > 10 else "")
            text += "\nOther common causes are "
        else:
            text += "Common causes are "
        text += "a timestamp, a random number without a seed, or a file that the script appends to. "
        if self.opt.compare:
            return text + "Compare another part, or make this one repeatable first."
        return text + (
            "To leave out the part that varies, name what to compare: --compare exit, or --compare 'files:out/*.csv'."
        )

    def _candidates(self) -> set[str]:
        if not self.opt.only:
            return set(self.seen)
        wanted = {_split_line(x) for x in self.opt.only}
        keys = {k for k, s in self.seen.items() if (s["file"], s["line"]) in wanted}
        # A line that only reads a set after another line did has no entry of its own.
        found = {_place(k) for k in keys}
        readers = {r for s in self.seen.values() for r in s.get("readers", ())}
        keys |= {exact_key(r) for r in readers if _place(r) in wanted - found}
        if not keys:
            raise CannotCheck(
                f"No result of unspecified order was seen at {', '.join(self.opt.only)}. "
                "Without --only, all lines are checked."
            )
        return keys

    def _search(self, keys: set[str], report: Report) -> None:
        found: set[str] = set()
        limited = bool(self.opt.only)
        rounds = [
            (self.opt.strategy or ("random" if i else "reverse"), self.opt.seed + i) for i in range(self.opt.rounds)
        ]
        for number, (strategy, seed) in enumerate(rounds, 1):
            while len(report.findings) < _MAX_FINDINGS:
                self.progress(f"shuffled round {number} of {len(rounds)}")
                # New lines can turn up while shuffling, so `only` stays open until one is found.
                only = frozenset((keys if limited else keys | set(self.seen)) - found) if found or limited else None
                if only is not None and not only:
                    return
                outcome = self._run("shuffle", seed, strategy, only)
                if not self._change(outcome):
                    break
                assert outcome is not None
                shuffled = [s["key"] for s in outcome.sites if s["permuted"]]
                if not outcome.ended:
                    shuffled = sorted(self.seen if only is None else only)
                finding, culprits = self._explain(shuffled, seed, strategy, rounds)
                if finding is None:
                    report.skipped[self.opt.command] = (
                        "The output changed in a shuffled run, but not again when that run was repeated, so "
                        "the script varies for a reason other than the order of results."
                    )
                    return
                report.findings.append(finding)
                found |= culprits

    def _explain(
        self, keys: list[str], seed: int, strategy: str, rounds: list[tuple[str, int]]
    ) -> "tuple[Finding | None, set[str]]":
        def fails(subset: frozenset[str]) -> bool:
            self.progress(f"looking for the line, {len(subset)} of {len(keys)} left")
            return self._change(self._run("shuffle", seed, strategy, subset)) is not None

        if not keys:
            return None, set()
        culprits, minimal = minimize(keys, fails, salts={k: self.seen[k].get("salts", ()) for k in keys if k in self.seen})
        only = frozenset(refine_sets(culprits, self.seen, fails, budget=40))
        self.progress("confirming")
        outcome = self._run("shuffle", seed, strategy, only)
        change = self._change(outcome)
        if change is None or outcome is None or self._change(self._normal()):
            return None, set()
        # The first difference may be harmless while another shuffle of the same line is not.
        for other_strategy, other_seed in [r for r in rounds if r != (strategy, seed)][:3]:
            if _rank(change.severity) >= _rank(VALUES_DIFFER):
                break
            other = self._run("shuffle", other_seed, other_strategy, only)
            worse = self._change(other)
            if worse and other and _rank(worse.severity) > _rank(change.severity):
                outcome, change, seed, strategy = other, worse, other_seed, other_strategy
        sites = [s for s in outcome.sites if s["key"] in only] or [self.seen[k] for k in culprits if k in self.seen]
        note = change.severity
        if self.calm:
            note += "; normal runs of this script already differ from each other, without any shuffling"
        if not minimal:
            note += "; the search stopped early, so some of these lines may be innocent"
        finding = Finding(
            target=self.opt.command, culprits=sites, error=change.error, failure=change.failure,
            seed=seed, strategy=strategy, note=note, repro=self._repro(sites, seed, strategy),
        )
        return finding, {*culprits, *only}

    def _repro(self, sites: list[dict[str, Any]], seed: int, strategy: str) -> str:
        words = ["anyorder", "run", "--rounds=1", f"--seed={seed}", f"--strategy={strategy}"]
        words += dict.fromkeys(f"--only={short_path(s['file'])}:{s['line']}" for s in sites)
        for flag, values in (("--compare", self.opt.compare), ("--ignore", self.opt.ignore), ("--root", self.opt.roots)):
            for value in values:
                words.append(f"{flag}={value}")
        if self.opt.stdin is not None:
            words.append(f"--stdin={self.opt.stdin}")
        return f"{_join(words)} {self.opt.command}"

    # -- one run -------------------------------------------------------------------------

    def _run(
        self, mode: str, seed: int = 0, strategy: str = "random", only: "frozenset[str] | None" = None
    ) -> "Outcome | None":
        """Run the script once from the same starting point. None if it took too long."""
        self._restore(self.initial)
        self.runs += 1
        self.last_mode = mode
        opt = self.opt
        roots = opt.roots or (os.getcwd(), *(() if opt.is_module else (os.path.dirname(os.path.abspath(opt.target)),)))
        with tempfile.TemporaryDirectory(prefix="anyorder-") as folder:
            result = os.path.join(folder, "result.json")
            plan = {
                "target": opt.target, "is_module": opt.is_module, "roots": roots, "ignore": opt.ignore,
                "mode": mode, "seed": seed, "strategy": strategy,
                "only": None if only is None else sorted(only), "result": result,
            }
            plan_file = os.path.join(folder, "plan.json")
            with open(plan_file, "w", encoding="utf-8") as f:
                json.dump(plan, f)
            # Otherwise sets of strings differ between any two runs, and hide what we look for.
            env = {**os.environ, "PYTHONHASHSEED": _hash_seed()}
            start = time.monotonic()
            try:
                done = subprocess.run(
                    [sys.executable, _BOOTSTRAP, plan_file, *opt.args],
                    input=self.stdin, capture_output=True, env=env, timeout=self.limit,
                )
            except subprocess.TimeoutExpired:
                self.timed_out += mode == "shuffle"
                return None
            seconds = time.monotonic() - start
            try:
                with open(result, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                raise CannotCheck("Anyorder could not start the script.", _tail(done.stderr)) from None
        if data.get("spoiled"):
            return None
        for s in data["sites"]:
            if is_exact(s["key"]):
                continue
            readers = self.seen.setdefault(s["key"], s)["readers"]
            readers += [r for r in s["readers"] if r not in readers]
        files = self._files()
        return Outcome(
            done.returncode, done.stdout, done.stderr, files, data["exception"], data["sites"], seconds, data["ended"]
        )

    def _change(self, new: "Outcome | None", old: "Outcome | None" = None) -> "Change | None":
        """How this run differs from another, by default the first normal run. None if it does not."""
        old = old or self.base
        if new is None or old is None:
            return None
        if new.code != old.code:
            error = new.exception or f"exit code {new.code} instead of {old.code}"
            return Change(CRASHES, error, _tail(new.stderr))
        differences: list[Difference | None] = []
        if self.opt.use_stdout:
            differences.append(compare("stdout", _newlines(old.stdout), _newlines(new.stdout)))
        for name in sorted({*old.files, *new.files}):
            if name not in new.files or name not in old.files:
                verb = "was not written" if name in old.files else "appeared"
                differences.append(Difference(short_path(name), SEVERITY[-1], f"this file {verb}"))
            else:
                differences.append(compare(short_path(name), old.files[name], new.files[name]))
        real = sorted((d for d in differences if d), key=lambda d: SEVERITY.index(d.severity), reverse=True)
        if not real:
            return None
        more = f" (and {len(real) - 1} more outputs)" if len(real) > 1 else ""
        failure = "\n\n".join(f"{d}\n{d.diff}".rstrip() for d in real)
        return Change(real[0].severity, f"{real[0]}{more}", failure)

    # -- output files --------------------------------------------------------------------

    def _files(self) -> dict[str, bytes]:
        found = {}
        for pattern in self.opt.patterns:
            for path in glob.glob(pattern, recursive=True):
                if os.path.isfile(path):
                    with open(path, "rb") as f:
                        found[os.path.abspath(path)] = f.read()
        return found

    def _restore(self, files: dict[str, bytes]) -> None:
        """Put the compared files back, so that every run starts alike and none leaves a shuffled result."""
        if not self.opt.patterns:
            return
        now = self._files()
        for path in now.keys() - files.keys():
            os.remove(path)
        for path, content in files.items():
            if now.get(path) != content:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(content)


def _hash_seed() -> str:
    given = os.environ.get("PYTHONHASHSEED", "")
    return given if given.isdigit() else "0"


def _newlines(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _rank(note: str) -> int:
    order = (*SEVERITY, CRASHES)
    return next((i for i, s in enumerate(order) if note.startswith(s)), 0)


def _split_line(where: str) -> tuple[str, int]:
    path, _, line = where.rpartition(":")
    if not path or not line.isdigit():
        raise CannotCheck(f"--only wants FILE:LINE, not {where!r}.")
    return os.path.abspath(path), int(line)


def _place(key: str) -> tuple[str, int]:
    path, _, line = key.split("@", 1)[1].rpartition(":")
    return path, int(line)


def _tail(data: bytes, lines: int = 30) -> str:
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])

