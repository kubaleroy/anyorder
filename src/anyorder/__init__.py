"""Anyorder shuffles every result whose order was never promised."""

from .core import Config, Engine, Site, activate, current, paused
from .adapters import install_all, uninstall_all

__version__ = "0.1.0"
__all__ = ["Config", "Engine", "Site", "activate", "current", "paused", "install_all", "uninstall_all"]
