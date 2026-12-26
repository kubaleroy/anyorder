"""warnings.warn: report the line a warning would name without Anyorder's wrappers on the stack.

Libraries name their caller by a stack level. One of our wrappers sits right there, so filters by
module would miss: ibis silences a warning of duckdb "in ibis", not "in anyorder.adapters.duckdb_".
Warnings raised in C with their own level do not pass here.
"""

from __future__ import annotations

import functools
import sys
import warnings
from types import FrameType
from typing import Any

from .._patch import Patcher
from ..core import _PKG_DIR


def install(patch: Patcher) -> None:
    patch.setattr(warnings, "warn", _wrap(warnings.warn))


def _wrap(original: Any) -> Any:
    @functools.wraps(original)
    def warn(
        message: Any, category: Any = None, stacklevel: int = 1, source: Any = None, **kwargs: Any
    ) -> None:
        caller = sys._getframe(1)
        prefixes = kwargs.get("skip_file_prefixes")
        if isinstance(prefixes, tuple) and prefixes:
            kwargs["skip_file_prefixes"] = (*prefixes, _PKG_DIR)
            # Python counts the first frame even if it is to be skipped, and that is now this one.
            shift = 0 if caller.f_code.co_filename.startswith(prefixes) else 1
            return original(message, category, max(2, stacklevel) + shift, source, **kwargs)
        if isinstance(stacklevel, int):
            stacklevel = max(1, stacklevel) + _own_frames(caller, stacklevel) + 1
        return original(message, category, stacklevel, source, **kwargs)

    return warn


def _own_frames(frame: "FrameType | None", level: int) -> int:
    """How many frames of Anyorder lie within the first `level` other frames, or right after."""
    own = 0
    while frame is not None:
        name = frame.f_code.co_filename
        if name.startswith(_PKG_DIR):
            own += 1
        elif not ("importlib" in name and "_bootstrap" in name):  # Python does not count these
            level -= 1
            if level <= 0:
                break
        frame = frame.f_back
    return own
