"""Reversible monkeypatching, and patching a library only once the program imports it."""

from __future__ import annotations

import importlib.abc
import importlib.util
import sys
from typing import Any, Callable

_MISSING = object()


class Patcher:
    def __init__(self) -> None:
        self._undo: list[tuple[Any, str, Any]] = []
        self._hooks: list[tuple[str, Callable[[Any], None]]] = []

    def setattr(self, obj: Any, name: str, value: Any) -> None:
        own = vars(obj).get(name, _MISSING) if hasattr(obj, "__dict__") else getattr(obj, name)
        setattr(obj, name, value)
        self._undo.append((obj, name, own))

    def when_imported(self, module: str, func: Callable[[Any], None]) -> None:
        """Call func(module) now if it is imported, else right after its first import."""
        if module in sys.modules:
            func(sys.modules[module])
            return
        self._hooks.append((module, func))
        _finder.add(module, func)

    def undo(self) -> None:
        for module, func in self._hooks:
            _finder.remove(module, func)
        self._hooks.clear()
        while self._undo:
            obj, name, old = self._undo.pop()
            if old is _MISSING:
                delattr(obj, name)
            else:
                setattr(obj, name, old)


class _PostImportFinder(importlib.abc.MetaPathFinder):
    def __init__(self) -> None:
        self.hooks: dict[str, list[Callable[[Any], None]]] = {}
        self._busy: set[str] = set()

    def add(self, module: str, func: Callable[[Any], None]) -> None:
        self.hooks.setdefault(module, []).append(func)
        if self not in sys.meta_path:
            sys.meta_path.insert(0, self)

    def remove(self, module: str, func: Callable[[Any], None]) -> None:
        funcs = self.hooks.get(module, [])
        if func in funcs:
            funcs.remove(func)
        if not funcs:
            self.hooks.pop(module, None)
        if not self.hooks and self in sys.meta_path:
            sys.meta_path.remove(self)

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        if name not in self.hooks or name in self._busy:
            return None
        self._busy.add(name)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            self._busy.discard(name)
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        loader, original = spec.loader, spec.loader.exec_module

        def exec_module(module: Any) -> None:
            original(module)
            for func in list(self.hooks.get(name, ())):
                func(module)

        try:
            loader.exec_module = exec_module  # type: ignore[method-assign]
        except AttributeError:
            pass
        return spec


_finder = _PostImportFinder()
