"""The pytest plugin: rerun each passing test with every unpromised order shuffled.

A test that meets no result of unspecified order runs once. One that does is rerun in the same
process with fresh function-scoped fixtures, while wider fixtures stay alive. If that is not
possible because the test leaks state, it is rerun in new processes instead.
"""

from __future__ import annotations

import copy
import json
import os
import random
import sys
import warnings
from contextlib import contextmanager, nullcontext
from typing import Any, Iterator

import pytest

from . import adapters, core
from .adapters import sets
from .model import Finding, Report
from .output import render_finding
from .runner import (
    ChildRun,
    Outcome,
    Plan,
    Verdict,
    carried_args,
    decode_token,
    encode_token,
    investigate,
    is_exact,
    make_plans,
    shell_join,
    show_path,
)

CHILD_BUDGET = 16
SHARED_REASON = "unspecified order only in class, module or session fixtures; use --anyorder-isolate"
CACHED_REASON = "unspecified order only on first use in this process; use --anyorder-isolate"
RETRIED_REASON = "pytest-rerunfailures may repeat it; use --reruns=0 to check it"
MAX_ERROR = 300

_start_path: list[str] = []


# -- options -------------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("anyorder", "shuffle every result whose order was never promised")
    add = group.addoption
    add("--anyorder", action="store_true", default=None, help="Check each passing test with shuffled orders.")
    add("--no-anyorder", dest="anyorder", action="store_false", help="Overrides `anyorder = true` in the ini file.")
    add("--anyorder-rounds", type=int, metavar="N", help="Shuffled runs per test (default 3; the first reverses).")
    add("--anyorder-seed", type=int, metavar="SEED", help="Seed of the shuffled orders (default 0).")
    add(
        "--anyorder-mode", choices=("fail", "warn"),
        help="fail (default): a test that depends on an unspecified order fails. warn: only report it.",
    )  # fmt: skip
    add(
        "--anyorder-ignore", action="append", metavar="KIND",
        help="Leave this kind alone, e.g. `set` or `fs.listdir`. Can be repeated.",
    )  # fmt: skip
    add(
        "--anyorder-isolate", action="store_true", default=None,
        help="Do the shuffled runs in new processes. Slower, and also covers module and session fixtures.",
    )  # fmt: skip
    add("--anyorder-json", metavar="PATH", help="Write the results to PATH as JSON.")
    add("--anyorder-replay", metavar="TOKEN", help="Run with exactly the shuffled orders of an earlier finding.")
    add("--anyorder-child", metavar="PATH", help="Internal: used for the new processes of --anyorder-isolate.")

    ini = parser.addini
    ini("anyorder", "Same as --anyorder.", type="bool", default=False)
    ini("anyorder_rounds", "Same as --anyorder-rounds.", default="3")
    ini("anyorder_seed", "Same as --anyorder-seed.", default="0")
    ini("anyorder_mode", "Same as --anyorder-mode.", default="fail")
    ini("anyorder_ignore", "Kinds to leave alone.", type="args", default=[])
    ini("anyorder_ignore_files", "Patterns of files (relative to the root) to leave alone.", type="linelist", default=[])
    ini("anyorder_isolate", "Same as --anyorder-isolate.", type="bool", default=False)
    ini("anyorder_json", "Same as --anyorder-json, relative to the root.", default="")


def _enabled(option: Any, config: pytest.Config) -> bool:
    if getattr(option, "anyorder_child", None) or getattr(option, "anyorder_replay", None):
        return True
    flag = getattr(option, "anyorder", None)
    return bool(config.getini("anyorder") if flag is None else flag)


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    """Patch before any conftest or test module can do `from os import listdir`."""
    if _enabled(early_config.known_args_namespace, early_config):
        _start_path[:] = sys.path
        _install(early_config)


def _install(config: pytest.Config) -> None:
    if adapters._installed is None:
        sets.set_roots([str(config.rootpath)], config.getini("anyorder_ignore_files"))
        adapters.install_all()
        config.add_cleanup(adapters.uninstall_all)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "anyorder(enabled=True, *, ignore=[]): anyorder(False) leaves the test unchecked; "
        "ignore lists kinds of unspecified order to leave alone in it.",
    )
    if not _enabled(config.option, config):
        return
    _install(config)
    settings = Settings(config)
    option = config.option
    if option.anyorder_child:
        config.pluginmanager.register(Child(settings), "anyorder-child")
        return
    if option.anyorder_replay:
        config.pluginmanager.register(Replay(settings), "anyorder-replay")
    elif not (option.collectonly or option.setuponly or option.setupplan):
        config.pluginmanager.register(Checker(settings), "anyorder-checker")
    if not hasattr(config, "workerinput"):  # with xdist, only the controller reports
        config.pluginmanager.register(Reporter(settings), "anyorder-reporter")


class Settings:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.root = str(config.rootpath)
        self.cwd = str(config.invocation_params.dir)
        try:
            self.rounds = int(self._get("rounds"))
            self.seed = int(self._get("seed"))
        except ValueError:
            raise pytest.UsageError("anyorder_rounds and anyorder_seed must be whole numbers") from None
        self.mode = self._get("mode")
        if self.mode not in ("fail", "warn"):
            raise pytest.UsageError(f"anyorder_mode must be fail or warn, not {self.mode!r}")
        self.isolate = bool(self._get("isolate"))
        self.ignore_kinds = tuple(config.getini("anyorder_ignore")) + tuple(config.option.anyorder_ignore or ())
        self.ignore_files = tuple(config.getini("anyorder_ignore_files"))
        self.json_path = ""
        if config.option.anyorder_json:
            self.json_path = os.path.join(self.cwd, config.option.anyorder_json)
        elif config.getini("anyorder_json"):
            self.json_path = os.path.join(self.root, config.getini("anyorder_json"))
        self._configs: dict[tuple[str, ...], core.Config] = {}

    def _get(self, name: str) -> Any:
        value = getattr(self.config.option, f"anyorder_{name}")
        return self.config.getini(f"anyorder_{name}") if value is None else value

    def core_config(self, ignore: tuple[str, ...] = ()) -> core.Config:
        if ignore not in self._configs:
            self._configs[ignore] = core.Config(
                roots=(self.root,), ignore_kinds=self.ignore_kinds + ignore, ignore_files=self.ignore_files
            )
        return self._configs[ignore]


def _marker(item: pytest.Item) -> tuple[bool, tuple[str, ...]]:
    """(enabled, kinds to ignore) from the markers on the test, its class and its module."""
    enabled: bool | None = None
    ignore: list[str] = []
    for mark in item.iter_markers("anyorder"):  # closest first
        value = mark.args[0] if mark.args else mark.kwargs.get("enabled")
        if enabled is None and value is not None:
            enabled = bool(value)
        kinds = mark.kwargs.get("ignore", ())
        ignore.extend([kinds] if isinstance(kinds, str) else kinds)
    return enabled is not False, tuple(ignore)


# -- running an item -----------------------------------------------------------------------


class _QuietHooks:
    """Stands in for item.ihook in a rerun, so that subtest reports reach us and nobody else."""

    def __init__(self, hooks: Any, reports: list[pytest.TestReport]) -> None:
        self._hooks = hooks
        self._reports = reports

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hooks, name)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._reports.append(report)

    def pytest_exception_interact(self, **kwargs: Any) -> None:
        pass


class _LoudHooks(_QuietHooks):
    """For the normal run: note the reports of subtests and pass them on."""

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._reports.append(report)
        self._hooks.pytest_runtest_logreport(report=report)

    def pytest_exception_interact(self, **kwargs: Any) -> None:
        self._hooks.pytest_exception_interact(**kwargs)


@contextmanager
def _hooks_replaced(item: pytest.Item, hooks: Any) -> Iterator[None]:
    original = item.ihook
    try:
        item.ihook = hooks  # type: ignore[misc]
    except AttributeError:  # a read-only property in older versions, which ask the session
        item.session.gethookproxy = lambda path: hooks  # type: ignore[method-assign]
        try:
            yield
        finally:
            del item.session.gethookproxy
        return
    try:
        yield
    finally:
        item.ihook = original  # type: ignore[misc]


class ItemRun:
    """Runs one item any number of times, each time as if it were the first."""

    def __init__(self, item: pytest.Item) -> None:
        self.item = item
        self.hooks = item.ihook
        self.extra: list[pytest.TestReport] = []  # reports of subtests
        self._properties = list(item.user_properties)
        self._markers = list(item.own_markers)
        self._random = random.getstate()
        self._doctest = getattr(item, "dtest", None)  # doctest empties its globals after a run
        self._globals = dict(self._doctest.globs) if self._doctest else {}
        # Tearing down "towards" a sibling tears down the item and keeps everything above it.
        self.sibling = copy.copy(item)

    def phase(self, when: str, **kwargs: Any) -> pytest.TestReport:
        item = self.item
        hook = getattr(self.hooks, f"pytest_runtest_{when}")
        reraise: tuple[type[BaseException], ...] = (pytest.exit.Exception,)
        if not item.config.getoption("usepdb", False):
            reraise += (KeyboardInterrupt,)
        call = pytest.CallInfo.from_call(lambda: hook(item=item, **kwargs), when=when, reraise=reraise)  # type: ignore[arg-type]
        self.last_call = call
        report: pytest.TestReport = self.hooks.pytest_runtest_makereport(item=item, call=call)
        return report

    def begin(self) -> None:
        if hasattr(self.item, "_request") and not self.item._request:
            self.item._initrequest()  # type: ignore[attr-defined]

    def end(self) -> None:
        if hasattr(self.item, "_request"):
            self.item._request = False
            self.item.funcargs = None  # type: ignore[attr-defined]

    def rerun(self, engine: core.Engine) -> Outcome:
        """One complete run whose reports nobody else sees."""
        item, reports = self.item, []  # type: ignore[var-annotated]
        self._reset()
        self.begin()
        try:
            with _hooks_replaced(item, _QuietHooks(self.hooks, reports)), core.activate(engine), _timer(item):
                reports.append(self.phase("setup"))
                if reports[-1].passed:
                    reports.append(self.phase("call"))
                reports.append(self.phase("teardown", nextitem=self.sibling))
        finally:
            self.end()
        return _outcome(reports, engine)

    @contextmanager
    def unnoticed(self) -> Iterator[None]:
        """Undo what reruns do to state that pytest or later tests look at."""
        item = self.item
        saved = list(item.user_properties), list(item._report_sections), list(item.own_markers), random.getstate()
        counts = _failed_subtests(item.config)
        saved_counts = dict(counts)
        try:
            with warnings.catch_warnings(record=True):
                yield
        finally:
            item.user_properties[:], item._report_sections[:], item.own_markers[:] = saved[:3]
            random.setstate(saved[3])
            counts.clear()
            counts.update(saved_counts)

    def _reset(self) -> None:
        item = self.item
        item.user_properties[:] = self._properties
        item.own_markers[:] = self._markers
        item._report_sections.clear()
        # The same random numbers as in the normal run, so that only the order differs.
        random.setstate(self._random)
        if self._doctest:
            self._doctest.globs = dict(self._globals)
        if isinstance(item.parent, pytest.Class):  # a new instance of the test class
            for name in ("_instance", "_obj"):
                vars(item).pop(name, None)


def _failed_subtests(config: pytest.Config) -> dict[Any, int]:
    try:
        from _pytest.subtests import failed_subtests_key

        return config.stash[failed_subtests_key]
    except (ImportError, KeyError):
        return {}


@contextmanager
def _timer(item: pytest.Item) -> Iterator[None]:
    """Give each rerun its own time limit if pytest-timeout is in use."""
    module = sys.modules.get("pytest_timeout")
    hooks = item.config.pluginmanager.hook
    try:
        settings = module._get_item_settings(item)  # type: ignore[union-attr]
        limited = settings.timeout is not None and settings.timeout > 0 and settings.func_only is False
    except Exception:
        limited = False
    if not limited:
        yield
        return
    hooks.pytest_timeout_cancel_timer(item=item)
    hooks.pytest_timeout_set_timer(item=item, settings=settings)
    try:
        yield
    finally:
        # The outer limit covered the normal run, which is over.
        hooks.pytest_timeout_cancel_timer(item=item)


def _outcome(reports: list[pytest.TestReport], engine: core.Engine) -> Outcome:
    sites = {key: stats.to_dict() for key, stats in engine.sites.items()}
    failed = next((r for r in reports if r.failed), None)
    if failed is not None and engine.spoiled:
        return Outcome("error", engine.spoiled, failed.longreprtext, sites)
    if failed is not None:
        return Outcome("failed", _error_line(failed), failed.longreprtext, sites)
    for report in reports:
        if report.skipped or hasattr(report, "wasxfail"):
            return Outcome("skipped", "it was skipped", "", sites)
    return Outcome("passed", sites=sites)


def _error_line(report: pytest.TestReport) -> str:
    crash = getattr(report.longrepr, "reprcrash", None)
    text = getattr(crash, "message", "") or report.longreprtext
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "failed"
    line = lines[0] if crash is not None else lines[-1]
    line = line.removeprefix("E ").strip()
    # A failed `in os.environ` would otherwise copy the whole environment into logs and JSON.
    return line if len(line) <= MAX_ERROR else line[: MAX_ERROR - 3] + "..."


class _SharedFixtures:
    """Keeps shuffling out of fixtures that other tests share, and remembers what they met."""

    shuffle_shared = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.met: set[Any] = set()  # fixture definitions whose setup met an unspecified order

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef: Any, request: Any) -> Any:
        if self.shuffle_shared or fixturedef.scope == "function" or core.current() is None:
            return (yield)
        engine = core.Engine(self.settings.core_config(_marker(request._pyfuncitem)[1]), "record")
        with core.activate(engine):
            try:
                return (yield)
            finally:
                if engine.sites:
                    self.met.add(fixturedef)

    def uses_met(self, item: pytest.Item) -> bool:
        if not self.met:
            return False
        info = getattr(item, "_fixtureinfo", None)
        return any(d in self.met for defs in getattr(info, "name2fixturedefs", {}).values() for d in defs)


# -- checking ------------------------------------------------------------------------------


class Checker(_SharedFixtures):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.repeated = 0  # tests that ran more than once in this process
        self.retried: pytest.Item | None = None  # the current item, if left to pytest-rerunfailures

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> object:
        enabled, ignore = _marker(item)
        self.retried = item if enabled and _is_retried(item) else None
        if not enabled or self.retried:
            return None
        hooks = item.ihook
        hooks.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
        self._run(item, nextitem, self.settings.core_config(ignore))
        hooks.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
        return True

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: Any) -> Any:
        report = yield
        if item is self.retried and report.when == "call" and report.passed:
            _attach(report, {"status": "skipped", "reason": RETRIED_REASON})
        return report

    def _warn_of_repeats(self, report: pytest.TestReport) -> None:
        """Say so if a failure of a normal run may be the work of our own reruns."""
        if report.failed and self.repeated:
            earlier = "1 earlier test was" if self.repeated == 1 else f"{self.repeated} earlier tests were"
            text = (
                f"{earlier} run again in this process with shuffled results. If this test passes without\n"
                "--anyorder, one of them leaves state behind when repeated. Use --anyorder-isolate, or mark\n"
                "that test with @pytest.mark.anyorder(False)."
            )
            report.sections.append(("anyorder", text))
            _attach(report, {"status": "suspect"})

    def _run(self, item: pytest.Item, nextitem: pytest.Item | None, config: core.Config) -> None:
        run = ItemRun(item)
        log = item.ihook.pytest_runtest_logreport

        def log_teardown(report: pytest.TestReport) -> None:
            self._warn_of_repeats(report)
            log(report=report)
            _interact(run, report)

        def following() -> pytest.Item | None:
            stop = item.session.shouldfail or item.session.shouldstop
            return None if stop else nextitem

        engine = core.Engine(config, "record")
        with _hooks_replaced(item, _LoudHooks(run.hooks, run.extra)), core.activate(engine):
            run.begin()
            try:
                call, to_check = self._normal_run(run, engine)
                if not to_check:
                    report = run.phase("teardown", nextitem=following())
                    if call is not None:
                        _attach(report, self._unchecked(item, engine))
                    log_teardown(report)
                    return
                teardown = run.phase("teardown", nextitem=run.sibling)
                teardown_call = run.last_call
            finally:
                run.end()

        assert call is not None
        try:
            if teardown.passed:
                with run.unnoticed():
                    payload = self._check(run, config, engine)
                self._apply(call, payload)
        finally:
            log(report=call)
        final = self._teardown_shared(run, following())
        if teardown.failed or final is None:
            log(report=teardown)
            _interact(run, teardown, teardown_call)
        if final is not None:
            log_teardown(final)

    def _normal_run(self, run: ItemRun, engine: core.Engine) -> tuple[pytest.TestReport | None, bool]:
        """Setup and call as pytest does them.

        Returns (call report, whether to check). The report comes back only if the test passed;
        it was already logged unless the test is to be checked.
        """
        item, log = run.item, run.hooks.pytest_runtest_logreport
        setup = run.phase("setup")
        self._warn_of_repeats(setup)
        log(report=setup)
        _interact(run, setup)
        if not setup.passed:
            return None, False
        if item.config.getoption("setupshow", False):
            from _pytest.runner import show_test_item

            show_test_item(item, add_space=True)
        call = run.phase("call")
        passed = call.passed and not hasattr(call, "wasxfail") and not any(r.failed for r in run.extra)
        if passed and self._worth_checking(item, engine):
            return call, True
        self._warn_of_repeats(call)
        log(report=call)
        _interact(run, call)
        return (call if passed else None), False

    def _worth_checking(self, item: pytest.Item, engine: core.Engine) -> bool:
        return bool(engine.sites) or (self.settings.isolate and self.uses_met(item))

    def _unchecked(self, item: pytest.Item, engine: core.Engine) -> dict[str, Any]:
        if engine.sites:
            return {"status": "skipped", "reason": "unspecified order only while tearing down", "sites": []}
        if self.uses_met(item):
            return {"status": "skipped", "reason": SHARED_REASON, "sites": []}
        return {"status": "untouched"}

    def _check(self, run: ItemRun, config: core.Config, normal: core.Engine) -> dict[str, Any]:
        settings, item = self.settings, run.item
        plans = make_plans(settings.rounds, settings.seed)
        seen = {key: stats.to_dict() for key, stats in normal.sites.items()}

        def here(plan: Plan | None) -> Outcome:
            if plan is None:
                return run.rerun(core.Engine(config, "record"))
            return note(run.rerun(core.Engine(config, "shuffle", plan.seed, plan.strategy, plan.only)))

        def note(out: Outcome) -> Outcome:
            for key, stats in out.sites.items():
                if is_exact(key):  # listed under its plain key already
                    continue
                have = seen.setdefault(key, stats)
                if stats["permuted"] > have["permuted"]:
                    have.update({k: stats[k] for k in ("permuted", "before", "after")})
            return out

        scope = "test"
        if not settings.isolate:
            self.repeated += bool(plans)
            verdict = investigate(here, plans)
        if settings.isolate or verdict.status == "unstable":
            scope = "all"
            child = self._child(item, config)
            verdict = investigate(lambda plan: note(child(plan)), plans, CHILD_BUDGET)
        payload: dict[str, Any] = {"status": "checked", "sites": list(seen.values())}
        if verdict.status == "unstable":
            payload.update(status="skipped", reason=verdict.reason)
        elif verdict.status == "untouched" and plans:
            reason = "unspecified order only sometimes" if settings.isolate else CACHED_REASON
            payload.update(status="skipped", reason=reason)
        elif verdict.status == "finding":
            payload["finding"] = self._finding(item, verdict, scope).to_dict()
        return payload

    def _target(self, item: pytest.Item) -> str:
        """The node id as an argument for the directory pytest was started in."""
        path = getattr(item, "path", None)
        if path is None:
            return item.nodeid
        _, sep, rest = item.nodeid.partition("::")
        return show_path(str(path), self.settings.cwd) + sep + rest

    def _carried(self, looks: bool) -> list[str]:
        config = self.settings.config
        return carried_args(config.invocation_params.args, config.option.file_or_dir, looks)

    def _child(self, item: pytest.Item, config: core.Config) -> ChildRun:
        pytest_config = self.settings.config
        args = self._carried(looks=True) + [f"--rootdir={self.settings.root}"]
        if pytest_config.inipath:
            args += ["-c", str(pytest_config.inipath)]
        # These undo what an ini file or PYTEST_ADDOPTS may add.
        has = pytest_config.pluginmanager.hasplugin
        args += ["-n0"] if has("xdist") else []
        args += ["--no-cov"] if has("pytest_cov") else []
        args += ["--junit-xml="] if has("junitxml") else []
        args += ["-o", "log_file=", "--log-file="] if has("logging") else []
        fields = {"roots": config.roots, "ignore_kinds": config.ignore_kinds, "ignore_files": config.ignore_files}
        return ChildRun(self._target(item), args, self.settings.cwd, fields, _start_path or sys.path)

    def _finding(self, item: pytest.Item, verdict: Verdict, scope: str) -> Finding:
        plan, out = verdict.plan, verdict.outcome
        assert plan is not None and out is not None
        token = encode_token(plan, scope, self.settings.cwd)
        repro = ["pytest", *self._carried(looks=False), self._target(item), f"--anyorder-replay={token}"]
        notes = []
        if scope == "all":
            notes.append("checked in new processes")
        if not verdict.minimal:
            notes.append("the search ran out of reruns, so not every line listed may matter")
        return Finding(
            target=item.nodeid, culprits=verdict.culprits, error=out.error, failure=out.failure, seed=plan.seed,
            strategy=plan.strategy, confirmed=True, repro=shell_join(repro), note="; ".join(notes),
        )  # fmt: skip

    def _apply(self, call: pytest.TestReport, payload: dict[str, Any]) -> None:
        _attach(call, payload)
        if "finding" in payload and self.settings.mode == "fail":
            call.outcome = "failed"
            call.longrepr = _longrepr(Finding.from_dict(payload["finding"]), self.settings.cwd)

    def _teardown_shared(self, run: ItemRun, nextitem: pytest.Item | None) -> pytest.TestReport | None:
        """Tear down what the next item does not share. A report only if that failed."""
        item = run.item
        capture = item.config.pluginmanager.getplugin("capturemanager")
        item._report_sections.clear()
        with capture.item_capture("teardown", item) if capture else nullcontext():
            call = pytest.CallInfo.from_call(
                lambda: item.session._setupstate.teardown_exact(nextitem),
                when="teardown",
                reraise=(pytest.exit.Exception, KeyboardInterrupt),
            )
        if call.excinfo is None:
            return None
        run.last_call = call
        run.begin()
        try:
            report: pytest.TestReport = run.hooks.pytest_runtest_makereport(item=item, call=call)
            return report
        finally:
            run.end()


def _is_retried(item: pytest.Item) -> bool:
    """Whether pytest-rerunfailures would repeat this test on failure. It must run it itself then."""
    module = sys.modules.get("pytest_rerunfailures")
    if module is None or not item.config.pluginmanager.is_registered(module):
        return False
    try:
        return bool(module.get_reruns_count(item))
    except Exception:
        return False


def _interact(run: ItemRun, report: pytest.TestReport, call: Any = None) -> None:
    """Offer a failure of the normal run to debuggers, as pytest does."""
    from _pytest.runner import check_interactive_exception

    call = call or run.last_call
    if check_interactive_exception(call, report):
        run.hooks.pytest_exception_interact(node=run.item, call=call, report=report)


def _attach(report: pytest.TestReport, payload: dict[str, Any]) -> None:
    """Plain JSON data, so pytest-xdist carries it to the controller."""
    report.anyorder = payload  # type: ignore[attr-defined]


# -- replaying and the child process -------------------------------------------------------


class _WholeRun(_SharedFixtures):
    """Runs tests the normal way, once, under an engine of our choice."""

    ignore: tuple[str, ...] = ()

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.engine: core.Engine | None = None

    def make_engine(self) -> core.Engine:
        raise NotImplementedError

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Any:
        self.engine = self.make_engine()
        with core.activate(self.engine):
            return (yield)


class Replay(_WholeRun):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        try:
            self.plan, scope = decode_token(settings.config.option.anyorder_replay, settings.cwd)
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from None
        self.shuffle_shared = scope == "all"

    def make_engine(self) -> core.Engine:
        plan = self.plan
        return core.Engine(self.settings.core_config(), "shuffle", plan.seed, plan.strategy, plan.only)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: Any) -> Any:
        report = yield
        done = [s for s in self.engine.sites.values() if s.permuted] if self.engine else []
        _attach(report, {"status": "replay", "shuffled": [s.site.key for s in done]})
        if report.failed and done:
            text = "\n".join(line for s in done for line in _describe(s.to_dict(), self.settings.cwd))
            report.sections.append(("anyorder: shuffled in this run", text))
        return report


class Child(_WholeRun):
    """Runs one test inside a process started by ChildRun and writes down its Outcome."""

    shuffle_shared = True

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        with open(settings.config.option.anyorder_child, encoding="utf-8") as f:
            self.spec = json.load(f)
        self.reports: list[pytest.TestReport] = []

    def make_engine(self) -> core.Engine:
        config = core.Config(**{k: tuple(v) for k, v in self.spec["config"].items()})
        plan = self.spec["plan"]
        return core.Engine(config, "shuffle", **plan) if plan else core.Engine(config, "record")

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.reports.append(report)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self) -> None:
        if self.engine is None:
            return  # nothing was collected; the parent quotes our output
        with open(self.spec["result"], "w", encoding="utf-8") as f:
            json.dump(vars(_outcome(self.reports, self.engine)), f)


# -- reporting -----------------------------------------------------------------------------


def _describe(culprit: dict[str, Any], base: str) -> list[str]:
    where = f"{show_path(culprit['file'], base)}:{culprit['line']}"
    func = culprit["func"]
    place = f" in {func}" if func and not func.startswith("<") else ""
    lines = [f"  {where}{place}  [{culprit['kind']}]"]
    if culprit["source"]:
        lines.append(f"      {culprit['source']}")
    if culprit["detail"]:
        lines.append(f"    {culprit['detail']}")
    if culprit["before"]:
        more = ", ..." if culprit["max_items"] > len(culprit["before"]) else ""
        lines.append(f"    came as:     {', '.join(culprit['before'])}{more}")
        lines.append(f"    shuffled to: {', '.join(culprit['after'])}{more}")
    if culprit["fix"]:
        lines.append(f"    fix: {culprit['fix']}")
    return lines


def _longrepr(finding: Finding, base: str) -> Any:
    from _pytest._code.code import ReprExceptionInfo, ReprFileLocation, ReprTracebackNative

    lines = ["", render_finding(finding), "", "The failure with the other order:", ""]
    lines += [f"  {line}".rstrip() for line in finding.failure.rstrip().splitlines()]
    first = finding.culprits[0]
    where = f"{show_path(first['file'], base)}:{first['line']}"
    others = len(finding.culprits) - 1
    more = f" and {others} more" if others else ""
    message = f"depends on unspecified order at {where} [{first['kind']}]{more}"
    return ReprExceptionInfo(
        reprtraceback=ReprTracebackNative(["\n".join(lines) + "\n"]),
        reprcrash=ReprFileLocation(first["file"], first["line"], message),
    )


class Reporter:
    """Collects what the checks attached to the reports; prints the summary, writes the JSON."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.report = Report()
        self.sites: dict[str, dict[str, Any]] = {}
        self.replayed: set[str] = set()
        self.replay_failed = False
        self.suspect: set[str] = set()  # failed normally, after other tests had been repeated

    def pytest_report_header(self) -> str:
        s = self.settings
        if s.config.option.anyorder_replay:
            return "anyorder: replaying one shuffled order"
        return f"anyorder: {s.rounds} shuffled rounds, seed {s.seed}{', in new processes' if s.isolate else ''}"

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        payload = getattr(report, "anyorder", None)
        if payload is None:
            return
        status = payload["status"]
        if status == "replay":
            self.replayed.update(payload["shuffled"])
            self.replay_failed |= report.failed
        elif status == "suspect":
            self.suspect.add(report.nodeid)
        elif status == "untouched":
            self.report.untouched += 1
        elif status == "skipped":
            self.report.skipped[report.nodeid] = payload["reason"]
        else:
            self.report.checked += 1
        for site in payload.get("sites", ()):
            self._merge(site)
        if "finding" in payload:
            self.report.findings.append(Finding.from_dict(payload["finding"]))

    def _merge(self, site: dict[str, Any]) -> None:
        have = self.sites.get(site["key"])
        if have is None:
            self.sites[site["key"]] = dict(site)
            return
        have["events"] += site["events"]
        have["permuted"] += site["permuted"]
        have["max_items"] = max(have["max_items"], site["max_items"])
        if not have["before"]:
            have["before"], have["after"] = site["before"], site["after"]

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self) -> None:
        self.report.sites = [self.sites[key] for key in sorted(self.sites)]
        if self.settings.json_path:
            os.makedirs(os.path.dirname(self.settings.json_path), exist_ok=True)
            with open(self.settings.json_path, "w", encoding="utf-8") as f:
                json.dump(self.report.to_dict(), f, indent=2)
                f.write("\n")

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        write = terminalreporter.write_line
        if self.settings.config.option.anyorder_replay:
            for line in self._replay_lines():
                write(line)
            return
        report = self.report
        if not (report.checked or report.untouched or report.skipped or self.suspect):
            return
        if report.findings or (report.skipped and terminalreporter.verbosity > 0):
            terminalreporter.section("anyorder")
        for line in self._finding_lines():
            write(line)
        if terminalreporter.verbosity > 0:
            for target, reason in report.skipped.items():
                write(f"not checked: {target}: {reason}")
        write(self._counts())
        if self.suspect:
            write(
                f"anyorder: {_tests(len(self.suspect))} failed after earlier tests had been repeated; "
                "if they pass without --anyorder, use --anyorder-isolate"
            )

    def _finding_lines(self) -> Iterator[str]:
        groups: dict[tuple[str, ...], list[Finding]] = {}
        for finding in self.report.findings:
            groups.setdefault(tuple(c["key"] for c in finding.culprits), []).append(finding)
        for findings in sorted(groups.values(), key=len, reverse=True):
            for culprit in findings[0].culprits:
                yield from (line[2:] for line in _describe(culprit, self.settings.cwd))
            targets = [f.target for f in findings]
            more = f" and {len(targets) - 3} more" if len(targets) > 3 else ""
            yield f"  breaks: {', '.join(targets[:3])}{more}"
            yield f"  reproduce: {findings[0].repro}"
            yield ""

    def _counts(self) -> str:
        report = self.report
        parts = [f"{_tests(report.checked)} checked with shuffled orders"]
        parts.append(f"{len(report.findings) or 'none'} order-dependent")
        if report.untouched:
            parts.append(f"{report.untouched} with nothing to shuffle")
        if report.skipped:
            shared = sum(reason in (SHARED_REASON, CACHED_REASON) for reason in report.skipped.values())
            hint = f"--anyorder-isolate covers {shared}" if shared else "-v tells why"
            parts.append(f"{len(report.skipped)} not checked ({hint})")
        return f"anyorder: {', '.join(parts)}"

    def _replay_lines(self) -> Iterator[str]:
        plan, _ = decode_token(self.settings.config.option.anyorder_replay, self.settings.cwd)
        missed = sorted((plan.only or frozenset()) - self.replayed)
        for key in missed:
            kind, place = key.split("@", 1)
            yield f"anyorder: nothing to shuffle at {show_path(place, self.settings.cwd)} [{kind.rstrip('!')}]; has the code changed?"
        if missed or self.replay_failed:
            return
        yield "anyorder: passed with the shuffled order"
        if any(key.startswith("set.") for key in self.replayed):
            yield "anyorder: the order of a set also changes with PYTHONHASHSEED, so try a few runs"


def _tests(n: int) -> str:
    return f"{n} test{'' if n == 1 else 's'}"
