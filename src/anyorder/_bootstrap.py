"""Runs a script or module like `python` would, with an engine active. Started by `anyorder run` as

    python _bootstrap.py PLAN.json [script args...]

The plan says what to run and how to shuffle; the sites that were seen go to a result file.
"""

import os
import sys

# Python put this package's directory first on sys.path, where core.py or model.py would hide
# modules of the program.
if __name__ == "__main__" and not getattr(sys.flags, "safe_path", False):
    del sys.path[0]

import atexit
import importlib.machinery
import json
import runpy
import types

try:
    import anyorder  # noqa: F401
except ModuleNotFoundError:
    _parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.append(_parent)
    import anyorder  # noqa: F401

    sys.path.remove(_parent)

from anyorder import core
from anyorder.adapters import install_all, sets


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as f:
        plan = json.load(f)
    engine = core.Engine(
        core.Config(roots=tuple(plan["roots"]), ignore_kinds=tuple(plan["ignore"])),
        mode=plan["mode"], seed=plan["seed"], strategy=plan["strategy"], only=plan["only"],
    )
    # "ended" stays false if the process is killed or calls os._exit(); no file at all means that
    # we failed ourselves.
    outcome: dict = {"exception": "", "ended": False}
    pid = os.getpid()

    def save() -> None:
        if os.getpid() != pid:  # a forked child
            return
        with core.paused():
            data = {**outcome, "spoiled": engine.spoiled, "sites": [s.to_dict() for s in list(engine.sites.values())]}
            temporary = plan["result"] + ".part"
            with open(temporary, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(temporary, plan["result"])

    def end() -> None:
        outcome["ended"] = True
        save()

    sets.set_roots(plan["roots"])
    install_all()
    save()
    atexit.register(end)  # first in, last out: after threads and the program's own handlers
    sys.argv = [plan["target"], *sys.argv[2:]]
    core._active = engine  # until the process ends
    try:
        _run_module(plan["target"]) if plan["is_module"] else _run_script(plan["target"])
    except SystemExit:
        raise
    except BaseException as exc:
        outcome["exception"] = _last_line(exc)
        if isinstance(exc, KeyboardInterrupt):
            raise
        exc.__traceback__ = _own_frames_removed(exc.__traceback__)
        sys.excepthook(type(exc), exc, exc.__traceback__)
        sys.exit(1)


def _run_module(name: str) -> None:
    if not getattr(sys.flags, "safe_path", False):
        sys.path.insert(0, os.getcwd())
    runpy.run_module(name, run_name="__main__", alter_sys=True)


def _run_script(path: str) -> None:
    full = os.path.abspath(path)
    if os.path.isdir(full) or not full.endswith((".py", ".pyw")) and _is_zip(full):
        runpy.run_path(path, run_name="__main__")
        return
    if not getattr(sys.flags, "safe_path", False):
        sys.path.insert(0, os.path.dirname(os.path.realpath(full)))
    with open(full, "rb") as f:
        code = sets.compile_source(f.read(), full)
    module = types.ModuleType("__main__")
    loader = importlib.machinery.SourceFileLoader("__main__", full)
    module.__dict__.update(__file__=full, __loader__=loader, __builtins__=__builtins__)
    if sys.version_info < (3, 15):
        module.__dict__["__cached__"] = None
    if sys.version_info < (3, 14):
        module.__dict__["__annotations__"] = {}
    sys.modules["__main__"] = module
    exec(code, module.__dict__)


def _is_zip(path: str) -> bool:
    import zipfile

    return zipfile.is_zipfile(path)


def _last_line(exc: BaseException) -> str:
    import traceback

    try:
        return traceback.format_exception_only(type(exc), exc)[-1].strip()
    except Exception:
        return type(exc).__name__


def _own_frames_removed(tb: "types.TracebackType | None") -> "types.TracebackType | None":
    first = tb
    while tb is not None and (
        tb.tb_frame.f_code.co_filename == __file__ or tb.tb_frame.f_globals.get("__name__") == "runpy"
    ):
        tb = tb.tb_next
    return tb or first


if __name__ == "__main__":
    main()
