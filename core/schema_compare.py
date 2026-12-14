"""Schema comparison between two inspected databases."""
from __future__ import annotations
from dataclasses import dataclass
from core.models import Schema


@dataclass
class Diff:
    kind: str      # table/view added|removed, column added|removed|changed,
                   # index/fk added|removed|changed, relationship added|removed,
                   # type_changed (TABLE<->VIEW), procedure added|removed
    table: str
    column: str = ""
    detail: str = ""


def compare_schemas(a: Schema, b: Schema) -> list[Diff]:
    """Diff from a -> b (b is 'current')."""
    diffs: list[Diff] = []
    at = {t.name: t for t in a.tables}
    bt = {t.name: t for t in b.tables}
    for name in sorted(set(bt) - set(at)):
        kind = "view_added" if bt[name].table_type == "VIEW" else "table_added"
        diffs.append(Diff(kind, name, detail=f"{bt[name].table_type} exists only in second schema"))
    for name in sorted(set(at) - set(bt)):
        kind = "view_removed" if at[name].table_type == "VIEW" else "table_removed"
        diffs.append(Diff(kind, name, detail=f"{at[name].table_type} exists only in first schema"))
    for name in sorted(set(at) & set(bt)):
        ac = {c.name: c for c in at[name].columns}
        bc = {c.name: c for c in bt[name].columns}
        for cn in sorted(set(bc) - set(ac)):
            diffs.append(Diff("column_added", name, cn, f"{bc[cn].data_type}"))
        for cn in sorted(set(ac) - set(bc)):
            diffs.append(Diff("column_removed", name, cn, f"{ac[cn].data_type}"))
        for cn in sorted(set(ac) & set(bc)):
            x, y = ac[cn], bc[cn]
            changes = []
            if x.data_type != y.data_type:
                changes.append(f"type {x.data_type} -> {y.data_type}")
            if x.nullable != y.nullable:
                changes.append(f"nullable {x.nullable} -> {y.nullable}")
            if x.primary_key != y.primary_key:
                changes.append(f"pk {x.primary_key} -> {y.primary_key}")
            if changes:
                diffs.append(Diff("column_changed", name, cn, "; ".join(changes)))
        # indexes
        a_ix = {ix.name: ix for ix in at[name].indexes}
        b_ix = {ix.name: ix for ix in bt[name].indexes}
        for n in sorted(set(b_ix) - set(a_ix)):
            diffs.append(Diff("index_added", name, n, f"({', '.join(b_ix[n].columns)})"))
        for n in sorted(set(a_ix) - set(b_ix)):
            diffs.append(Diff("index_removed", name, n, f"({', '.join(a_ix[n].columns)})"))
        for n in sorted(set(a_ix) & set(b_ix)):
            if a_ix[n].columns != b_ix[n].columns or a_ix[n].unique != b_ix[n].unique:
                diffs.append(Diff("index_changed", name, n,
                                  f"{a_ix[n].columns} -> {b_ix[n].columns}"))
        # foreign keys / relationships
        def fk_sig(t):
            return {(tuple(f.from_columns), f.to_table, tuple(f.to_columns)) for f in t.foreign_keys}
        for sig in sorted(fk_sig(bt[name]) - fk_sig(at[name]), key=str):
            diffs.append(Diff("fk_added", name, "", f"{sig[0]} -> {sig[1]}{sig[2]}"))
        for sig in sorted(fk_sig(at[name]) - fk_sig(bt[name]), key=str):
            diffs.append(Diff("fk_removed", name, "", f"{sig[0]} -> {sig[1]}{sig[2]}"))
        if at[name].table_type != bt[name].table_type:
            diffs.append(Diff("type_changed", name, "",
                              f"{at[name].table_type} -> {bt[name].table_type}"))
    # relationship-level diffs (confirmed FK pairs)
    def rel_pairs(s):
        return {(r.from_table, r.from_column, r.to_table, r.to_column)
                for r in s.relationships if r.kind == "confirmed"}
    for p in sorted(rel_pairs(b) - rel_pairs(a)):
        diffs.append(Diff("relationship_added", p[0], p[1], f"-> {p[2]}.{p[3]}"))
    for p in sorted(rel_pairs(a) - rel_pairs(b)):
        diffs.append(Diff("relationship_removed", p[0], p[1], f"-> {p[2]}.{p[3]}"))
    # stored procedures / routines where an adapter reports them
    for name in sorted(set(b.procedures) - set(a.procedures)):
        diffs.append(Diff("procedure_added", "", name, "exists only in second schema"))
    for name in sorted(set(a.procedures) - set(b.procedures)):
        diffs.append(Diff("procedure_removed", "", name, "exists only in first schema"))
    return diffs
