"""Anyorder shuffles every result whose order was never promised."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters import install_all, uninstall_all
    from .core import Config, Engine, Site, activate, current, paused

__version__ = "0.1.0"
__all__ = ["Config", "Engine", "Site", "activate", "current", "paused", "install_all", "uninstall_all"]


def __getattr__(name: str) -> Any:
    """Import on first use: pytest loads this package in every run, also when Anyorder is off."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import adapters, core

    value = getattr(adapters if name.endswith("install_all") else core, name)
    globals()[name] = value
    return value
