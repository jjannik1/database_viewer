"""Database health & analysis — findings are *suggestions*, never fixes.

Schema-only checks always run. Value checks (orphan FK values, duplicates in
unique columns, huge tables) run only when an adapter is supplied, use
read-only SELECTs, and never modify the database.
"""
from __future__ import annotations
from dataclasses import dataclass
from core.dialect_manager import quote_ident
from core.models import Schema

LARGE_TABLE_THRESHOLD = 1_000_000


@dataclass
class Finding:
    severity: str   # warning | info | suggestion
    category: str
    table: str
    detail: str


def analyze_schema(schema: Schema, adapter=None, row_counts: dict[str, int] | None = None,
                   should_cancel=None) -> list[Finding]:
    """``should_cancel`` (callable -> bool) is polled between checks so a
    background run can be cancelled (§11); findings gathered so far are
    returned when cancellation is requested."""
    findings: list[Finding] = []
    qd = schema.dialect if schema.dialect in ("sqlite", "postgresql", "mysql",
           "mariadb", "sqlserver", "oracle", "duckdb", "cockroachdb") else "sqlite"
    for t in schema.tables:
        if t.table_type != "TABLE":
            continue
        if not t.pk_columns:
            findings.append(Finding("warning", "no_primary_key", t.name,
                                    "Table has no primary key — add one for reliable identity/joins."))
        fk_cols = t.fk_column_names
        indexed = {c for ix in t.indexes for c in ix.columns}
        for col in sorted(fk_cols):
            if col not in indexed and not (t.column(col) and t.column(col).primary_key):
                findings.append(Finding("suggestion", "missing_fk_index", t.name,
                                        f"Foreign-key column '{col}' is not indexed — joins/lookups may be slow."))
        if row_counts and t.name in row_counts and row_counts[t.name] > LARGE_TABLE_THRESHOLD:
            findings.append(Finding("info", "large_table", t.name,
                                    f"{row_counts[t.name]:,} rows — consider partitioning/archiving if it keeps growing."))
        # suspicious FK-looking columns with no relationship declared at all
        rel_cols = {r.from_column for r in schema.relationships if r.from_table == t.name}
        for c in t.columns:
            if c.name.lower().endswith("_id") and not c.primary_key and c.name not in fk_cols \
                    and c.name not in rel_cols:
                findings.append(Finding("suggestion", "suspicious_relationship", t.name,
                                        f"Column '{c.name}' looks like a foreign key but no "
                                        "relationship is declared — DBUniverse may suggest one "
                                        "(inferred; confirm before use)."))
    def _cancelled() -> bool:
        try:
            return bool(should_cancel()) if should_cancel else False
        except Exception:
            return False

    if not _cancelled():
        findings += _suspicious_fk_targets(schema)
        findings += _inconsistent_column_types(schema)
    if adapter is not None and not _cancelled():
        findings += _value_checks(schema, adapter, qd, should_cancel)
    return findings


def _suspicious_fk_targets(schema: Schema) -> list[Finding]:
    """FKs pointing at a column that is neither PK nor unique are suspicious:
    joins would multiply rows unpredictably. Suggestion only — read-only."""
    out = []
    for t in schema.tables:
        for fk in t.foreign_keys:
            target = schema.table(fk.to_table)
            if target is None:
                out.append(Finding("warning", "suspicious_relationship", t.name,
                                   f"Foreign key {fk.name} references unknown table "
                                   f"'{fk.to_table}'."))
                continue
            for tc in fk.to_columns:
                if not target.is_unique_column(tc):
                    out.append(Finding("warning", "suspicious_relationship", t.name,
                                       f"Foreign key {fk.name} references {fk.to_table}.{tc} "
                                       "which is not a primary key or unique column — "
                                       "joins may duplicate rows."))
    return out


def _type_family(data_type: str) -> str:
    dt = (data_type or "").upper()
    if "INT" in dt:
        return "INTEGER"
    if any(x in dt for x in ("CHAR", "TEXT", "CLOB")):
        return "TEXT"
    if any(x in dt for x in ("REAL", "FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "NUMBER")):
        return "NUMERIC"
    if "BOOL" in dt:
        return "BOOLEAN"
    if "DATE" in dt or "TIME" in dt:
        return "TEMPORAL"
    return dt.split("(")[0].strip() or "UNKNOWN"


def _inconsistent_column_types(schema: Schema) -> list[Finding]:
    """Same-named columns should usually share a type family; divergent
    families (customer_id INTEGER vs TEXT) break joins/comparisons."""
    from collections import defaultdict
    by_name: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for t in schema.tables:
        for c in t.columns:
            by_name[c.name][_type_family(c.data_type)].add(f"{t.name}({c.data_type or '?'})")
    out = []
    for name, families in sorted(by_name.items()):
        if name == "id" or len(families) < 2:
            continue
        detail = "; ".join(f"{fam}: {', '.join(sorted(tbls)[:4])}"
                           for fam, tbls in sorted(families.items()))
        out.append(Finding("suggestion", "inconsistent_column_types", "",
                           f"Column '{name}' has inconsistent type families — {detail}"))
    return out


def _value_checks(schema: Schema, adapter, qd: str, should_cancel=None) -> list[Finding]:
    def _cancelled() -> bool:
        try:
            return bool(should_cancel()) if should_cancel else False
        except Exception:
            return False

    out: list[Finding] = []
    # orphan FK values: FK values with no matching parent row
    for t in schema.tables:
        if _cancelled():
            return out
        for fk in t.foreign_keys:
            for fc, tc in zip(fk.from_columns, fk.to_columns):
                try:
                    sql = (f"SELECT COUNT(*) FROM {quote_ident(t.name, qd)} c "
                           f"WHERE c.{quote_ident(fc, qd)} IS NOT NULL AND NOT EXISTS "
                           f"(SELECT 1 FROM {quote_ident(fk.to_table, qd)} p "
                           f"WHERE p.{quote_ident(tc, qd)} = c.{quote_ident(fc, qd)})")
                    _cols, rows = adapter.execute_query(sql)
                    n = int(rows[0][0]) if rows else 0
                    if n:
                        out.append(Finding("warning", "orphaned_records", t.name,
                                           f"{n} row(s) in '{fc}' reference missing "
                                           f"{fk.to_table}.{tc} (possible orphaned records)."))
                except Exception:
                    continue
    # duplicates in supposedly-unique columns
    for t in schema.tables:
        if _cancelled():
            return out
        for c in t.columns:
            if c.unique and not c.primary_key:
                try:
                    sql = (f"SELECT {quote_ident(c.name, qd)}, COUNT(*) FROM {quote_ident(t.name, qd)} "
                           f"WHERE {quote_ident(c.name, qd)} IS NOT NULL "
                           f"GROUP BY {quote_ident(c.name, qd)} HAVING COUNT(*) > 1")
                    _cols, rows = adapter.execute_query(sql)
                    if rows:
                        out.append(Finding("warning", "duplicate_unique_values", t.name,
                                           f"Column '{c.name}' is marked unique but has "
                                           f"{len(rows)} duplicated value(s)."))
                except Exception:
                    continue
    return out
