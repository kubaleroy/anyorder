# polars and pandas: which orders are promised

Anyorder shuffles only what the documentation leaves open. "Doc" quotes the docstring of polars 2.2
(1.44 says the same). The [polars 2 upgrade guide](https://docs.polars.io/releases/upgrade/2/) adds:
"The streaming engine does not guarantee row order for operations that don't require it (`unpivot`,
`group_by`, joins, ...)", and since 2.0 lazy queries use that engine by default.

## polars: shuffled

| Operation | Promise | Source |
|---|---|---|
| `group_by(...)`: `agg`, `len`, `first`, `all`, ..., iteration | none on groups; rows inside a group keep their order | `group_by`, `maintain_order`: "Ensure that the order of the groups is consistent with the input data"; "Within each group, the order of rows is always preserved" |
| `group_by(...)`: `head`, `tail`, `map_groups` | same, so whole groups move | same |
| `unique` | none | `maintain_order`: "Keep the same order as the original DataFrame" (default False) |
| `join`, every `how`, `maintain_order` None or "none" | none | "Do not rely on any observed ordering without explicitly setting this parameter" |
| `join_where` | none | "The row order of the input DataFrames is not preserved" |
| `unpivot` | none | "The resulting row order is unspecified" |
| `pivot(maintain_order=False)`, the default of `LazyFrame.pivot` | none | "Ensure the values of `index` are sorted by discovery order" |
| `top_k`, `bottom_k`, `top_k_by`, `bottom_k_by` (frame, Series, Expr) | none | "The output is not guaranteed to be in any particular order" |
| `partition_by(maintain_order=False)` | none on groups | "Ensure that the order of the groups is consistent with the input data" |
| `unique`, `mode` (Series, Expr) | none | `maintain_order`: "Maintain order of data" (default False) |
| `value_counts` (Series, Expr) | none | "If set to False (default), the order is non-deterministic" |
| `Series.value_counts(sort=True)` | by count; equal counts are open | "Sort the output by count, in descending order" |
| `sort`, `Expr.sort_by` | by key; rows with equal keys are open | `maintain_order`: "Whether the order should be maintained if elements are equal" (default False) |
| `pl.union` | none | "This function does not guarantee any specific ordering of rows" |
| SQL whose top level has JOIN, GROUP BY, DISTINCT, UNION, INTERSECT or EXCEPT and no ORDER BY | none | runs on the operations above |

## polars: left alone

| Operation | Why |
|---|---|
| anything with `maintain_order=True`, `"left"`, `"right"`, `"left_right"`, `"right_left"` | promised. For `"left"`, only the order among the matches of one left row is open; that is not hunted |
| `DataFrame.pivot`, `partition_by`, `update` by default | they default to keeping the order |
| `filter`, `head`, `explode`, `with_columns`, `pl.concat`, plain SQL `SELECT ... WHERE`, `UNION ALL` | order kept; the docs of `union` point to `concat` for a predictable order |
| `rolling`, `group_by_dynamic`, `join_asof`, `scan_*`/`read_*` of several files | the docs do not say that the order is open |
| `unique_counts`, `arg_unique` | "in the order of appearance", or not stated |
| which row `unique(keep="any")` keeps, which ties `top_k` picks | a different value, not a different order |

Not covered yet, although open: ties of `merge_sorted`, `pl.arg_sort_by` and
`Expr.value_counts(sort=True)`; `sample(shuffle=None)`; `list.unique`/`arr.unique`;
`implode`, `upsample`, `sink_*` and `collect_batches` with `maintain_order=False`; lazy
`group_by(...).head/tail/map_groups` when a key is not a column name or `having` is used.

## Notes

- While shuffling, the original runs with `maintain_order=True` first. Its order is legal, and polars'
  own varies between runs, which would make a failure impossible to reproduce.
- A lazy result gets one plan node, a sort on a shuffled row number. The schema is known without
  execution. The node needs the whole result in memory, and `max_items` cannot limit it, because the
  length is unknown while the plan is built.
- Lazy events are noted when the plan is built, also if it is never collected.
- polars' streaming `unique()` turns `-0.0` into `0.0`; with `maintain_order=True` it does not.
- Tested with 2.2 and 1.44. On 1.29 results are legal, but not always reproducible.

## pandas

| Operation | Promise | Source |
|---|---|---|
| `sort_values` with one key, `sort_index` without MultiIndex, `Series.argsort`, with the default `kind` | by key; equal keys are open | "`mergesort` and `stable` are the only stable algorithms, which preserve the relative order of equal keys" |

The same docs say "The sort order is deterministic for a given input", so equal input gets the same
permutation. Everything else is left alone: `groupby`, `merge`, `unique`, `nlargest`/`nsmallest` (`keep`
defines the ties) and `value_counts` ("Stable sort by frequencies" since 3.0) have a documented order.
For several sort columns the docs say that `kind` is not applied, and nothing about ties.
