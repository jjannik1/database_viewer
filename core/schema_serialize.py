"""Schema <-> JSON-able dict (schema-metadata caching for fast reopen)."""
from __future__ import annotations
from dataclasses import asdict
from core.models import Column, ForeignKey, Index, Relationship, Schema, Table


def schema_to_dict(schema: Schema) -> dict:
    return {
        "database_name": schema.database_name, "dialect": schema.dialect,
        "source": schema.source, "procedures": list(schema.procedures),
        "tables": [{
            "name": t.name, "table_type": t.table_type, "comment": t.comment,
            "columns": [asdict(c) for c in t.columns],
            "indexes": [asdict(i) for i in t.indexes],
            "foreign_keys": [asdict(f) for f in t.foreign_keys],
        } for t in schema.tables],
        "relationships": [asdict(r) for r in schema.relationships],
    }


def schema_from_dict(d: dict) -> Schema:
    schema = Schema(database_name=d["database_name"], dialect=d.get("dialect", "sqlite"),
                    source=d.get("source", ""), procedures=list(d.get("procedures") or []))
    for td in d.get("tables", []):
        t = Table(name=td["name"], table_type=td.get("table_type", "TABLE"),
                  comment=td.get("comment", ""),
                  columns=[Column(**c) for c in td.get("columns", [])],
                  indexes=[Index(**i) for i in td.get("indexes", [])],
                  foreign_keys=[ForeignKey(**f) for f in td.get("foreign_keys", [])])
        schema.tables.append(t)
    schema.relationships = [Relationship(**r) for r in d.get("relationships", [])]
    return schema
