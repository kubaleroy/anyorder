"""Find the smallest set of sites whose shuffling makes the target fail (delta debugging)."""

from __future__ import annotations

from typing import Callable, Iterable, Mapping, Sequence


def minimize(
    keys: Sequence[str],
    fails: Callable[[frozenset[str]], bool],
    budget: int = 40,
    salts: "Mapping[str, Iterable[str]] | None" = None,
) -> tuple[list[str], bool]:
    """Return (culprits, minimal). `fails(subset)` reruns the target with only those sites on.

    Precondition: fails(all keys) was already seen to be true. minimal is False if the budget
    of reruns ran out first.

    salts maps a key to SiteStats.salts. Lines that read the same source see the same order in
    real life, so they are switched on and off together. Otherwise code that pairs two listings
    of one directory would be blamed for a disagreement that cannot happen.
    """
    spent = 0

    def check(units: list[tuple[str, ...]]) -> bool:
        nonlocal spent
        spent += 1
        return fails(frozenset(key for unit in units for key in unit))

    units, minimal = _ddmin(_groups(keys, salts or {}), check, lambda: spent >= budget)
    flat = [key for unit in units for key in unit]
    if minimal and any(len(unit) > 1 for unit in units):
        # The group fails as a whole, so the bug is real. Now one line of it may do.
        lines, minimal = _ddmin([(key,) for key in flat], check, lambda: spent >= budget)
        flat = [key for unit in lines for key in unit]
    order = {key: i for i, key in enumerate(keys)}
    return sorted(flat, key=order.__getitem__), minimal


def _groups(keys: Sequence[str], salts: Mapping[str, Iterable[str]]) -> list[tuple[str, ...]]:
    """Connected components of keys that share a salt, in order of first appearance."""
    parent = {key: key for key in keys}

    def root(key: str) -> str:
        while parent[key] != key:
            key = parent[key]
        return key

    owner: dict[str, str] = {}
    for key in keys:
        for salt in salts.get(key, ()):
            parent[root(key)] = root(owner.setdefault(salt, key))
    groups: dict[str, list[str]] = {}
    for key in keys:
        groups.setdefault(root(key), []).append(key)
    return [tuple(group) for group in groups.values()]


def _ddmin(
    units: list[tuple[str, ...]],
    check: Callable[[list[tuple[str, ...]]], bool],
    spent: Callable[[], bool],
) -> tuple[list[tuple[str, ...]], bool]:
    parts = 2
    while len(units) > 1:
        size = max(1, len(units) // parts)
        chunks = [units[i : i + size] for i in range(0, len(units), size)]
        smaller = [(chunk, 2) for chunk in chunks if len(chunk) < len(units)]
        if len(chunks) > 2:
            smaller += [([u for u in units if u not in chunk], max(parts - 1, 2)) for chunk in chunks]
        for subset, next_parts in smaller:
            if spent():
                return units, False
            if check(subset):
                units, parts = subset, next_parts
                break
        else:
            if size == 1:
                break
            parts = min(len(units), parts * 2)
    return units, True
