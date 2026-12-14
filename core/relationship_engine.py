"""Relationship engine: confirmed (FK), inferred (suggested, never silently
treated as guaranteed) and virtual (user-created) relationships.

Graph utilities (BFS join paths, connected components, junction detection,
Crow's-foot cardinality) live here and are UI-independent."""
from __future__ import annotations
import re
from collections import defaultdict, deque
from core.models import Relationship, Schema


class NoJoinPathError(Exception):
    pass


def _cardinality(schema: Schema, from_table: str, from_col: str) -> str:
    t = schema.table(from_table)
    if t is not None and t.is_unique_column(from_col):
        return "one-to-one"
    return "one-to-many"


def confirmed_relationships(schema: Schema) -> list[Relationship]:
    rels: list[Relationship] = []
    for t in schema.tables:
        for fk in t.foreign_keys:
            for fc, tc in zip(fk.from_columns, fk.to_columns):
                rels.append(Relationship(
                    from_table=t.name, from_column=fc, to_table=fk.to_table, to_column=tc,
                    kind="confirmed", confidence=1.0,
                    cardinality=_cardinality(schema, t.name, fc),
                    name=fk.name,
                    note=f"Foreign key {fk.name} ({fk.from_columns} -> {fk.to_table}.{fk.to_columns})"))
    return rels


def _singular(name: str) -> str:
    n = name.lower()
    if n.endswith("ies"):
        return n[:-3] + "y"
    if n.endswith("ses") or n.endswith("xes"):
        return n[:-2]
    if n.endswith("s") and not n.endswith("ss"):
        return n[:-1]
    return n


def _type_compatible(a: str, b: str) -> bool:
    a, b = (a or "").upper(), (b or "").upper()
    if not a or not b:
        return True
    inty = ("INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT")
    if any(x in a for x in inty) and any(x in b for x in inty):
        return True
    if any(x in a for x in ("CHAR", "TEXT", "VARCHAR")) and any(x in b for x in ("CHAR", "TEXT", "VARCHAR")):
        return True
    return a == b


def inferred_relationships(schema: Schema) -> list[Relationship]:
    """Suggest (never assert) links from naming conventions when FKs are absent.

    Only columns that are NOT already part of a declared FK are considered,
    and results are marked kind='inferred' with a confidence score."""
    confirmed_pairs = {(r.from_table, r.from_column, r.to_table, r.to_column)
                       for r in confirmed_relationships(schema)}
    out: list[Relationship] = []
    # Targets: single-column PKs plus single-column unique columns
    # (incl. unique indexes) — §1 analyses PKs, uniques and indexes together.
    targets_by_table: dict[str, list] = {}
    for t in schema.tables:
        tgts = list(t.pk_columns) if len(t.pk_columns) == 1 else []
        for c in t.columns:
            if not c.primary_key and t.is_unique_column(c.name):
                tgts.append(c)
        if tgts:
            targets_by_table[t.name] = tgts
    for t in schema.tables:
        fk_cols = t.fk_column_names
        for col in t.columns:
            if col.name in fk_cols or col.primary_key:
                continue
            low = col.name.lower()
            found = None
            for other_name, tgts in targets_by_table.items():
                if other_name == t.name:
                    continue
                for pk in tgts:
                    candidates = {pk.name.lower(),
                                  f"{_singular(other_name)}_{pk.name.lower()}",
                                  f"{other_name.lower()}_{pk.name.lower()}",
                                  f"{other_name.lower()}id" if pk.primary_key else ""}
                    candidates.discard("")
                    if pk.primary_key:
                        candidates.add(f"{_singular(other_name)}_id")
                    if low in candidates:
                        found = (other_name, pk)
                        break
                if found:
                    break
            if found:
                other_name, pk = found
                if (t.name, col.name, other_name, pk.name) in confirmed_pairs:
                    continue
                conf = 0.85 if low == pk.name.lower() else 0.7
                if not pk.primary_key:
                    conf -= 0.05
                if not _type_compatible(col.data_type, pk.data_type):
                    conf *= 0.6
                what = "primary key" if pk.primary_key else "unique column"
                out.append(Relationship(
                    from_table=t.name, from_column=col.name,
                    to_table=other_name, to_column=pk.name,
                    kind="inferred", confidence=round(conf, 2),
                    cardinality=_cardinality(schema, t.name, col.name),
                    note=f"Inferred: column name matches {what} of '{other_name}'. "
                         "Confirm it before relying on it for joins."))
    return out


def profile_value_relationships(adapter, schema: Schema, sample_limit: int = 200,
                                  min_overlap: float = 0.8, should_cancel=None) -> list[Relationship]:
    """Value-profiling discovery (additional prompt §1): a non-FK column whose
    sampled distinct values mostly appear in another table's PK/unique column
    is suggested as a relationship. Results are kind='inferred' and must be
    accepted by the user — profiling never asserts correctness.
    Uses only paginated reads through the adapter (never loads whole tables).
    ``should_cancel`` (optional callable -> bool) is polled between tables so
    a background run can be cancelled; partial results are then discarded
    by returning [] (the caller treats cancellation as 'no change')."""
    def _cancelled() -> bool:
        try:
            return bool(should_cancel()) if should_cancel else False
        except Exception:
            return False

    confirmed_pairs = {(r.from_table, r.from_column) for r in confirmed_relationships(schema)}
    targets: list[tuple[str, str, str]] = []  # (table, column, type)
    for t in schema.tables:
        for c in t.columns:
            if c.primary_key or t.is_unique_column(c.name):
                targets.append((t.name, c.name, c.data_type))
    if not targets:
        return []
    # sample target values once per target column
    target_values: dict[tuple[str, str], set] = {}
    for tt, tc, _dt in targets:
        if _cancelled():
            return []
        try:
            _cols, rows, _total = adapter.fetch_page(tt, page=1, page_size=sample_limit,
                                                     order_by=tc)
            idx = _cols.index(tc) if tc in _cols else 0
            target_values[(tt, tc)] = {r[idx] for r in rows if r[idx] is not None}
        except Exception:
            continue
    out: list[Relationship] = []
    seen_pairs = {(r.from_table, r.from_column, r.to_table, r.to_column)
                  for r in inferred_relationships(schema)}
    for t in schema.tables:
        if _cancelled():
            return []
        for col in t.columns:
            if (t.name, col.name) in confirmed_pairs or col.primary_key:
                continue
            try:
                _cols, rows, _total = adapter.fetch_page(t.name, page=1,
                                                         page_size=sample_limit, order_by=col.name)
            except Exception:
                continue
            if col.name not in _cols:
                continue
            idx = _cols.index(col.name)
            values = {r[idx] for r in rows if r[idx] is not None}
            if len(values) < 2:
                continue
            # Naming-conflict guard: if this column's name exactly matches a
            # *different* table's PK (e.g. order_id -> orders), value overlap
            # with unrelated small-int PKs (customers.id={1,2,3}) is spurious.
            pk_owners = {tt for (tt, tc) in target_values if tc == col.name and tt != t.name}
            best = None  # (overlap, tt, tc)
            for (tt, tc), tvals in target_values.items():
                if tt == t.name or not tvals or len(tvals) < 2:
                    continue
                if pk_owners and tt not in pk_owners:
                    continue
                if (t.name, col.name, tt, tc) in seen_pairs:
                    continue
                overlap = len(values & tvals) / len(values)
                if overlap >= min_overlap and (best is None or overlap > best[0]):
                    best = (overlap, tt, tc)
            if best is not None:
                overlap, tt, tc = best
                out.append(Relationship(
                    from_table=t.name, from_column=col.name, to_table=tt, to_column=tc,
                    kind="inferred", confidence=round(0.5 + 0.45 * overlap, 2),
                    cardinality=_cardinality(schema, t.name, col.name),
                    note=f"Value profiling: {overlap:.0%} of sampled distinct "
                         f"{t.name}.{col.name} values exist in {tt}.{tc} "
                         "(best candidate; confirm before use)."))
                seen_pairs.add((t.name, col.name, tt, tc))
    return out


def detect_many_to_many(schema: Schema, rels: list[Relationship]) -> set[tuple[str, str]]:
    """Junction tables: a table whose FKs reference exactly two other tables
    and which has no non-FK payload columns beyond an optional surrogate PK."""
    out = set()
    for t in schema.tables:
        targets = {fk.to_table for fk in t.foreign_keys}
        if len(targets) == 2:
            fk_cols = t.fk_column_names
            payload = [c for c in t.columns if c.name not in fk_cols and not c.primary_key]
            if len(payload) <= 1:
                pair = tuple(sorted(targets))
                out.add(pair)
    return out


def build_graph(rels: list[Relationship]) -> dict[str, list[Relationship]]:
    g: dict[str, list[Relationship]] = defaultdict(list)
    for r in rels:
        g[r.from_table].append(r)
        g[r.to_table].append(r)
    return dict(g)


def connected_component(rels: list[Relationship], start: str) -> set[str]:
    g = build_graph(rels)
    seen, stack = set(), [start]
    while stack:
        n = stack.pop()
        if n in seen:
            continue
        seen.add(n)
        stack.extend(_neighbours(g.get(n, []), n))
    return seen


def _neighbours(rels: list[Relationship], node: str) -> list[str]:
    return [r.to_table if r.from_table == node else r.from_table for r in rels]


def find_join_path(rels: list[Relationship], start: str, goal: str) -> list[Relationship]:
    """Shortest path (BFS) between two tables. Raises NoJoinPathError — the
    query builder never invents a join where no relationship path exists."""
    if start == goal:
        return []
    g = build_graph(rels)
    prev: dict[str, tuple[str, Relationship]] = {}
    q: deque[str] = deque([start])
    visited = {start}
    while q:
        node = q.popleft()
        for r in g.get(node, []):
            nb = r.to_table if r.from_table == node else r.from_table
            if nb not in visited:
                visited.add(nb)
                prev[nb] = (node, r)
                if nb == goal:
                    path, cur = [], goal
                    while cur != start:
                        p, rel = prev[cur]
                        path.append(rel)
                        cur = p
                    return list(reversed(path))
                q.append(nb)
    raise NoJoinPathError(f"No relationship path between '{start}' and '{goal}'. "
                          "Create a virtual relationship or select tables that are connected.")


def all_paths(rels: list[Relationship], start: str, goal: str, max_paths: int = 5) -> list[list[Relationship]]:
    """Enumerate alternative paths (when several valid routes exist)."""
    g = build_graph(rels)
    results: list[list[Relationship]] = []

    def dfs(node, target, path, seen):
        if len(results) >= max_paths:
            return
        if node == target and path:
            results.append(list(path))
            return
        for r in g.get(node, []):
            nb = r.to_table if r.from_table == node else r.from_table
            if nb in seen:
                continue
            seen.add(nb)
            path.append(r)
            dfs(nb, target, path, seen)
            path.pop()
            seen.discard(nb)

    dfs(start, goal, [], {start})
    return results
