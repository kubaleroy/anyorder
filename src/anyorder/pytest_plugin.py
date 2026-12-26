"""The pytest plugin's options and its entry point.

pytest loads this module in every run, also without --anyorder, so it imports nothing else of
Anyorder until it is needed. The work is done in `_checking`.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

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
    from . import adapters
    from .adapters import sets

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
    from ._checking import configure

    configure(config, _start_path)
