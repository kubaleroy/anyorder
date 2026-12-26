// Generated from src/anyorder/explain.py by scripts/topics.py. Do not edit.
import type { Topic } from "./explain";

export const TOPICS: Record<string, Topic> = {
  "fs": {
    "kind": "fs",
    "title": "file system listing",
    "subject": "the entries of this directory listing",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI.",
    "bad": "files = os.listdir(path)",
    "good": "files = sorted(os.listdir(path))"
  },
  "fs.listdir": {
    "kind": "fs.listdir",
    "title": "os.listdir()",
    "subject": "the names from this os.listdir()",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI.",
    "bad": "for name in os.listdir('data'):\n    load(name)",
    "good": "for name in sorted(os.listdir('data')):\n    load(name)"
  },
  "fs.scandir": {
    "kind": "fs.scandir",
    "title": "os.scandir()",
    "subject": "the entries from this os.scandir()",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI.",
    "bad": "for entry in os.scandir('data'):\n    load(entry.path)",
    "good": "for entry in sorted(os.scandir('data'), key=lambda e: e.name):\n    load(entry.path)"
  },
  "fs.walk": {
    "kind": "fs.walk",
    "title": "os.walk()",
    "subject": "the names from this os.walk()",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI.",
    "bad": "for root, dirs, files in os.walk('data'):\n    for name in files:\n        load(root, name)",
    "good": "for root, dirs, files in os.walk('data'):\n    dirs.sort()  # in place: also fixes the order of the walk\n    for name in sorted(files):\n        load(root, name)"
  },
  "fs.glob": {
    "kind": "fs.glob",
    "title": "glob",
    "subject": "the paths from this glob",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI. glob does not sort either.",
    "bad": "latest = glob.glob('logs/*.txt')[-1]",
    "good": "latest = sorted(glob.glob('logs/*.txt'))[-1]"
  },
  "fs.iterdir": {
    "kind": "fs.iterdir",
    "title": "Path.iterdir()",
    "subject": "the paths from this Path.iterdir()",
    "why": "The operating system returns directory entries in whatever order the file system keeps them. That order differs between ext4, APFS, NTFS and overlay file systems, and between two copies of the same directory, so it often looks stable on one machine and changes in CI.",
    "bad": "for path in Path('data').iterdir():\n    load(path)",
    "good": "for path in sorted(Path('data').iterdir()):\n    load(path)"
  },
  "sql": {
    "kind": "sql",
    "title": "SQL query",
    "subject": "the rows of this query",
    "why": "A database may return rows in any order that the query's ORDER BY does not settle.",
    "bad": "cur.execute(\"SELECT name FROM users\")",
    "good": "cur.execute(\"SELECT name FROM users ORDER BY id\")"
  },
  "sql.no-order-by": {
    "kind": "sql.no-order-by",
    "title": "SQL query without ORDER BY",
    "subject": "the rows of this query",
    "why": "Without ORDER BY a database may return rows in any order. It usually looks like insertion order until an update, a vacuum, a new index, a parallel scan or another version of the database changes the plan. If only the set of rows matters, compare without order instead.",
    "bad": "cur.execute(\"SELECT name FROM users\")\nassert cur.fetchall() == [(\"ann\",), (\"bob\",)]",
    "good": "cur.execute(\"SELECT name FROM users ORDER BY id\")\nassert cur.fetchall() == [(\"ann\",), (\"bob\",)]"
  },
  "sql.ties": {
    "kind": "sql.ties",
    "title": "SQL ORDER BY with ties",
    "subject": "the rows that tie in this ORDER BY",
    "why": "ORDER BY settles only the order of rows whose sort key differs. Rows with an equal key may come back in any order. Add a unique column as the last sort key.",
    "bad": "cur.execute(\"SELECT name FROM users ORDER BY score DESC\")",
    "good": "cur.execute(\"SELECT name FROM users ORDER BY score DESC, id\")"
  },
  "polars": {
    "kind": "polars",
    "title": "Polars operation without maintain_order",
    "subject": "the rows of this Polars result",
    "why": "Polars runs operations in parallel and promises the row order only where the documentation says so, usually behind maintain_order.",
    "bad": "df.group_by(\"city\").len()",
    "good": "df.group_by(\"city\").len().sort(\"city\")"
  },
  "polars.group_by": {
    "kind": "polars.group_by",
    "title": "Polars group_by without maintain_order",
    "subject": "the groups of this group_by",
    "why": "Groups come back in an order that depends on hashing and threads. Sort the result, or pass maintain_order=True to keep first-seen order (slower, and it blocks streaming).",
    "bad": "df.group_by(\"city\").agg(pl.col(\"sales\").sum())",
    "good": "df.group_by(\"city\").agg(pl.col(\"sales\").sum()).sort(\"city\")"
  },
  "polars.unique": {
    "kind": "polars.unique",
    "title": "Polars unique without maintain_order",
    "subject": "the rows of this unique()",
    "why": "unique() returns rows in any order, and with a subset and keep='any' also any of the duplicate rows.",
    "bad": "df.unique(\"user\")",
    "good": "df.unique(\"user\", keep=\"first\", maintain_order=True)"
  },
  "polars.join": {
    "kind": "polars.join",
    "title": "Polars join without maintain_order",
    "subject": "the rows of this join",
    "why": "A join promises no row order unless maintain_order is given, not even that of the left frame.",
    "bad": "orders.join(users, on=\"user\")",
    "good": "orders.join(users, on=\"user\", maintain_order=\"left\")"
  },
  "polars.sort-ties": {
    "kind": "polars.sort-ties",
    "title": "Polars sort with ties",
    "subject": "the rows that tie in this sort",
    "why": "sort() settles only the order of rows whose key differs. Tied rows may swap unless maintain_order=True. Another sort column makes the order explicit.",
    "bad": "df.sort(\"score\").head(3)",
    "good": "df.sort(\"score\", \"id\").head(3)"
  },
  "polars.top_k": {
    "kind": "polars.top_k",
    "title": "Polars top_k or bottom_k",
    "subject": "the rows of this top_k()",
    "why": "top_k() and bottom_k() promise which values are the largest or smallest, not the order they come in.",
    "bad": "df.top_k(3, by=\"score\")",
    "good": "df.top_k(3, by=\"score\").sort(\"score\", \"id\", descending=[True, False])"
  },
  "polars.sql": {
    "kind": "polars.sql",
    "title": "Polars SQL without ORDER BY",
    "subject": "the rows of this SQL query",
    "why": "Like any SQL query, it promises an order only through ORDER BY.",
    "bad": "pl.sql(\"SELECT city, SUM(sales) FROM df GROUP BY city\").collect()",
    "good": "pl.sql(\"SELECT city, SUM(sales) FROM df GROUP BY city ORDER BY city\").collect()"
  },
  "polars.union": {
    "kind": "polars.union",
    "title": "Polars union",
    "subject": "the rows of this union",
    "why": "union() may interleave the rows of its inputs. concat() keeps them one after the other.",
    "bad": "pl.union([a, b])",
    "good": "pl.concat([a, b])"
  },
  "polars.value_counts": {
    "kind": "polars.value_counts",
    "title": "Polars value_counts",
    "subject": "the rows of this value_counts()",
    "why": "Values come back in any order. sort=True orders by count, but equal counts still tie.",
    "bad": "s.value_counts()",
    "good": "s.value_counts().sort(\"count\", s.name, descending=[True, False])"
  },
  "pandas": {
    "kind": "pandas",
    "title": "pandas sort with ties",
    "subject": "the rows that tie in this sort",
    "why": "The default sorting algorithm in pandas is not stable: rows with an equal key may swap.",
    "bad": "df.sort_values(\"score\").head(3)",
    "good": "df.sort_values([\"score\", \"id\"]).head(3)"
  },
  "set": {
    "kind": "set",
    "title": "iteration over a set",
    "subject": "the items of this set",
    "why": "A set has no order. For strings and bytes the order changes with every Python process, because their hashes are randomised (PYTHONHASHSEED). To drop duplicates and keep the order, use dict.fromkeys(items).",
    "bad": "tags = {\"b\", \"a\"}\nprint(\",\".join(tags))",
    "good": "tags = {\"b\", \"a\"}\nprint(\",\".join(sorted(tags)))"
  },
  "redis": {
    "kind": "redis",
    "title": "Redis command without a promised order",
    "subject": "the items of this Redis reply",
    "why": "Redis keeps sets and keys in hash tables, so commands such as SMEMBERS and SCAN reply in an order that depends on the size and history of the table.",
    "bad": "names = list(r.smembers(\"names\"))",
    "good": "names = sorted(r.smembers(\"names\"))"
  },
  "futures": {
    "kind": "futures",
    "title": "results in order of completion",
    "subject": "the results of these futures",
    "why": "Results come back in the order the work finishes, which depends on load, network and the scheduler. Keep the submission order, or key each result by its input.",
    "bad": "for f in as_completed(futures):\n    out.append(f.result())",
    "good": "for f in futures:  # the order of submission\n    out.append(f.result())"
  },
  "futures.as_completed": {
    "kind": "futures.as_completed",
    "title": "concurrent.futures.as_completed()",
    "subject": "the futures from this as_completed()",
    "why": "Results come back in the order the work finishes, which depends on load, network and the scheduler. Keep the submission order, or key each result by its input.",
    "bad": "futures = [pool.submit(fetch, u) for u in urls]\npages = [f.result() for f in as_completed(futures)]",
    "good": "pages = list(pool.map(fetch, urls))  # same order as urls"
  },
  "futures.wait": {
    "kind": "futures.wait",
    "title": "concurrent.futures.wait()",
    "subject": "the futures from this wait()",
    "why": "wait() returns sets, and a set has no order. Loop over your own list of futures.",
    "bad": "done, _ = wait(futures)\npages = [f.result() for f in done]",
    "good": "wait(futures)\npages = [f.result() for f in futures]"
  },
  "asyncio": {
    "kind": "asyncio",
    "title": "asyncio results in order of completion",
    "subject": "the results of these tasks",
    "why": "Results come back in the order the work finishes, which depends on load, network and the scheduler. Keep the submission order, or key each result by its input.",
    "bad": "pages = [await t for t in asyncio.as_completed(tasks)]",
    "good": "pages = await asyncio.gather(*tasks)  # same order as tasks"
  },
  "multiprocessing": {
    "kind": "multiprocessing",
    "title": "imap_unordered()",
    "subject": "the results of this imap_unordered()",
    "why": "Results come back in the order the work finishes, which depends on load, network and the scheduler. Keep the submission order, or key each result by its input.",
    "bad": "pages = list(pool.imap_unordered(fetch, urls))",
    "good": "pages = list(pool.imap(fetch, urls))  # same order as urls"
  }
};
