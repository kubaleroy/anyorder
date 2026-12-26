"""What each kind of unspecified order is, in plain words, with a bad and a fixed sample."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    kind: str
    title: str  # "SQL query without ORDER BY"
    subject: str  # fits "fails when ... arrive in another order"
    why: str
    bad: str
    good: str


_FS_WHY = (
    "The operating system returns directory entries in whatever order the file system keeps them. "
    "That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies "
    "of the same directory, so it often looks stable on one machine and changes in CI."
)
_DONE_WHY = (
    "Results come back in the order the work finishes, which depends on load, network and the "
    "scheduler. Keep the submission order, or key each result by its input."
)

_ALL = (
    Topic(
        "fs", "file system listing", "the entries of this directory listing", _FS_WHY,
        "files = os.listdir(path)",
        "files = sorted(os.listdir(path))",
    ),
    Topic(
        "fs.listdir", "os.listdir()", "the names from this os.listdir()", _FS_WHY,
        "for name in os.listdir('data'):\n    load(name)",
        "for name in sorted(os.listdir('data')):\n    load(name)",
    ),
    Topic(
        "fs.scandir", "os.scandir()", "the entries from this os.scandir()", _FS_WHY,
        "for entry in os.scandir('data'):\n    load(entry.path)",
        "for entry in sorted(os.scandir('data'), key=lambda e: e.name):\n    load(entry.path)",
    ),
    Topic(
        "fs.walk", "os.walk()", "the names from this os.walk()", _FS_WHY,
        "for root, dirs, files in os.walk('data'):\n    for name in files:\n        load(root, name)",
        "for root, dirs, files in os.walk('data'):\n    dirs.sort()  # in place: also fixes the order of the walk\n"
        "    for name in sorted(files):\n        load(root, name)",
    ),
    Topic(
        "fs.glob", "glob", "the paths from this glob", _FS_WHY + " glob does not sort either.",
        "latest = glob.glob('logs/*.txt')[-1]",
        "latest = sorted(glob.glob('logs/*.txt'))[-1]",
    ),
    Topic(
        "fs.iterdir", "Path.iterdir()", "the paths from this Path.iterdir()", _FS_WHY,
        "for path in Path('data').iterdir():\n    load(path)",
        "for path in sorted(Path('data').iterdir()):\n    load(path)",
    ),
    Topic(
        "sql", "SQL query", "the rows of this query",
        "A database may return rows in any order that the query's ORDER BY does not settle.",
        'cur.execute("SELECT name FROM users")',
        'cur.execute("SELECT name FROM users ORDER BY id")',
    ),
    Topic(
        "sql.no-order-by", "SQL query without ORDER BY", "the rows of this query",
        "Without ORDER BY a database may return rows in any order. It usually looks like insertion "
        "order until an update, a vacuum, a new index, a parallel scan or another version of the "
        "database changes the plan. If only the set of rows matters, compare without order instead.",
        'cur.execute("SELECT name FROM users")\nassert cur.fetchall() == [("ann",), ("bob",)]',
        'cur.execute("SELECT name FROM users ORDER BY id")\nassert cur.fetchall() == [("ann",), ("bob",)]',
    ),
    Topic(
        "sql.ties", "SQL ORDER BY with ties", "the rows that tie in this ORDER BY",
        "ORDER BY settles only the order of rows whose sort key differs. Rows with an equal key may "
        "come back in any order. Add a unique column as the last sort key.",
        'cur.execute("SELECT name FROM users ORDER BY score DESC")',
        'cur.execute("SELECT name FROM users ORDER BY score DESC, id")',
    ),
    Topic(
        "polars", "Polars operation without maintain_order", "the rows of this Polars result",
        "Polars runs operations in parallel and promises the row order only where the documentation "
        "says so, usually behind maintain_order.",
        'df.group_by("city").len()',
        'df.group_by("city").len().sort("city")',
    ),
    Topic(
        "polars.group_by", "Polars group_by without maintain_order", "the groups of this group_by",
        "Groups come back in an order that depends on hashing and threads. Sort the result, or pass "
        "maintain_order=True to keep first-seen order (slower, and it blocks streaming).",
        'df.group_by("city").agg(pl.col("sales").sum())',
        'df.group_by("city").agg(pl.col("sales").sum()).sort("city")',
    ),
    Topic(
        "polars.unique", "Polars unique without maintain_order", "the rows of this unique()",
        "unique() returns rows in any order, and with a subset and keep='any' also any of the "
        "duplicate rows.",
        'df.unique("user")',
        'df.unique("user", keep="first", maintain_order=True)',
    ),
    Topic(
        "polars.join", "Polars join without maintain_order", "the rows of this join",
        "A join promises no row order unless maintain_order is given, not even that of the left frame.",
        'orders.join(users, on="user")',
        'orders.join(users, on="user", maintain_order="left")',
    ),
    Topic(
        "polars.sort-ties", "Polars sort with ties", "the rows that tie in this sort",
        "sort() settles only the order of rows whose key differs. Tied rows may swap unless "
        "maintain_order=True. Another sort column makes the order explicit.",
        'df.sort("score").head(3)',
        'df.sort("score", "id").head(3)',
    ),
    Topic(
        "polars.top_k", "Polars top_k or bottom_k", "the rows of this top_k()",
        "top_k() and bottom_k() promise which values are the largest or smallest, not the order "
        "they come in.",
        'df.top_k(3, by="score")',
        'df.top_k(3, by="score").sort("score", "id", descending=[True, False])',
    ),
    Topic(
        "polars.sql", "Polars SQL without ORDER BY", "the rows of this SQL query",
        "Like any SQL query, it promises an order only through ORDER BY.",
        'pl.sql("SELECT city, SUM(sales) FROM df GROUP BY city").collect()',
        'pl.sql("SELECT city, SUM(sales) FROM df GROUP BY city ORDER BY city").collect()',
    ),
    Topic(
        "polars.union", "Polars union", "the rows of this union",
        "union() may interleave the rows of its inputs. concat() keeps them one after the other.",
        'pl.union([a, b])',
        'pl.concat([a, b])',
    ),
    Topic(
        "polars.value_counts", "Polars value_counts", "the rows of this value_counts()",
        "Values come back in any order. sort=True orders by count, but equal counts still tie.",
        's.value_counts()',
        's.value_counts().sort("count", s.name, descending=[True, False])',
    ),
    Topic(
        "pandas", "pandas sort with ties", "the rows that tie in this sort",
        "The default sorting algorithm in pandas is not stable: rows with an equal key may swap.",
        'df.sort_values("score").head(3)',
        'df.sort_values(["score", "id"]).head(3)',
    ),
    Topic(
        "set", "iteration over a set", "the items of this set",
        "A set has no order. For strings and bytes the order changes with every Python process, "
        "because their hashes are randomised (PYTHONHASHSEED). To drop duplicates and keep the "
        "order, use dict.fromkeys(items).",
        'tags = {"b", "a"}\nprint(",".join(tags))',
        'tags = {"b", "a"}\nprint(",".join(sorted(tags)))',
    ),
    Topic(
        "redis", "Redis command without a promised order", "the items of this Redis reply",
        "Redis keeps sets and keys in hash tables, so commands such as SMEMBERS and SCAN reply in "
        "an order that depends on the size and history of the table.",
        'names = list(r.smembers("names"))',
        'names = sorted(r.smembers("names"))',
    ),
    Topic(
        "futures", "results in order of completion", "the results of these futures", _DONE_WHY,
        "for f in as_completed(futures):\n    out.append(f.result())",
        "for f in futures:  # the order of submission\n    out.append(f.result())",
    ),
    Topic(
        "futures.as_completed", "concurrent.futures.as_completed()",
        "the futures from this as_completed()", _DONE_WHY,
        "futures = [pool.submit(fetch, u) for u in urls]\n"
        "pages = [f.result() for f in as_completed(futures)]",
        "pages = list(pool.map(fetch, urls))  # same order as urls",
    ),
    Topic(
        "futures.wait", "concurrent.futures.wait()", "the futures from this wait()",
        "wait() returns sets, and a set has no order. Loop over your own list of futures.",
        "done, _ = wait(futures)\npages = [f.result() for f in done]",
        "wait(futures)\npages = [f.result() for f in futures]",
    ),
    Topic(
        "asyncio", "asyncio results in order of completion", "the results of these tasks", _DONE_WHY,
        "pages = [await t for t in asyncio.as_completed(tasks)]",
        "pages = await asyncio.gather(*tasks)  # same order as tasks",
    ),
    Topic(
        "multiprocessing", "imap_unordered()", "the results of this imap_unordered()", _DONE_WHY,
        "pages = list(pool.imap_unordered(fetch, urls))",
        "pages = list(pool.imap(fetch, urls))  # same order as urls",
    ),
)

TOPICS = {t.kind: t for t in _ALL}


def topic_for(kind: str) -> Topic:
    """The topic of a kind, or of its nearest parent, or a general one."""
    name = kind
    while name:
        if name in TOPICS:
            return TOPICS[name]
        name = name.rpartition(".")[0]
    return Topic(
        kind, f"result of unspecified order ({kind})", "the items of this result",
        "The source does not promise the order of its results. Sort them, or do not depend on the order.",
        "items = list(source)", "items = sorted(source)",
    )


def matching(query: str) -> list[Topic]:
    """Topics for `anyorder explain QUERY`: "fs", "fs.*", "sql.no", "polars.group_by"."""
    query = query.strip().lower().rstrip("*").rstrip(".")
    if query in TOPICS:
        found = [t for k, t in TOPICS.items() if k == query or k.startswith(query + ".")]
    else:
        found = [t for k, t in TOPICS.items() if query and k.startswith(query)]
    family = query.partition(".")[0]
    if not found and family in TOPICS:
        found = [topic_for(query)]
    return found
