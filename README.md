# Anyorder

> **Made with AI:** Unfortunately, this project was largely made by an AI, Anthropic's Claude Opus 5.6, and not written by hand by a person. I know some people are strongly against that, and I'm sorry if that includes you. I'd rather be open about it.

Your test passes because the rows came back in a lucky order. Anyorder finds the line that relies on luck.

A SQL query without `ORDER BY`, a directory listing, a set, a Polars `group_by`: none of them promise
an order. They look stable on your machine, then change in CI, on another file system, after a
database upgrade, or on more data. Anyorder reruns each passing test with exactly those results
shuffled. If the test now fails, it searches for the line responsible and tells you the fix.

```
$ pytest --anyorder

Passes normally, fails when the rows of this query arrive in another order.

shop.py:6 in newest_customers
    return [name for (name,) in db.execute(

Source     SQL query without ORDER BY [sql.no-order-by]
SQL        SELECT name FROM customers WHERE active = 1
Before     ('Ada',), ('Bob',), ('Cy',)
After      ('Cy',), ('Bob',), ('Ada',)
Fix        add ORDER BY to the query

Error      AssertionError: assert ['Cy', 'Bob', 'Ada'] == ['Ada', 'Bob', 'Cy']
Reproduce  pytest test_shop.py::test_customers \
           --anyorder-replay=reverse:0:test:sql.no-order-by@shop.py:6
```

## Scripts and data pipelines, without tests

```
$ anyorder run report.py

Prints or writes different values when the rows that tie in this sort arrive in
another order.

report.py:4
    top = df.sort("sales", descending=True).head(1)

Fix        break ties: .sort("sales", "<unique column>"), or pass
           maintain_order=True
Change     stdout: `Praha Praha` is gone, `Praha Plzen` appeared
```

It separates "same rows, other order" from "different values". The second kind is a wrong answer
that nobody notices.

## Install

Python 3.10 or later. No dependencies.

```sh
pip install anyorder
pytest --anyorder        # your test suite
anyorder run script.py   # a script: it really runs, several times, so use test data
```

Nothing happens to a test run without `--anyorder`.

## What it shuffles

| Family | Shuffled | Left alone |
|---|---|---|
| Files | `os.listdir`, `scandir`, `walk`, `glob`, `Path.iterdir/glob/rglob` | anything you pass through `sorted` |
| SQL | rows without `ORDER BY`; rows that tie in `ORDER BY` when the key is selected | orders the query settles, and queries it isn't sure about |
| Drivers | sqlite3, aiosqlite, DuckDB, psycopg 3, psycopg2, asyncpg, PyMySQL, and Django and SQLAlchemy on top of them | server-side cursors, COPY |
| Polars | `group_by`, `join`, `unique`, `value_counts`, `partition_by`, sort ties and more, eager and lazy ([table](https://github.com/kubaleroy/anyorder/blob/main/docs/polars.md)) | `maintain_order=True`, or any order the docs promise |
| pandas | ties under the default, unstable sort | everything else, because pandas keeps order |
| Sets | iteration, `list(s)`, `",".join(s)`, `s.pop()`, unpacking | dicts, which are ordered; sets of only numbers, which CPython iterates alike every time (`ANYORDER_NUMBER_SETS=1` includes them) |
| Concurrency | `as_completed` (futures, asyncio), `imap_unordered` | `Executor.map`, `gather` |
| Stores | Redis and Valkey `KEYS`, `SCAN`, hashes; MongoDB `find` without a sort | lists, streams, sorted sets, capped collections |

`anyorder explain sql.ties` explains a kind with a wrong and a right example.

The rule behind the table: a shuffled order is always one the real source was allowed to return. When
Anyorder can't tell, it doesn't shuffle.

## How it finds the line

1. It runs the test normally and notes every result of unspecified order. A test that meets none
   runs once and costs nothing more.
2. It reruns the test with fresh fixtures, first with those results reversed, then in random orders.
3. If a rerun fails, it shuffles fewer and fewer lines until only the guilty ones are left.
4. It confirms: the test passes without shuffling, and fails again with only those lines shuffled.

The orders depend only on a seed, so the printed command reproduces the failure.

## Settings

```toml
[tool.pytest.ini_options]
anyorder = true                      # same as --anyorder
anyorder_mode = "warn"               # report, but don't fail: a good way to start
anyorder_rounds = "3"
anyorder_ignore = ["set"]            # a kind or a whole family
anyorder_ignore_files = ["vendor/*"]
```

For one line, write `# anyorder: ignore` at its end. For one test, use `@pytest.mark.anyorder(False)`.
`--anyorder-isolate` does the reruns in new processes, which also covers module and session
fixtures. It works with pytest-xdist.

In CI, `anyorder test --format github` marks the lines in a pull request. `sarif`, `html` and `json`
work too. There is also a small [VS Code extension](https://github.com/kubaleroy/anyorder/tree/main/editors/vscode).

## Tried on real packages

Anyorder ran on the test suites of 27 packages from PyPI in December 2026. It pointed at seven lines
in the packages' own code. Three examples, each confirmed without Anyorder:

- **utilsforecast 0.2.17**, `feature_engineering.py:235`. A Polars join without `maintain_order`,
  whose result is later glued to other columns by position. With Polars 1.31 set to its streaming engine, about
  1.09 million of 1.2 million rows silently got the wrong month. The in-memory
  engine and Polars 2.2 kept the order in the same script, which is why nobody notices.
- **networkx 3.7**, `algorithms/chordal.py:329`. `max()` over a set breaks ties by hash order.
  `find_induced_nodes` on the documented example, with string names, returned too few nodes in 4 of 12
  Python processes.
- **django-guardian 3.5.4**, `shortcuts.py:510`. `get_groups_with_perms(attach_perms=True)` returns each
  group's permissions in whatever order the database chose. The sibling function for users sorts them.

Another 144 failing tests were order-dependent only in the test itself. Some came from sets of
numbers in networkx, which Anyorder no longer shuffles. The trials also exposed four cases where
Anyorder itself was wrong or in the way; those are fixed. Suites took 1 to 2 times as long. Details are in [docs/trials.md](https://github.com/kubaleroy/anyorder/blob/main/docs/trials.md).

## What it can't do

- It only finds what your tests or your script reach. If no assertion notices, nothing fails.
- Ties in `ORDER BY` are missed when the sort key isn't among the selected columns.
- Results read at import time or in child processes aren't shuffled.
- Shared fixtures aren't rerun unless you use `--anyorder-isolate`.
- Reading a result early to shuffle it can change when a database lock is released.
- It reruns tests in the same process. A test that can't pass twice, or that visibly changes a shared
  fixture or a global, is rerun in a new process, and listed as skipped if that doesn't work either.
- What a test leaves in a file or a database server is left there once per rerun, so a later test may
  fail that passes without `--anyorder`. The report says so when that is possible. Mark the test that
  leaves things behind with `@pytest.mark.anyorder(False)`. Until your suite is clean, run Anyorder as a
  separate CI job in `warn` mode.
- Tests that pytest-rerunfailures may repeat aren't checked.
- On Python 3.10 a call in a chain of several lines may be reported at the line where the chain starts.

## Similar tools

[pytest-randomly](https://github.com/pytest-dev/pytest-randomly) shuffles the order of the tests
themselves. [flakewhy](https://github.com/hamarshehmhmd/flakewhy) and
[pytest-flakedoctor](https://github.com/Therealdk8890/pytest-flakedoctor) diagnose a flaky test by
varying test order, time zone or hash seed. NonDex does for Java collections what Anyorder does here.
They go well together: Anyorder looks for tests that aren't flaky yet.

## Development

```sh
pip install -e '.[dev]'
pytest -n 4
```

The [design notes](https://github.com/kubaleroy/anyorder/blob/main/docs/DESIGN.md) explain the parts and how to write an adapter.

MIT licensed.
