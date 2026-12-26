"""Rerun a target with shuffled orders and decide which lines, if any, it depends on.

`investigate` holds the logic and does not care how a target is run. `ChildRun` runs one pytest
node id in a fresh process, for tests that cannot be rerun in the current one.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, unquote

from .adapters.sets import EXACT, refine
from .search import minimize

CONFIRMATIONS = 2
CHILD_TIMEOUT = 600


@dataclass(frozen=True)
class Plan:
    """How to shuffle one run."""

    strategy: str
    seed: int
    only: "frozenset[str] | None" = None


@dataclass
class Outcome:
    """What one run did. "error" means the run itself did not work, so it says nothing."""

    status: str  # passed | failed | skipped | error
    error: str = ""  # one line
    failure: str = ""  # full text
    sites: dict[str, dict[str, Any]] = field(default_factory=dict)  # key -> SiteStats.to_dict()

    @property
    def shuffled(self) -> list[str]:
        return [key for key, stats in self.sites.items() if stats["permuted"]]


@dataclass
class Verdict:
    status: str  # ok | finding | untouched | unstable
    reason: str = ""
    plan: "Plan | None" = None
    outcome: "Outcome | None" = None
    culprits: list[dict[str, Any]] = field(default_factory=list)
    minimal: bool = True


Run = Callable[["Plan | None"], Outcome]  # None: the control run, nothing shuffled


def make_plans(rounds: int, seed: int) -> list[Plan]:
    """Reversal first: it disturbs the most. Then seeded random orders."""
    return [Plan("random" if i else "reverse", seed + i) for i in range(rounds)]


def investigate(run: Run, plans: Sequence[Plan], budget: int = 40) -> Verdict:
    """Run every plan until one fails, then find and confirm the culprits."""
    for i, plan in enumerate(plans):
        out = run(plan)
        if out.status == "error":
            return Verdict("unstable", out.error)
        if not out.shuffled:
            if out.status == "failed":
                return Verdict("unstable", f"does not pass when rerun: {out.error}")
            if i == 0:
                return Verdict("untouched")
            continue
        if out.status == "failed":
            return _blame(run, plan, out, budget)
        if all(out.sites[key]["max_items"] == 2 for key in out.shuffled):
            break  # two items have one other order, and it was just tried
    return Verdict("ok")


def _blame(run: Run, plan: Plan, out: Outcome, budget: int) -> Verdict:
    broken = _control(run, 2)
    if broken:
        return broken

    def fails(only: frozenset[str]) -> bool:
        nonlocal out
        again = run(Plan(plan.strategy, plan.seed, only))
        if again.status == "failed":
            out = again
        return again.status == "failed"

    salts = {key: out.sites[key].get("salts", ()) for key in out.shuffled}
    keys, minimal = minimize(out.shuffled, fails, budget, salts=salts)
    keys = refine_sets(keys, out.sites, fails, budget)
    final = Plan(plan.strategy, plan.seed, frozenset(keys))
    for _ in range(CONFIRMATIONS):
        out = run(final)
        if out.status != "failed":
            return Verdict("unstable", "failed with a shuffled order, then passed with the same order")
        broken = _control(run, 2)
        if broken:
            return broken
    culprits = [out.sites[key] for key in keys if key in out.shuffled]
    if not culprits:
        return Verdict("unstable", "failed on a rerun in which nothing was shuffled")
    return Verdict("finding", plan=final, outcome=out, culprits=culprits, minimal=minimal)


def refine_sets(
    keys: Sequence[str], sites: Mapping[str, Mapping[str, Any]], fails: Callable[[frozenset[str]], bool], budget: int
) -> list[str]:
    """Replace the first reader of a set by the reader that depends on its order, if just one does."""
    only = frozenset(keys)
    for key in keys:
        readers = sites.get(key, {}).get("readers", ())
        if readers and len(readers) < budget:
            only = refine(only, [key, *readers], fails)
    return sorted(only)


def exact_key(key: str) -> str:
    return key.replace("@", EXACT + "@", 1)


def is_exact(key: str) -> bool:
    return key.split("@", 1)[0].endswith(EXACT)


def _control(run: Run, times: int) -> "Verdict | None":
    """None if the target passes unshuffled, several times in a row.

    One pass is not enough: a test that leaves a flag toggled fails every second run, which
    would match one shuffled run and one control run in turn.
    """
    for _ in range(times):
        out = run(None)
        if out.status != "passed":
            detail = f": {out.error}" if out.error else ""
            return Verdict("unstable", f"does not pass when rerun without shuffling{detail}")
    return None


# -- replay tokens -------------------------------------------------------------------------


def encode_token(plan: Plan, scope: str, base: str) -> str:
    """strategy:seed:scope:kind@path:line,... with paths relative to `base`.

    scope "test" shuffles in the test and its function-scoped fixtures, "all" in every fixture.
    """
    keys = ",".join(_portable(key, base) for key in sorted(plan.only or ()))
    return f"{plan.strategy}:{plan.seed}:{scope}:{keys}"


def decode_token(token: str, base: str) -> tuple[Plan, str]:
    try:
        strategy, seed, scope, keys = token.split(":", 3)
        if strategy not in ("random", "reverse") or scope not in ("test", "all") or not keys:
            raise ValueError
        only = frozenset(_absolute(key, base) for key in keys.split(","))
        return Plan(strategy, int(seed), only), scope
    except ValueError:
        raise ValueError(f"not a replay token: {token!r}") from None


def _portable(key: str, base: str) -> str:
    kind, rest = key.split("@", 1)
    path, line = rest.rsplit(":", 1)
    kind = kind.replace(EXACT, "+")  # "!" would need quotes in a shell
    return f"{kind}@{quote(show_path(path, base).replace(os.sep, '/'), safe='/:')}:{line}"


def _absolute(key: str, base: str) -> str:
    kind, rest = key.split("@", 1)
    path, line = rest.rsplit(":", 1)
    kind = kind.replace("+", EXACT)
    return f"{kind}@{os.path.abspath(os.path.join(base, unquote(path)))}:{int(line)}"


def show_path(path: str, base: str) -> str:
    try:
        return os.path.relpath(path, base)
    except ValueError:  # another drive on Windows
        return path


# -- pytest command lines ------------------------------------------------------------------

# Options that pick other tests, start workers, stop early, open a debugger or overwrite the
# outer run's files. They make no sense for rerunning one known test.
_DROP_FLAGS = {
    "--exitfirst", "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first",
    "--sw", "--stepwise", "--sw-skip", "--stepwise-skip", "--sw-reset", "--stepwise-reset",
    "--pdb", "--trace", "--cache-clear", "--looponfail", "--no-loadscope-reorder",
    "--loadscope-reorder", "--no-cov", "--cov-append", "--cov-branch", "--self-contained-html",
    "--anyorder", "--no-anyorder", "--anyorder-isolate",
}
_DROP_VALUES = {
    "-n", "--numprocesses", "--maxprocesses", "--dist", "--tx", "--px", "--maxfail",
    "--max-worker-restart", "--junitxml", "--junit-xml", "--junitprefix", "--junit-prefix",
    "--lfnf", "--last-failed-no-failures", "--durations", "--durations-min", "--html",
    "--report-log", "--json-report-file", "--cov-report", "--cov-config", "--cov-fail-under",
    "--cov-context", "--reruns", "--reruns-delay", "--count", "--basetemp", "--log-file",
    "--alluredir", "--pastebin", "--pdbcls",
    "--anyorder-rounds", "--anyorder-seed", "--anyorder-mode", "--anyorder-ignore",
    "--anyorder-json", "--anyorder-replay", "--anyorder-child",
}  # fmt: skip
_LOOK_FLAGS = {"--no-header", "--no-summary", "--showlocals", "--full-trace", "--verbose", "--quiet"}
_LOOK_VALUES = {"--tb", "--color", "--code-highlight", "--show-capture", "--capture", "--verbosity", "-r"}
_BUNDLE = re.compile(r"-[xfdvqsl]+$")


def carried_args(args: Iterable[str], positional: Iterable[str], looks: bool = True) -> list[str]:
    """The options of the outer pytest command that a rerun of one test needs too.

    looks=False also drops options that only change how the output looks.
    """
    flags = _DROP_FLAGS if looks else _DROP_FLAGS | _LOOK_FLAGS
    values = _DROP_VALUES if looks else _DROP_VALUES | _LOOK_VALUES
    out: list[str] = []
    positional = [str(p) for p in positional]
    todo = [str(a) for a in args]
    while todo:
        arg = todo.pop(0)
        name = arg.split("=", 1)[0] if arg.startswith("--") else arg
        if name in flags:
            continue
        if name == "--cov":  # its value is optional, and may be a word of its own
            if "=" not in arg and todo and not todo[0].startswith("-") and todo[0] not in positional:
                todo.pop(0)
            continue
        if name in values:
            if "=" not in arg and todo:
                todo.pop(0)
            continue
        if re.match(r"-n\w+$", arg) or (not looks and re.match(r"-r\w+$", arg)):
            continue
        if _BUNDLE.match(arg):
            kept = [c for c in arg[1:] if c not in ("xfd" if looks else "xfdvqsl")]
            if kept:
                out.append("-" + "".join(kept))
            continue
        out.append(arg)
    for pos in positional:
        if pos in out:
            del out[len(out) - 1 - out[::-1].index(pos)]
    return out


# `pytest` leaves the working directory out of sys.path and `python -m pytest` puts it in, so the
# child takes over the path this process started with.
_BOOT = (
    "import json, sys; f = open(sys.argv.pop(1), encoding='utf-8'); "
    "sys.path[:] = json.load(f)['path']; f.close(); import pytest; sys.exit(pytest.main())"
)


class ChildRun:
    """Runs one test in a fresh pytest process, with every fixture inside the shuffle."""

    def __init__(
        self, target: str, args: Sequence[str], cwd: str, settings: dict[str, Any], path: Sequence[str]
    ) -> None:
        self.target = target
        self.args = list(args)
        self.cwd = cwd
        self.settings = settings  # the core.Config fields
        self.path = [str(p) for p in path]  # some programs put Path objects into sys.path

    def __call__(self, plan: "Plan | None") -> Outcome:
        with tempfile.TemporaryDirectory(prefix="anyorder-") as tmp:
            spec, result = os.path.join(tmp, "spec.json"), os.path.join(tmp, "result.json")
            data: dict[str, Any] = {"config": self.settings, "result": result, "plan": None}
            data["path"] = self.path
            if plan is not None:
                only = None if plan.only is None else sorted(plan.only)
                data["plan"] = {"strategy": plan.strategy, "seed": plan.seed, "only": only}
            with open(spec, "w", encoding="utf-8") as f:
                json.dump(data, f)
            command = [
                sys.executable, "-c", _BOOT, spec, *self.args, f"--basetemp={tmp}/t",
                "-o", f"cache_dir={tmp}/cache", f"--anyorder-child={spec}", self.target,
            ]  # fmt: skip
            env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_CORE_", "COVERAGE_PROCESS"))}
            env.pop("PYTEST_CURRENT_TEST", None)
            if env.get("PYTHONHASHSEED", "random") == "random":
                env["PYTHONHASHSEED"] = "0"  # the runs must differ only in what we shuffle
            try:
                proc = subprocess.run(
                    command, cwd=self.cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, timeout=CHILD_TIMEOUT,
                )  # fmt: skip
            except subprocess.TimeoutExpired:
                return Outcome("error", f"a rerun in a new process took more than {CHILD_TIMEOUT} s")
            try:
                with open(result, encoding="utf-8") as f:
                    return Outcome(**json.load(f))
            except (OSError, ValueError):
                lines = proc.stdout.decode("utf-8", "replace").strip().splitlines() or ["no output"]
                return Outcome("error", f"could not be run in a new process: {lines[-1].strip('= ')}")


def shell_join(command: Iterable[str]) -> str:
    return " ".join(map(shlex.quote, command))
