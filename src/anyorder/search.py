"""Find the smallest set of sites whose shuffling makes the target fail (delta debugging)."""

from __future__ import annotations

from typing import Callable, Sequence


def minimize(keys: Sequence[str], fails: Callable[[frozenset[str]], bool], budget: int = 40) -> tuple[list[str], bool]:
    """Return (culprits, minimal). `fails(subset)` reruns the target with only those sites on.

    Precondition: fails(all keys) was already seen to be true. minimal is False if the budget
    of reruns ran out first.
    """
    keys = list(keys)
    spent = 0

    def check(subset: list[str]) -> bool:
        nonlocal spent
        spent += 1
        return fails(frozenset(subset))

    parts = 2
    while len(keys) > 1:
        size = max(1, len(keys) // parts)
        chunks = [keys[i : i + size] for i in range(0, len(keys), size)]
        for chunk in chunks:
            if spent >= budget:
                return keys, False
            if len(chunk) < len(keys) and check(chunk):
                keys, parts = chunk, 2
                break
        else:
            for chunk in chunks if len(chunks) > 2 else ():
                if spent >= budget:
                    return keys, False
                rest = [k for k in keys if k not in chunk]
                if rest and check(rest):
                    keys, parts = rest, max(parts - 1, 2)
                    break
            else:
                if size == 1:
                    return keys, True
                parts = min(len(keys), parts * 2)
    return keys, True
