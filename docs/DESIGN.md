# Anyorder design

Anyorder reruns a passing test with every result of *unspecified* order shuffled. If the test
then fails, it searches for the smallest set of source lines responsible and names them.

## The one rule: no false alarms
A shuffle must always be an order the real source could legally have returned. If an order is
promised (ORDER BY on unique keys, `maintain_order=True`, dicts, `sorted`), never touch it. When you
cannot tell, do not shuffle. A missed bug is acceptable; blaming correct code is not.
Values, types, lengths, cursor semantics and exceptions must be identical to the original.
"In practice always this order" (SQLite rowid order, ext4 listing order) is NOT a promise; those are the bugs we hunt.

## Parts
- `core.py`: Engine, Site, Config, `current()`, `paused()`. Read it first. Do not change its API; ask the lead.
- `_patch.py`: Patcher (reversible patching, `when_imported`).
- `adapters/<name>.py`: one `install(patch)` each. No active engine = exact passthrough and near-zero cost.
- `model.py`: Finding and Report, shared by plugin, CLI and output formats.
- `search.py`: delta debugging over site keys.
- `pytest_plugin.py` (options only, loaded in every pytest run, so it imports nothing), `_checking.py`,
  `_shared.py` (which tests must not run twice in one process), `runner.py`: the pytest side. `cli.py`, `output.py`: command line and formats.

## Adapter conventions
- `kind` is `<family>.<what>`: `fs.listdir`, `sql.no-order-by`, `sql.ties`, `polars.group_by`, `set.iter`, `futures.as_completed`.
- `fix` is one short imperative line naming the concrete change, e.g. `sort it: sorted(os.listdir(path))`.
- `detail` is short context (SQL text squeezed to one line, max 300 chars).
- Do own work that touches other patched functions inside `core.paused()`.
- Buffering must respect `config.max_items` and must not change laziness in a way that can deadlock or
  exhaust memory: if a source is longer, yield it unshuffled.
- Never touch the global `random` state. Never import a third-party library that the program did not import.
- Support Python 3.10 to 3.15. Core has zero runtime dependencies; vendor nothing.
- Code style: small functions, type hints, comments only for what the code cannot say.

## Working in this repo
Shared tree at /home/user/second/anyorder, venv at /home/user/second/v (`. /home/user/second/v/bin/activate`).
Several agents work here at once: edit only the files you own, run only your own test files, and commit
only your own paths: `git add <paths> && git commit -m "..." -- <paths>` (retry if the index is locked).
End commit messages with:
Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01PLDLTw18nCM4ePXhcMMDz4
Tests must use real libraries, not mocks, and include cases that must NOT be shuffled. If you need a change
in a file you don't own, put it in your final report. Final report: max 200 words, what works, known gaps, requests.
