"""Automatic diagram layout.

Layered layout: FK targets (parents) sit left, dependents to the right;
layer = longest FK chain depth. Disconnected components are placed side by
side. Cycles fall back to BFS layers so layout always terminates.
Handles hundreds of tables by simple deterministic placement (no O(n^3)).
"""
from __future__ import annotations
import math
from collections import defaultdict, deque
from core.models import Schema


def _components(schema: Schema) -> list[list[str]]:
    adj: dict[str, set[str]] = defaultdict(set)
    for r in schema.relationships:
        adj[r.from_table].add(r.to_table)
        adj[r.to_table].add(r.from_table)
    seen, comps = set(), []
    for t in schema.tables:
        if t.name in seen:
            continue
        comp, stack = [], [t.name]
        seen.add(t.name)
        while stack:
            n = stack.pop()
            comp.append(n)
            for nb in adj.get(n, ()):
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        comps.append(sorted(comp))
    return comps


def _layers(schema: Schema, comp: list[str]) -> dict[str, int]:
    comp_set = set(comp)
    parents: dict[str, set[str]] = defaultdict(set)  # table -> tables it FK-references
    for t in schema.tables:
        if t.name in comp_set:
            for fk in t.foreign_keys:
                if fk.to_table in comp_set and fk.to_table != t.name:
                    parents[t.name].add(fk.to_table)
    # Also include relationship-only links (virtual/inferred accepted)
    for r in schema.relationships:
        if r.from_table in comp_set and r.to_table in comp_set and r.from_table != r.to_table:
            parents[r.from_table].add(r.to_table)
    layer: dict[str, int | None] = {n: None for n in comp}
    # Kahn-style longest-path layering with cycle-safe iteration bound
    for _ in range(len(comp) + 2):
        changed = False
        for n in comp:
            ps = parents.get(n, set())
            if not ps:
                new = 0
            elif all(layer[p] is not None for p in ps):
                new = max(layer[p] for p in ps) + 1  # type: ignore
            else:
                continue
            if layer[n] != new:
                layer[n] = new
                changed = True
        if not changed:
            break
    # Anything left is in a cycle: BFS layers from arbitrary root
    remaining = [n for n in comp if layer[n] is None]
    if remaining:
        adj: dict[str, set[str]] = defaultdict(set)
        for n, ps in parents.items():
            for p in ps:
                adj[n].add(p)
                adj[p].add(n)
        q = deque(remaining[:1])
        layer[remaining[0]] = 0
        seen = {remaining[0]}
        while q:
            n = q.popleft()
            for nb in adj.get(n, ()):
                if nb not in seen:
                    seen.add(nb)
                    layer[nb] = (layer[n] or 0) + 1
                    q.append(nb)
        for n in remaining:
            if layer[n] is None:
                layer[n] = 0
    return {k: int(v or 0) for k, v in layer.items()}


def auto_layout(schema: Schema, card_w: float = 280.0) -> dict[str, tuple[float, float]]:
    """Return {table_name: (x, y)} top-left positions."""
    comps = _components(schema)
    positions: dict[str, tuple[float, float]] = {}
    x_offset = 0.0
    for comp in comps:
        layers = _layers(schema, comp)
        by_layer: dict[int, list[str]] = defaultdict(list)
        for n in comp:
            by_layer[layers[n]].append(n)
        max_rows = 0
        for li in sorted(by_layer):
            names = sorted(by_layer[li])
            max_rows = max(max_rows, len(names))
            for row, name in enumerate(names):
                # estimate height from column count (matches card renderer)
                t = schema.table(name)
                h = 34 + (len(t.columns) * 22 if t else 100)
                y = row * 250.0
                positions[name] = (x_offset + li * (card_w + 110), y)
        x_offset += (max(by_layer.keys()) + 1) * (card_w + 110) + 160
    return positions


def grouped_layout(schema: Schema, card_w: float = 280.0) -> dict[str, tuple[float, float]]:
    """Group tables by shared name prefix (e.g. order_* together, user_* together)
    or by connected component when no prefix grouping exists. Groups are stacked
    vertically with a clear gap — the 'table grouping' organisation mode."""
    from collections import defaultdict as _dd
    groups: dict[str, list[str]] = _dd(list)
    comps = _components(schema)
    comp_of = {}
    for ci, comp in enumerate(comps):
        for n in comp:
            comp_of[n] = ci
    for t in schema.tables:
        prefix = t.name.split("_")[0] if "_" in t.name else t.name
        # only use prefix groups with >=2 members; singletons join their component group
        groups[prefix].append(t.name)
    # merge singleton prefix groups into component groups
    final: dict[str, list[str]] = _dd(list)
    for prefix, names in groups.items():
        if len(names) >= 2:
            final[prefix] = names
        else:
            final[f"component_{comp_of[names[0]]}"].extend(names)
    positions: dict[str, tuple[float, float]] = {}
    y_offset = 0.0
    for gname in sorted(final, key=lambda g: min(final[g])):
        names = sorted(final[gname])
        cols = max(1, int((len(names) ** 0.5)))
        for i, n in enumerate(names):
            positions[n] = ((i % cols) * (card_w + 70), y_offset + (i // cols) * 280.0)
        rows = (len(names) + cols - 1) // cols
        y_offset += rows * 280.0 + 120
    return positions


def grid_layout(schema: Schema, card_w: float = 280.0) -> dict[str, tuple[float, float]]:
    names = [t.name for t in schema.tables]
    cols = max(1, math.ceil(math.sqrt(len(names) or 1)))
    return {n: ((i % cols) * (card_w + 60), (i // cols) * 320.0) for i, n in enumerate(names)}
