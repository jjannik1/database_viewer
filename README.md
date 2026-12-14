# DBUniverse — Universal Database Visualizer, Explorer & Query Builder

A professional desktop application (Windows & Linux, Python + PySide6) that
opens a database, reads its **complete live schema**, draws an interactive
Crow's-foot ER diagram, detects relationships, and lets you **select columns
visually to generate correct, dialect-specific SQL** — no hand-written joins.

```bash
pip install -r requirements.txt
python sample_data/create_sample_db.py        # creates sample_shop.db (+ a no-FK variant)
python main.py sample_shop.db                 # or just: python main.py  and open/drag-drop a file
```

`--check` smoke mode: `python main.py --check` · Tests: `python -m pytest tests/ -q`

## What it does

| Area | Implementation |
|---|---|
| **File loader** | Drag & drop, Browse, Recent files, saved connection profiles. Type detected by **file signature** (SQLite/DuckDB/Access headers), extension only as fallback. SQLite opened **read-only** (`mode=ro`) — inspection never modifies the source. Unsupported/backup files are refused with an explanation, never pretended to open. |
| **Adapters (plugin architecture)** | `adapters/base.py` contract + registry in `core/database_manager.py` (`register_adapter`). Built in: **SQLite** (native `sqlite3`, full inspection), **DuckDB** (native driver), **Access .mdb/.accdb** (ODBC, honest error without the Windows driver), **MongoDB / Redis** (real drivers, sampled schema, pipeline/command execution), **Elasticsearch** (indices via `indices.get_mapping`, Query DSL execution — client injectable via `config.extra["client"]`) and **Apache Cassandra** (`system_schema` inspection, CQL execution — session injectable), and a generic **SQLAlchemy adapter** for **PostgreSQL, MySQL, MariaDB, SQL Server, Oracle, CockroachDB, Firebird, Snowflake, ClickHouse, Hive, H2/HSQLDB** — real inspection via SQLAlchemy; missing drivers produce a clear error naming the driver to install (see `requirements.txt` comments). |
| **ER visualization** | Every table/view is a card (PK/FK/UQ badges, types, NOT NULL, indexes in inspector). Crow's-foot lines (solid = confirmed FK, dashed orange = inferred, dashed gold = virtual). Drag, **resize handle**, collapse, per-column hide, wheel zoom, Shift/middle-drag pan, search dimming, connected-table highlight/filter, auto-layout (FK parents left) & grid layout, save/load layouts, export **SVG / PNG / PDF**. |
| **Relationships** | Confirmed from real FKs/PKs/uniques (cardinality 1-1/1-N, M-N junction detection). When FKs are absent, **inferred** suggestions from column naming + type compatibility are shown dashed, clearly labelled with confidence, and are **never used for joins until you Accept them**. You can also create **virtual relationships** (session-only, DB untouched). |
| **Visual query builder** | Tick column checkboxes → joins resolved by BFS over real relationship paths → `QuerySpec` → dialect-aware generation (quoting `"…"` / `` `…` `` / `[…]`, `LIMIT` vs `TOP` vs `FETCH FIRST`, placeholders). Supports INNER/LEFT/RIGHT/FULL/CROSS (change via right-click on a line or the Joins list), DISTINCT, WHERE (parameterised in execution path / escaped literals in display SQL), GROUP BY, HAVING, ORDER BY, LIMIT/TOP, aggregates, aliases, UNION/UNION ALL. If no path exists it says so — **joins are never invented**. The SQL updates instantly, is shown (never auto-executed), and can be copied/saved/exported/run explicitly. Dialects: SQLite, PostgreSQL, MySQL, MariaDB, SQL Server, Oracle, DuckDB, CockroachDB (SQLGlot used for parsing/formatting user SQL). |
| **Functions for every language (ƒx)** | A catalogue (`core/function_catalog.py`) of the functions/operators of **all 12 dialects** — aggregates, string, numeric, date, conditional, conversion and window functions for the SQL dialects (with per-dialect spellings like `LEN` vs `LENGTH`, `EXTRACT(YEAR FROM …)`, SQLite `CAST(strftime(...))`), MongoDB expression operators (`$toUpper`, `$abs`, `$year`, …), Redis commands, Elasticsearch aggregations, and Cassandra `DATEOF`/`TTL`/`TOKEN`/… — each with a **description, example, argument counts and allowed contexts**. Pick a function for the selected field (e.g. `ROUND(total, 2)`) or for a **WHERE condition** (e.g. `UPPER(name) = 'ADA'`, `YEAR(order_date) = 2026`) from the ƒx pickers, or browse the searchable **Functions → ƒx Reference** dialog. Misuse is **identified as errors** before anything runs: unknown functions, functions spelled for the wrong dialect, wrong argument counts, type mismatches, and aggregates in WHERE (use HAVING) are shown inline and block execution; the SQL editor lints free SQL the same way (including window functions without `OVER`). |
| **Data explorer** | Double-click a table → paginated lazy loading (50–1000 rows/page, one page in memory), sorting, search (parameterised `LIKE`), **advanced per-column filter** (server-side bound parameters where the adapter supports it), column hide/show, row counts, **type-aware cell formatting** (NULL/bool/blob/date/document), record inspector, **page CSV/JSON and streamed full-table CSV/JSON export** (fetched page-by-page in a background thread — the whole table is never loaded), and **FK navigation with a breadcrumb trail + Back**: double-click a foreign-key cell to jump to related records (confirmed, accepted-inferred and virtual relationships). |
| **SQL editor** | Syntax highlighting, **schema- and dialect-aware autocomplete** (tables, columns, `table.column`, and the active dialect's functions in its own spelling), formatting for the active dialect, multiple tabs, execution with elapsed time + result grid, CSV/JSON export, query history (persisted), double-click a history row to reload. Free SQL is **linted for function errors** (unknown/wrong-dialect functions, wrong args, aggregates in WHERE, missing `OVER`) before running. Destructive statements (`INSERT/UPDATE/DELETE/DROP/…`) require explicit confirmation and single-statement enforcement. |
| **Extras** | **Search everywhere** (`Ctrl+K`: tables, columns, indexes, procedures, relationships, saved queries, history — double-click jumps to it), tree + diagram search, schema comparison dialog (second file vs current), documentation export (Markdown/HTML/JSON/PDF: descriptions, columns, keys, indexes, FKs, relationships, record counts, dependencies), dark/light themes, keyboard shortcuts (`Ctrl+O`, `Ctrl+Enter`, `Ctrl+Shift+F`, `Ctrl+K`, `Ctrl+L`, `Ctrl+T`, …), resizable splitters, **multiple named workspaces** (DB connection + builder state + editor tabs, restored on demand — credentials stripped), thread-safe workspace store (SQLite at `~/.local/share/dbuniverse/workspace.db`: recents, layouts, history, saved queries, profiles, schema cache — **secrets are scrubbed before writing**; optional OS-keyring via `keyring`), and file logging at `~/.local/share/dbuniverse/logs/dbuniverse.log` (safe labels only, never passwords). |

## Architecture

```
main.py / app/main.py          entrypoint (python main.py [dbfile])
core/
  models.py                    Schema/Table/Column/Index/ForeignKey/Relationship
  database_manager.py          registry, signature detection, plugin API
  relationship_engine.py       confirmed/inferred detection, BFS join paths, cardinality, M-N
  query_builder.py             selection -> QuerySpec -> dialect SQL (+ parameterised form)
  function_catalog.py          every dialect's functions: descriptions, examples,
                               per-dialect rendering, validation + SQL linting
  dialect_manager.py           quoting / LIMIT-TOP-FETCH / placeholders / sqlglot names
  sql_utils.py                 formatting, destructive checks, literal escaping
  schema_compare.py  documentation.py  workspace_store.py
adapters/  base.py  sqlite_adapter.py  duckdb_adapter.py  sqlalchemy_adapter.py
           nosql_adapter.py (MongoDB/Redis)  elasticsearch_adapter.py
           cassandra_adapter.py  access_adapter.py
visualization/  layout_engine.py (layered auto-layout)  exporters.py (SVG/PNG/PDF)
ui/  main_window.py  diagram_view.py (cards & Crow's-foot lines)  sql_editor.py
     table_viewer.py     connection_dialog.py     themes.py
sample_data/create_sample_db.py     tests/ (72 tests + 4 opt-in live NoSQL tests)
packaging/  build_linux.sh  build_windows.bat  dbuniverse.desktop
```

Design rules enforced in code: core logic never imports Qt (fully testable
headless); adapters are independent and only speak the `Schema` model; the
builder works on an internal representation and renders per dialect (no
keyword substitution); inspection is read-only by default; generated queries
are displayed, never executed automatically; user values are bound as
parameters for execution (see `generate_parameterized`).

## Advanced capabilities (additional development round)

Integrated incrementally on top of the original architecture — nothing was
replaced or removed:

- **Intelligent discovery, two signals.** Naming-based suggestions plus
  **value profiling**: sampled distinct values (paginated reads only) are
  matched against PK/unique columns, with a naming-conflict guard against
  spurious small-int overlaps and only the best candidate per column.
  Suggestions stay dashed/inferred with a confidence score until you
  **Accept** them; **Reject/Edit/Delete** are available per relationship, and
  accepted/rejected/virtual relationships **persist per database** in the
  workspace store (virtual = saved to the workspace, never written to your DB).
- **Explorer upgrades.** Diagram **tabs** (multiple live views of one schema,
  selection synced), a **minimap**, **grouped layout** (by name prefix /
  component) alongside auto/grid, **cardinality labels (1..1 / 1..*)** on the
  lines, and the existing search/highlight/connected-only filtering.
- **Query builder upgrades.** When **several valid join paths** exist you are
  asked to choose (the choice is remembered for that table pair); a
  **CTE/nesting wrap** toggle; true **subqueries** — a dialog adds
  `WHERE col IN (SELECT … [WHERE …])` conditions and a toggle wraps the
  selection as a **derived table** `FROM (SELECT …) AS alias` (inner
  GROUP BY/HAVING/execution params stay bound and aligned; nested clauses
  persist in workspaces); aggregates/aliases/WHERE/GROUP BY/HAVING/
  ORDER BY/DISTINCT/LIMIT/UNION as before. **Functions everywhere (ƒx):**
  a per-dialect function catalogue (descriptions + examples for every
  supported language) drives pickers for wrapping selected fields *and*
  WHERE columns (`UPPER(name) = 'ADA'`, `YEAR(order_date) = 2026`,
  `ABS(total) > -10`) with extra arguments bound as parameters, a searchable
  reference dialog (dialect/category filter, "Use for selected field" /
  "Use in WHERE"), and validation that identifies unknown functions,
  wrong-dialect spellings, wrong argument counts, type mismatches and
  aggregates-in-WHERE — inline in the builder, blocking execution, and as
  linting in the free SQL editor. MongoDB compiles them to native operators
  (`$expr` in `$match`); Cassandra renders its built-ins; Elasticsearch maps
  aggregations and refuses scalar functions it has no equivalent for; Redis
  (commands only) refuses builder functions instead of dropping them.
  Function choices persist in workspaces.
- **Universal query-language engine** (`core/language_engine.py`, a registry
  of generators): SQL dialects via the builder, plus native **MongoDB
  aggregation pipelines** (with `$lookup` for joins), **Redis commands**,
  **Elasticsearch Query DSL**, and **Cassandra CQL** (which refuses joins
  instead of inventing them). Generated NoSQL text is executed via
  `extract_runnable()` (pipeline stages / DSL body / command / CQL) — Redis
  execution is a read-only command whitelist, Mongo `$out/$merge` requires
  confirmation. Register a language with
  `register_language(dialect, fn)` or `@register_language("...")`.
- **Relationship navigation trail.** Double-clicking an FK cell in the Data
  Explorer navigates to the related records and records a breadcrumb with a
  Back button; double-clicking an ordinary cell opens the full record.
  Data pages export to CSV/JSON.
- **Richer documentation & comparison.** Docs export now includes **record
  counts and dependencies** and adds **JSON and PDF** formats. Schema
  comparison also diffs **indexes, foreign keys, table/view types and
  relationships** (both databases opened read-only).
- **Database health check** (Analysis menu, background + cancellable):
  tables without PKs, unindexed FK columns, orphaned FK values, duplicates
  in unique columns, very large tables, **suspicious relationships**
  (undeclared `*_id` columns, FKs targeting non-unique columns) and
  **inconsistent column types** — findings are suggestions only; nothing is
  ever auto-fixed.
- **Performance.** Opening via dialogs/drag-drop/recents now inspects in a
  **background thread** with progress + cancellation (a cancelled open never
  disturbs the current database), and **schema metadata is cached** keyed by
  file path+mtime+size for near-instant reopening. Value profiling and the
  health check also run in background threads with a Cancel button; schemas
  with >120 tables start with **collapsed diagram cards** (level-of-detail)
  so painting stays responsive (verified at **1000 tables**: layout,
  drawing, search/highlight and real-file inspection); generated SQL
  executes **parameterized** (WHERE values bound during rendering, never
  interpolated).
- **Tests.** `python -m pytest tests/ -q` — core, adapter (injected fake
  Mongo/Redis/Elasticsearch/Cassandra clients), language-engine, health,
  compare, docs, workspace/logging, streaming export, subqueries/
  derived tables, 1000-table performance, function catalogue/validation/
  WHERE-function/UI-picker tests, and headless UI end-to-end
  tests (72 tests). **Live-server verification** for the four NoSQL
  adapters (real MongoDB 7 / Redis 7 / Elasticsearch 9 / Cassandra 4.1,
  no fakes) is opt-in: `DBUNIVERSE_LIVE_NOSQL=1 pytest tests/test_live_nosql.py`
  (docker commands in that file's header; the elasticsearch-py major must
  match the server major).

## Extending with a new database

Subclass `adapters.base.BaseAdapter`, implement `inspect_schema()`,
`fetch_page()` (one page at a time!) and `execute_query()`, then call
`core.database_manager.register_adapter(MyAdapter)` — the diagram, builder
and explorer pick it up with no UI changes.

## Packaging

- Linux: `bash packaging/build_linux.sh` → PyInstaller bundle + `DBUniverse-Linux.tar.gz`.
- Windows: `packaging\build_windows.bat` → `dist\DBUniverse\DBUniverse.exe`
  (wrap with Inno Setup/NSIS for an MSI/NSIS installer if desired).

## Security notes

Read-only file/inspection mode by default · destructive SQL gated by a
confirmation dialog · single-statement execution · parameterised data
search and query values · credentials never logged and never written to the
workspace DB (keyring optional) · virtual/inferred relationships never
modify the database · layouts/history in a local SQLite workspace file.
