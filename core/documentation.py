"""Database documentation generation (Markdown & HTML)."""
from __future__ import annotations
import html
from core.models import Schema


def schema_to_markdown(schema: Schema, row_counts: dict[str, int] | None = None) -> str:
    lines = [f"# Database Documentation — {schema.database_name}", "",
             f"- Dialect: `{schema.dialect}`", f"- Tables/views: {len(schema.tables)}",
             f"- Relationships: {len(schema.relationships)}", ""]
    for t in schema.tables:
        lines.append(f"## {t.name} ({t.table_type})")
        if t.comment:
            lines.append(f"Description: {t.comment}")
        if row_counts and t.name in row_counts:
            lines.append(f"Records: {row_counts[t.name]:,}")
        deps = dependencies_for(schema, t.name)
        if deps:
            lines.append("Dependencies: " + ", ".join(deps))
        lines.append("")
        lines.append("| Column | Type | Nullable | PK | Unique | Default |")
        lines.append("|---|---|---|---|---|---|")
        for c in t.columns:
            lines.append(f"| {c.name} | {c.data_type} | {'yes' if c.nullable else 'no'} | "
                         f"{'yes' if c.primary_key else ''} | {'yes' if c.unique else ''} | {c.default or ''} |")
        if t.indexes:
            lines.append("")
            lines.append("Indexes: " + "; ".join(
                f"`{ix.name}` ({', '.join(ix.columns)}{', UNIQUE' if ix.unique else ''})" for ix in t.indexes))
        if t.foreign_keys:
            lines.append("")
            lines.append("Foreign keys:")
            for fk in t.foreign_keys:
                lines.append(f"- `{fk.name}`: {', '.join(fk.from_columns)} -> "
                             f"{fk.to_table}({', '.join(fk.to_columns)})")
        lines.append("")
    lines.append("## Relationships")
    lines.append("")
    for r in schema.relationships:
        lines.append(f"- `{r.from_table}.{r.from_column}` -> `{r.to_table}.{r.to_column}` "
                     f"({r.kind}, {r.cardinality}"
                     + (f", confidence {r.confidence}" if r.kind == "inferred" else "") + ")")
    return "\n".join(lines) + "\n"


def dependencies_for(schema: Schema, table: str) -> list[str]:
    """Tables this table depends on (FK targets) and tables depending on it."""
    deps = []
    for fk in (schema.table(table).foreign_keys if schema.table(table) else []):
        deps.append(f"depends on {fk.to_table}({', '.join(fk.to_columns)})")
    for t in schema.tables:
        for fk in t.foreign_keys:
            if fk.to_table == table:
                deps.append(f"referenced by {t.name}")
    return deps


def schema_to_json(schema: Schema, row_counts: dict[str, int] | None = None) -> str:
    import json
    from core.schema_serialize import schema_to_dict
    d = schema_to_dict(schema)
    if row_counts:
        d["row_counts"] = row_counts
        for t in d["tables"]:
            if t["name"] in row_counts:
                t["row_count"] = row_counts[t["name"]]
    d["dependencies"] = {t.name: dependencies_for(schema, t.name) for t in schema.tables}
    return json.dumps(d, indent=2)


def documentation_to_pdf(schema: Schema, path: str, row_counts: dict[str, int] | None = None) -> None:
    """Multi-page text PDF documentation (built-in minimal writer)."""
    lines: list[str] = [f"Database Documentation - {schema.database_name}",
                        f"Dialect: {schema.dialect}  Tables/views: {len(schema.tables)}", ""]
    for t in schema.tables:
        lines.append(f"{t.name} ({t.table_type})" + (f" - {row_counts[t.name]:,} records"
                                                      if row_counts and t.name in row_counts else ""))
        if t.comment:
            lines.append(f"  Description: {t.comment}")
        for c in t.columns:
            tag = ("PK " if c.primary_key else "") + ("FK " if c.name in t.fk_column_names else "")
            uq = " UQ" if c.unique else ""
            lines.append(f"  {tag}{uq}{c.name} {c.data_type}" + ("" if c.nullable else " NOT NULL")
                         + (f" default {c.default}" if c.default else ""))
        for ix in t.indexes:
            lines.append(f"  Index {ix.name} ({', '.join(ix.columns)}"
                         + (", UNIQUE" if ix.unique else "") + ")")
        for fk in t.foreign_keys:
            lines.append(f"  FK {fk.name}: {', '.join(fk.from_columns)} -> "
                         f"{fk.to_table}({', '.join(fk.to_columns)})")
        for dep in dependencies_for(schema, t.name):
            lines.append(f"  Dependency: {dep}")
        lines.append("")
    lines.append("Relationships:")
    for r in schema.relationships:
        lines.append(f"  {r.from_table}.{r.from_column} -> {r.to_table}.{r.to_column} ({r.kind}, {r.cardinality})")
    # wrap long lines so nothing is silently truncated in the PDF
    wrapped: list[str] = []
    for _line in lines:
        while len(_line) > 108:
            wrapped.append(_line[:108])
            _line = "    " + _line[108:]
        wrapped.append(_line)
    lines = wrapped
    # paginate: 48 lines/page, A4 portrait
    pages = [lines[i:i + 48] for i in range(0, max(1, len(lines)), 48)]
    objs: list[bytes] = []
    content_ids, page_ids = [], []
    font_id = 3 + 2 * len(pages)
    for pi, page_lines in enumerate(pages):
        content_id = 3 + pi * 2
        page_id = content_id + 1
        def esc(s: str) -> str:
            s = s.encode("latin-1", "replace").decode("latin-1")
            return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")[:110]
        stream = "".join(
            f"BT /F1 10 Tf 0 0 0 rg 40 {800 - i * 16} Td ({esc(line)}) Tj ET\n"
            for i, line in enumerate(page_lines))
        body = stream.encode("latin-1", "replace")
        objs.append(b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream")
        kids = " ".join(f"{3 + i * 2 + 1} 0 R" for i in range(len(pages)))
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_id} 0 R "
                    f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        page_ids.append(page_id)
    header_objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
                   f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {len(pages)} >>".encode()]
    all_objs = header_objs + objs + [b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(all_objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(all_objs)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(all_objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    with open(path, "wb") as f:
        f.write(out)


def schema_to_html(schema: Schema, row_counts: dict[str, int] | None = None) -> str:
    md_rows = []
    for t in schema.tables:
        cols = "".join(
            f"<tr><td>{html.escape(c.name)}</td><td>{html.escape(c.data_type)}</td>"
            f"<td>{'yes' if c.nullable else 'no'}</td><td>{'PK' if c.primary_key else ''}"
            f"{' FK' if c.name in t.fk_column_names else ''}{' UQ' if c.unique else ''}</td>"
            f"<td>{html.escape(str(c.default or ''))}</td></tr>"
            for c in t.columns)
        fks = "".join(f"<li><code>{html.escape(fk.name)}</code>: {html.escape(', '.join(fk.from_columns))} "
                      f"&rarr; {html.escape(fk.to_table)}({html.escape(', '.join(fk.to_columns))})</li>"
                      for fk in t.foreign_keys)
        count_note = f" <small>· {row_counts[t.name]:,} records</small>" if row_counts and t.name in row_counts else ""
        desc = f"<p><i>{html.escape(t.comment)}</i></p>" if t.comment else ""
        ixs = "".join(f"<li><code>{html.escape(ix.name)}</code> ({html.escape(', '.join(ix.columns))}"
                      f"{', UNIQUE' if ix.unique else ''})</li>" for ix in t.indexes)
        deps = "".join(f"<li>{html.escape(d)}</li>" for d in dependencies_for(schema, t.name))
        md_rows.append(f"<h2>{html.escape(t.name)} <small>({html.escape(t.table_type)})</small>{count_note}</h2>"
                       + desc
                       + f"<table><tr><th>Column</th><th>Type</th><th>Nullable</th><th>Keys</th><th>Default</th></tr>{cols}</table>"
                       + (f"<p>Indexes:</p><ul>{ixs}</ul>" if ixs else "")
                       + (f"<p>Foreign keys:</p><ul>{fks}</ul>" if fks else "")
                       + (f"<p>Dependencies:</p><ul>{deps}</ul>" if deps else ""))
    rels = "".join(f"<li><code>{html.escape(r.from_table)}.{html.escape(r.from_column)}</code> &rarr; "
                   f"<code>{html.escape(r.to_table)}.{html.escape(r.to_column)}</code> "
                   f"({html.escape(r.kind)}, {html.escape(r.cardinality)})</li>" for r in schema.relationships)
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>Documentation — {html.escape(schema.database_name)}</title>"
            "<style>body{font-family:sans-serif;margin:2rem}table{border-collapse:collapse}"
            "td,th{border:1px solid #999;padding:4px 10px}code{background:#eee;padding:1px 4px}</style></head><body>"
            f"<h1>Database Documentation — {html.escape(schema.database_name)}</h1>"
            f"<p>Dialect: <code>{html.escape(schema.dialect)}</code> · Tables/views: {len(schema.tables)} · "
            f"Relationships: {len(schema.relationships)}</p>"
            + "".join(md_rows) + f"<h2>Relationships</h2><ul>{rels}</ul></body></html>")
