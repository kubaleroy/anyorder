# Field trials

Run in December 2026 on source packages from PyPI. Nothing was reported upstream.

## Field trial: data (Polars, DuckDB, pandas)

"Checked" = tests rerun with shuffled orders. Findings are counted per test. Times are wall clock at -n 2 on a
4 core machine shared with other trials (load 14 to 18), so the ratios are rough.
"Fails anyway" = tests that fail without Anyorder too, mostly new library versions or missing extras.

| package | version | tests passed plain / fail anyway | checked | real / test-only / false | plain / anyorder |
|---|---|---|---|---|---|
| utilsforecast | 0.2.17 | 1021 / 41 | 73 | 4 / 0 / 0 | 59 s / 54 s |
| dataframely | 3.1.4 | 2257 with --anyorder / 2 (a) | 73 | 24 / 2 / 1 (fixed) | n.a. (a) / 67 s |
| narwhals | 2.31.0 | 15127 / 9 | 299 (b) | 0 / 35 (c) / 7, and 78 broken tests (fixed) | 434 s / not finished (b) |
| great-tables | 1.3.0 | 8355 / 3 | 1892 | 0 / 0 / 0 | 372 s / 558 s |
| datacompy | 1.3.0 | 495 / 0 | 118 | 0 / 0 / 0 | 37 s / 42 s |
| polars-ds | 0.14.1 | 1582 / 22 | 109 | 0 / 0 / 0 | 33 s / 40 s |
| buckaroo | 0.15.12 | 1144 / 16 | 260 | 0 / 0 / 0 (d) | 172 s / 201 s |
| tea-tasting | 2.0.0 | 253 / 20 | 47 | 0 / 0 / 0 | 55 s / 56 s |
| patito | 0.8.6 | 78 / 25 | 31 | 0 / 0 / 0 | 17 s / 34 s |

(a) The plain xdist run of dataframely stopped at collection: its parameter ids come from a set and differ per worker.
There is no plain time. (b) The full narwhals run was too slow and was stopped; the 299 are from a run cut off at 40
failures per worker, over 8113 passed tests. (c) From a rerun of 8 test files after the last fix. (d) Two multiprocessing tests failed
only in the Anyorder run; rerun alone they pass with and without it, so they look like timeouts under load. Not proven.

Did not run: sqlframe (needs pyspark; 284 errors), pyoframe (Ipopt), paguro (incompatible with this polars),
tidyfinance (httpx). Set up but never run: pointblank, ibis-framework, skrub, pandera, mlforecast, splink, petl.
Target was 10 packages; 9 ran, narwhals only in part.

### Real findings

#### 1. utilsforecast: `pipeline` puts features on the wrong rows (reproduced without Anyorder)
`utilsforecast/feature_engineering.py:235`

    df = df.join(feats, on=time_col, how="left")

No `maintain_order`, so Polars promises no row order. `pipeline` in the same file then glues the features of each step
together by position: `ufp.horizontal_concat([transformed, f_transformed[feat_cols]])`.
`repro_utilsforecast.py` with `POLARS_ENGINE_AFFINITY=streaming`, 1.2 million rows, features trend + month/day:
**1,091,829 of 1,200,000 rows get the wrong month**, with no error. With the in-memory engine
the order was kept in every run. That was Polars 1.31.0. With Polars 2.2.0 the script gave no wrong rows. Fix: `maintain_order="left"`. Found by 3 tests (`test_pipeline...`).

#### 2. utilsforecast: `processing.join` has the same gap
`utilsforecast/processing.py:371`: `out = df1.join(df2, on=on, how=how)`
The pandas branch (`merge`) keeps the left order for how="left", the Polars branch does not promise it.
`fourier` and `future_exog_to_historic` are built on it. Found by `test_fourier_transform`.
Wrong by contract; `fourier` and `trend` kept their order in my runs on both engines.

#### 3. dataframely: `validation_mask` answers by position after an unordered join
`dataframely/testing/mask.py:38`: `.join(failure.invalid().unique()..., how="left", nulls_equal=True)`
The docstring promises one boolean per input row, but only the join decides the row order.
Fix: `maintain_order="left"`. 24 tests depend on it. Wrong by contract; not reproduced with real Polars
(up to 3 million rows, both engine settings, `repro_dataframely.py`).

### Test-only
- dataframely `tests/collection/test_join.py`: `Collection.join` documents `maintain_order="none"`, the test compares in order.
- narwhals: 34 tests compare DuckDB, SQLFrame or Ibis results of `OVER (PARTITION BY ...)` / `OVER (ORDER BY ...)` without
  sorting. DuckDB 2.0.1 kept the order of 1 million rows for `PARTITION BY 1`, so this is a contract matter.
  `first_last_test.py::test_first_expr_broadcasting` expects one of two rows whose sort key is null in both.

### False alarms and behaviour changes, all fixed with tests
- dataframely `test_repr.py`: the test compares a query plan, and our sort nodes showed in it. Such a run is now
  reported as not checked (7c1abb9).
- narwhals: 78 Ibis tests failed in their normal run, because a DuckDB DeprecationWarning named our wrapper's module
  instead of ibis and missed the filter. Warnings now name the right line (115b75c).
- narwhals: Ibis writes `OVER (ROWS BETWEEN ...)` with no partition or order. That was treated as reordering; DuckDB's
  promise covers an empty OVER clause, so we now leave it alone (c16268f). 7 of 9 Ibis findings went away.

## Field trial: packages that use SQL on SQLite

Python 3.12, `-n 4`, sources from PyPI sdists. Times are wall-clock seconds, plain / with `--anyorder`.
"Findings" counts failing tests; the number of blamed lines is in brackets.
The machine was shared, so treat the times as rough.

| Package | Version | Tests passing plain | Tests with something to shuffle | Real / test-only / false | Time plain / anyorder |
|---|---|---|---|---|---|
| dataset | 2.0.0 | 61 | 14 | 0 / 0 / 0 | 4.7 / 9.6 |
| django-filter | 26.2 | 503 | 57 | 0 / 7 [6] / 0 | 12.7 / 17.6 |
| django-import-export | 4.4.8 | 773 (1 fails plain) | 53 | 1 [1] / 1 [1] / 0 | 27.2 / 39.6 |
| django-guardian | 3.5.4 | 555 | 164 | 2 [1] / 0 / 0 | 108.4 / 180.8 |
| djangorestframework | 3.18.3 | 1651 | 183 | 0 / 41 [11] / 0 | 31.0 / 51.7 |
| django-treebeard | 7.0.3 | 2396 | 53 | 0 / 0 / 0 | 67.7 / 75.2 |
| django-reversion | 6.5.2 | 165 | 13 | 0 / 0 / 0 | 8.8 / 10.3 |
| django-simple-history | 3.13.0 | 341 (1 fails plain) | 46 | 0 / 4 [4] / 0 | 25.2 / 34.6 |
| django-model-utils | 5.0.0 | 341 (9 fail plain) | 116 | 0 / 2 [1] / 0 | 5.4 / 7.6 |
| django-extensions | 4.1 | 483 (7 fail, 22 errors plain) | 82 | 1 [1] / 0 / 0 | 15.3 / 25.9 |
| django-tables2 | 3.0.1 | 388 | 31 | 0 / 12 [3] / 0 | 6.1 / 8.6 |

Total: 11 packages, 71 order-dependent tests: 4 from 3 real lines in package code, 67 test-only, no false alarm, no crash.
The target was 12 packages. The run was cut off after 11; 16 more in `_scripts/batch.sh` are set up but were not run with Anyorder.
The plain failures come from missing optional files or services, or from newer dependencies, not from Anyorder.

### How the findings were checked without Anyorder
The failing SQL tests were rerun without Anyorder but with SQLite's own `PRAGMA reverse_unordered_selects=ON`
(`_ds/revsel.py`), which reverses SELECTs that have no ORDER BY.
Of the 70 SQL findings 60 failed there too. The other 10 (django-filter 6, DRF 2, django-model-utils 2) run the same unordered
query twice and compare the two results. The pragma reverses both, so it cannot show them, and on SQLite those tests will not
fail in practice. SQL does not promise the same order twice, so by our rule they count as test-only, but users may object to them.

`GraphModelsTests::test_no_models_dot_py` (django-extensions) comes and goes under xdist, also without Anyorder, so it is not ours.

### Best findings

#### 1. django-extensions: `graph_models` output changes from run to run
`django_extensions/management/modelviz.py:225`

    abstract_models = list(set(abstract_models))  # remove duplicates

The set holds classes, which hash by memory address, and its order becomes the order of models in the graph.
Verified without Anyorder: six runs of `graph_models --all-applications --json` on the test project gave three different
`graphs` values (`_scripts/gm.py`). Anyone who commits or caches the generated file gets spurious diffs.
Fix: `list(dict.fromkeys(abstract_models))`.
Caveat: two calls inside one process agreed each time, so the test that Anyorder failed would not normally fail by itself.
The line is right, the test is only where it was noticed.

#### 2. django-guardian: permission lists in arbitrary order
`guardian/shortcuts.py:511`, query loop at line 510, `get_groups_with_perms(obj, attach_perms=True)`

    for group_perm in qs:
        group_perms_mapping[group_perm.group].append(group_perm.permission.codename)

The queryset has no order, so each group's list of codenames comes in whatever order the database picks. The sibling
`get_users_with_perms` returns `sorted(...)` lists. Two tests compare the lists exactly. Reproduced with the pragma.
Fix: sort the codenames. Impact is small: it matters to callers that compare or display the lists.

#### 3. django-import-export: many-to-many cells in arbitrary order (mild)
`import_export/widgets.py:914`, `ManyToManyWidget.render`

    ids = [smart_str(getattr(obj, self.field)) for obj in value.all()]

The cell is `1,2` or `2,1` for the same data, so two exports of unchanged data can differ. Reproduced with the pragma.
Fix: order by the exported field, unless the related model has its own `Meta.ordering`.

### Test-only findings
These libraries render or filter whatever queryset the caller passes, and the test passes one without an order and then expects
insertion order. That covers DRF relations and list serializers, django-tables2 table data and many-to-many columns,
and import-export `iter_queryset` (`resources.py:1219`).

### Problem in Anyorder: the report can show the wrong SQL
In all four django-simple-history findings two statements run at the same line: the queryset and its `prefetch_related` query.
Anyorder reports only the first statement of a line. It shows the organisations query, but the test compares dicts, where the
order of organisations cannot matter; the order inside each list, which comes from the prefetch query, does.
The blamed line is right, the SQL shown is not, and "add .order_by(...) to the queryset" points at the wrong queryset.
`SiteStats.detail` in `core.py` keeps one text per line. Not fixed here, because core belongs to the lead.

## Field trial: general

Interrupted by a usage limit; machine heavily shared, so time ratios are rough.
Findings are tests that fail only with `--anyorder`.

| package | version | tests (plain) | findings real/test-only/false | time plain/anyorder |
|---|---|---|---|---|
| pelican | 4.12.0 | 305 pass, 1 fail | 0/0/0 | 16 s / 32 s |
| nikola | 8.3.3 | 417 pass, 21 fail + 21 err (missing optional deps) | 0/0/0 (69 tests skipped by Anyorder) | 111 s / 324 s |
| flit | 4.2.0 | 218 pass, 12 err (missing dep) | 0/0/0 | 8 s / 8 s |
| resolvelib | 1.2.1 | 12 pass, 1 err (missing dep) | 0/0/0 | 4 s / 5 s |
| build | 1.6.1 | incomparable: test deps were installed between the two runs | 0/0/0 | 164 s / 555 s |
| sphinx (subset: environment, autodoc, autosummary, util, builders, domains) | 9.2.0 | 1575 pass, 5 fail (network/deps) | 0/0/0 (1080 tests shuffled) | not measured on the subset; the full suite passed 10 min at 65 % (plain 148 s) |
| networkx (algorithms) | 3.7 | 6163 pass | 1/40/0 after the fix, 51 findings before it | 341 s with -n 2 on a loaded machine, incl. classes and generators / 126 s with -n 4 on a free one: not comparable |

Started, not finished: pdm (plain 2106 pass; Anyorder run cut off at 31 %), black (plain 861 pass; cut off at about 65 %).
Collection failed for lack of deps: setuptools, pip-tools. Downloaded and installed but never run: the rest of jobs2.txt.
So 7 packages have a completed Anyorder run (build among them, without a comparable baseline), not the 15 aimed for.

### Findings
1. **REAL BUG, networkx 3.7 `algorithms/chordal.py:329`, `find_induced_nodes`.**
   `v = max(unnumbered, key=lambda n: len(G._adj[n].keys() & numbered))`: `unnumbered` is a set, so ties are broken by
   hash order, and the documented result depends on it. `find_induced_nodes(path_graph(10), 1, 9, 2)` should give nodes 1..9.
   Without Anyorder, with nodes renamed to strings, 7 of 24 values of PYTHONHASHSEED return only 8 or 7 nodes.
2. **Test-only, `utils/misc.py:118` and `bipartite/matrix.py:88`.** Row/column order comes from a set. The public docs
   (`degree_mixing_matrix`, `biadjacency_matrix`) say "arbitrary"; the tests index fixed positions.
3. **Test-only, Kou Steiner tree (`steinertree.py:117`), Prim (`mst.py:300`), matchings (`matching.py:167`).** Ties between
   equally good answers; the tests accept only some of them. The Steiner tree's weight was not compared for the test graph.
4. **Test-only, 21 tests via `classes/graph.py:644`.** Nodes are added from a set (`karate_club_graph`, `intersection`), then
   tests compare edge orientation, positions, or seeded Louvain/Leiden partitions. The integers involved always iterate
   the same way in CPython, so these tests do not fail today.

networkx findings were judged by group (source line, error, docs), not each test one by one.

### False alarm fixed
Two *equal* sets were given different permutations. networkx's ISMAGS partitions a set and its copy in parallel; Anyorder made
it return no isomorphism. Natural runs: 0 failures in 6000 random relabelings. Injecting orders by hand: 756 of 1500 fail
with one order per call, 0 of 1500 with one order per content. `sets._content` now gives sets of plain values
(int, str, bytes, bool, None; up to 1000 items) with equal content the same permutation. Findings went from 51 to 41.
Remaining: equal sets of other objects (tuples, floats, user classes) or larger ones are still permuted independently.
