"""Redis commands whose reply lists the members of an unordered collection.

Lists, sorted sets and streams have an order and are never touched, nor are the sets that the
client returns as Python sets. An unchanged key keeps its order: HKEYS, HVALS and HGETALL of one
hash are permuted alike, so that zip(hkeys, hvals) still works.
"""

from __future__ import annotations

import functools
from typing import Any

from .. import core
from .._patch import Patcher

# command: (what the order depends on, fix)
_COMMANDS = {
    "KEYS": ("keys", "sort it: sorted(r.keys(pattern))"),
    "SCAN": ("scan", "sort it: sorted(r.scan_iter(match=pattern))"),
    "SSCAN": ("sscan", "sort it: sorted(r.sscan_iter(key))"),
    "HSCAN": ("hash", "sort it: sorted(r.hscan_iter(key))"),
    "HGETALL": ("hash", "sort the fields: dict(sorted(r.hgetall(key).items()))"),
    "HKEYS": ("hash", "sort it: sorted(r.hkeys(key))"),
    "HVALS": ("hash", "pick the values by field: r.hmget(key, [\"a\", \"b\"])"),
}
# These come back as sets, except where a client or an option leaves the reply as it is.
_COMMANDS.update(
    {
        command: ("set", f"sort it: sorted(r.{command.lower()}(...))")
        for command in ("SMEMBERS", "SINTER", "SUNION", "SDIFF")
    }
)
_PAGED = {"SCAN", "SSCAN", "HSCAN"}


def _reorder(args: Any, reply: Any) -> Any:
    engine = core.current()
    if engine is None or not args:
        return reply
    command = _text(args[0]).upper()
    if command not in _COMMANDS:
        return reply
    if command not in _PAGED:
        return _reorder_items(engine, command, args, "0", reply)
    if not isinstance(reply, (tuple, list)) or len(reply) != 2:
        return reply
    # An iteration returns page after page; only the order within a page is ours to change.
    cursor = _text(args[1 if command == "SCAN" else 2])
    page = _reorder_items(engine, command, args, cursor, reply[1])
    return reply if page is reply[1] else type(reply)((reply[0], page))


def _reorder_items(engine: core.Engine, command: str, args: Any, cursor: str, reply: Any) -> Any:
    if type(reply) not in (list, dict):
        return reply
    items = list(reply)
    source, fix = _COMMANDS[command]
    name = " ".join(map(_text, args[1:])) if source != "hash" else _text(args[1])
    perm = engine.order(
        f"redis.{command.lower()}",
        items,
        fix=fix,
        detail=" ".join(map(_text, args))[:300],
        salt=f"redis:{source}:{name}:{cursor}",
    )
    if perm is None:
        return reply
    if isinstance(reply, dict):
        return {items[i]: reply[items[i]] for i in perm}
    return [items[i] for i in perm]


def _text(value: Any) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def _patch_client(patch: Patcher, module: Any) -> None:
    client = getattr(module, "Redis", None) or module.Valkey
    execute_command = client.execute_command

    @functools.wraps(execute_command)
    def replacement(self: Any, *args: Any, **options: Any) -> Any:
        return _reorder(args, execute_command(self, *args, **options))

    patch.setattr(client, "execute_command", replacement)

    execute = module.Pipeline.execute

    @functools.wraps(execute)
    def pipeline_replacement(self: Any, *args: Any, **options: Any) -> Any:
        commands = [command[0] for command in self.command_stack]
        return _reorder_all(commands, execute(self, *args, **options))

    patch.setattr(module.Pipeline, "execute", pipeline_replacement)


def _patch_async_client(patch: Patcher, module: Any) -> None:
    client = getattr(module, "Redis", None) or module.Valkey
    execute_command = client.execute_command

    @functools.wraps(execute_command)
    async def replacement(self: Any, *args: Any, **options: Any) -> Any:
        return _reorder(args, await execute_command(self, *args, **options))

    patch.setattr(client, "execute_command", replacement)

    execute = module.Pipeline.execute

    @functools.wraps(execute)
    async def pipeline_replacement(self: Any, *args: Any, **options: Any) -> Any:
        commands = [command[0] for command in self.command_stack]
        return _reorder_all(commands, await execute(self, *args, **options))

    patch.setattr(module.Pipeline, "execute", pipeline_replacement)


def _reorder_all(commands: list[Any], replies: Any) -> Any:
    if core.current() is None or type(replies) is not list or len(replies) != len(commands):
        return replies
    return [_reorder(args, reply) for args, reply in zip(commands, replies)]


def install(patch: Patcher) -> None:
    for package in ("redis", "valkey"):
        patch.when_imported(f"{package}.client", functools.partial(_patch_client, patch))
        patch.when_imported(
            f"{package}.asyncio.client", functools.partial(_patch_async_client, patch)
        )
