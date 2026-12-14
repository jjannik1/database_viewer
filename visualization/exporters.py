"""Diagram exporters: SVG (self-contained text), PNG (Pillow when available),
PDF (minimal built-in writer — no external dependency). All consume the same
positions map the interactive diagram uses."""
from __future__ import annotations
import html
from core.models import Schema


def _card_h(t) -> float:
    return 34 + len(t.columns) * 22 + 8


def export_svg(schema: Schema, positions: dict, path: str, card_w: float = 280.0) -> None:
    if not positions:
        raise ValueError("Nothing to export: no diagram positions.")
    max_x = max(x + card_w for x, y in positions.values()) + 40
    max_y = max(y + _card_h(schema.table(n)) for n, (x, y) in positions.items()
                if schema.table(n)) + 40
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{max_x:.0f}" height="{max_y:.0f}" '
             f'viewBox="0 0 {max_x:.0f} {max_y:.0f}">',
             '<rect width="100%" height="100%" fill="#1e1e2e"/>',
             '<defs><marker id="crow" markerWidth="12" markerHeight="12" refX="10" refY="6" '
             'orient="auto"><path d="M0,0 L12,6 L0,12 M0,6 L12,6" stroke="#e0e0e0" fill="none"/></marker></defs>']
    for r in schema.relationships:
        if r.from_table not in positions or r.to_table not in positions:
            continue
        x1, y1 = positions[r.from_table]
        x2, y2 = positions[r.to_table]
        t1, t2 = schema.table(r.from_table), schema.table(r.to_table)
        y1 += _row_y(t1, r.from_column)
        y2 += _row_y(t2, r.to_column)
        color = "#89b4fa" if r.kind == "confirmed" else ("#f9e2af" if r.kind == "virtual" else "#fab387")
        dash = "" if r.kind == "confirmed" else ' stroke-dasharray="6,4"'
        parts.append(f'<line x1="{x1+card_w:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" '
                     f'stroke="{color}" stroke-width="1.5" marker-end="url(#crow)"{dash}/>')
    for t in schema.tables:
        if t.name not in positions:
            continue
        x, y = positions[t.name]
        parts.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{card_w:.0f}" height="{_card_h(t):.0f}" '
                     f'rx="8" fill="#313244" stroke="#89b4fa"/>')
        parts.append(f'<rect x="{x:.0f}" y="{y:.0f}" width="{card_w:.0f}" height="30" rx="8" fill="#45475a"/>')
        parts.append(f'<text x="{x+10:.0f}" y="{y+20:.0f}" fill="#cdd6f4" font-family="monospace" '
                     f'font-weight="bold" font-size="13">{html.escape(t.name)}</text>')
        for i, c in enumerate(t.columns):
            badge = ("PK " if c.primary_key else "") + ("FK " if c.name in t.fk_column_names else "")
            label = f"{badge}{c.name} {c.data_type}" + ("" if c.nullable else " NOT NULL")
            parts.append(f'<text x="{x+12:.0f}" y="{y+52+i*22:.0f}" fill="#cdd6f4" '
                         f'font-family="monospace" font-size="12">{html.escape(label)}</text>')
    parts.append("</svg>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))


def _row_y(table, column: str) -> float:
    if table is None:
        return 50.0
    for i, c in enumerate(table.columns):
        if c.name == column:
            return 48 + i * 22
    return 50.0


def export_png(schema: Schema, positions: dict, path: str, card_w: float = 280.0) -> None:
    try:
        from PIL import Image, ImageDraw
    except ImportError as e:
        raise RuntimeError("PNG export needs Pillow (pip install Pillow). SVG/PDF work without it.") from e
    if not positions:
        raise ValueError("Nothing to export.")
    W = int(max(x + card_w for x, y in positions.values()) + 40)
    H = int(max(y + _card_h(schema.table(n)) for n, (x, y) in positions.items() if schema.table(n)) + 40)
    img = Image.new("RGB", (W, H), (30, 30, 46))
    d = ImageDraw.Draw(img)
    for r in schema.relationships:
        if r.from_table in positions and r.to_table in positions:
            x1, y1 = positions[r.from_table]
            x2, y2 = positions[r.to_table]
            y1 += _row_y(schema.table(r.from_table), r.from_column)
            y2 += _row_y(schema.table(r.to_table), r.to_column)
            d.line([x1 + card_w, y1, x2, y2], fill=(137, 180, 250), width=2)
    for t in schema.tables:
        if t.name not in positions:
            continue
        x, y = positions[t.name]
        h = _card_h(t)
        d.rounded_rectangle([x, y, x + card_w, y + h], 8, fill=(49, 50, 68), outline=(137, 180, 250))
        d.rounded_rectangle([x, y, x + card_w, y + 30], 8, fill=(69, 71, 90))
        d.text((x + 10, y + 8), t.name, fill=(205, 214, 244))
        for i, c in enumerate(t.columns):
            badge = ("PK " if c.primary_key else "") + ("FK " if c.name in t.fk_column_names else "")
            d.text((x + 12, y + 38 + i * 22), f"{badge}{c.name} {c.data_type}", fill=(205, 214, 244))
    img.save(path, "PNG")


def export_pdf(schema: Schema, positions: dict, path: str, card_w: float = 280.0) -> None:
    """Minimal single-page PDF rendering table cards as text (valid, openable)."""
    if not positions:
        raise ValueError("Nothing to export.")
    W = max(x + card_w for x, y in positions.values()) + 40
    H = max(y + _card_h(schema.table(n)) for n, (x, y) in positions.items() if schema.table(n)) + 40
    # Scale to A4-ish landscape if huge
    scale = min(1.0, 1100.0 / max(W, 1), 800.0 / max(H, 1))
    pw, ph = int(W * scale) + 40, int(H * scale) + 40

    def esc(s: str) -> str:
        return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")

    stream: list[str] = ["q", f"{scale} 0 0 {scale} 20 20 cm"]
    for r in schema.relationships:
        if r.from_table in positions and r.to_table in positions:
            x1, y1 = positions[r.from_table]
            x2, y2 = positions[r.to_table]
            y1 = H - y1 - _row_y(schema.table(r.from_table), r.from_column)
            y2 = H - y2 - _row_y(schema.table(r.to_table), r.to_column)
            stream.append(f"0.5 0.7 1 RG 1.2 w {x1+card_w:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S")
    for t in schema.tables:
        if t.name not in positions:
            continue
        x, y = positions[t.name]
        ytop = H - y
        stream.append(f"0.2 0.2 0.3 RG 0.85 0.9 1 rg {x:.1f} {ytop-_card_h(t):.1f} {card_w:.0f} {_card_h(t):.0f} re B")
        stream.append(f"BT /F1 12 Tf 0 0 0 rg {x+8:.1f} {ytop-18:.1f} Td ({esc(t.name)}) Tj ET")
        for i, c in enumerate(t.columns):
            badge = ("PK " if c.primary_key else "") + ("FK " if c.name in t.fk_column_names else "")
            label = f"{badge}{c.name} {c.data_type}"
            stream.append(f"BT /F1 9 Tf 0 0 0 rg {x+10:.1f} {ytop-42-i*16:.1f} Td ({esc(label)}) Tj ET")
    stream.append("Q")
    content = "\n".join(stream).encode("latin-1", "replace")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [3 0 R] /Count 1 >>".encode(),
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw} {ph}] /Contents 4 0 R "
        f"/Resources << /Font << /F1 5 0 R >> >> >>".encode(),
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    with open(path, "wb") as f:
        f.write(out)
