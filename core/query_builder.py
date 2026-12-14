"""Visual query builder.

Selection (table -> columns) -> internal QuerySpec (joins resolved by BFS
over *confirmed/virtual* relationships only; inferred ones must be explicitly
accepted by the user) -> dialect-aware SQL string. Generation is per-dialect
(quoting, TOP vs LIMIT vs FETCH, placeholders) — never keyword substitution.

Example from the spec:
  customers(first_name,last_name) + orders(order_date,total) +
  order_items(quantity)  =>  SELECT ... FROM customers
  INNER JOIN orders ON customers.customer_id = orders.customer_id
  INNER JOIN order_items ON orders.order_id = order_items.order_id
"""
from __future__ import annotations
from dataclasses import dataclass, field
from core.dialect_manager import get_dialect, quote_ident, quote_qualified
from core.function_catalog import render_function_expr
from core.models import Relationship, Schema
from core.relationship_engine import NoJoinPathError, all_paths, find_join_path
from core.sql_utils import literal

JOIN_TYPES = ["INNER JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL OUTER JOIN", "CROSS JOIN"]
AGGREGATES = ["", "COUNT", "SUM", "AVG", "MIN", "MAX"]


@dataclass
class SelectedColumn:
    table: str
    column: str
    alias: str = ""
    aggregate: str = ""  # COUNT/SUM/...
    # Scalar function wrapping the column (or its aggregate), e.g.
    # UPPER(name), ROUND(total, 2), ABS(SUM(x)). Extra literal arguments
    # beyond the column live in function_args (rendered/bound like values).
    function: str = ""
    function_args: list = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str]:
        return (self.table, self.column)


@dataclass
class JoinSpec:
    relationship: Relationship
    join_type: str = "INNER JOIN"
    # direction: tables in traversal order (prev -> next) for correct ON sides
    from_table: str = ""
    to_table: str = ""

    @property
    def dedup_key(self):
        r = self.relationship
        return (r.from_table, r.from_column, r.to_table, r.to_column)


@dataclass
class WhereClause:
    table: str
    column: str
    operator: str = "="
    value: object = ""
    # Nested query (§3): when set, the condition renders as
    # ``<col> <operator> (<subquery SQL>)`` and ``value`` is ignored.
    # The subquery is a full QuerySpec (its own WHERE/GROUP BY/... apply).
    subquery: object = None  # QuerySpec | None (forward ref)
    # Scalar function applied to the column before comparing, e.g.
    # WHERE UPPER(name) = 'ADA' or WHERE YEAR(order_date) = 2026.
    # Aggregates here are an error (see core.function_catalog validation).
    function: str = ""
    function_args: list = field(default_factory=list)


@dataclass
class OrderClause:
    table: str
    column: str
    direction: str = "ASC"


@dataclass
class QuerySpec:
    dialect: str = "sqlite"
    distinct: bool = False
    selects: list[SelectedColumn] = field(default_factory=list)
    from_table: str = ""
    joins: list[JoinSpec] = field(default_factory=list)
    where: list[WhereClause] = field(default_factory=list)
    group_by: list[tuple[str, str]] = field(default_factory=list)
    having: str = ""
    order_by: list[OrderClause] = field(default_factory=list)
    limit: int | None = None
    offset: int = 0
    union_sql: str = ""      # appended as UNION <sql>
    union_all: bool = False
    # Derived table (§3 nested queries): when set, the FROM clause renders
    # ``FROM (<from_subquery SQL>) AS <from_alias>`` and ``from_table`` is the
    # alias the outer selects/where reference.
    from_subquery: object = None  # QuerySpec | None (forward ref)
    from_alias: str = ""

    @property
    def tables_involved(self) -> list[str]:
        tables = []
        if self.from_table:
            tables.append(self.from_table)
        for j in self.joins:
            if j.to_table not in tables:
                tables.append(j.to_table)
        return tables


class VisualQueryBuilder:
    def __init__(self, schema: Schema, relationships: list[Relationship]):
        self.schema = schema
        self.relationships = relationships

    def build(self, selection: dict[str, list[str]], dialect: str = "sqlite",
              existing_joins: list[JoinSpec] | None = None,
              join_type_overrides: dict[tuple, str] | None = None,
              preferred_paths: dict[tuple, list[str]] | None = None) -> QuerySpec:
        """selection: {table: [columns]} in display order.
        Raises NoJoinPathError when tables cannot be connected by real paths."""
        spec = QuerySpec(dialect=dialect)
        needed = [t for t, cols in selection.items() if cols]
        if not needed:
            return spec
        spec.from_table = needed[0]
        for t in needed:
            for c in selection[t] or []:
                spec.selects.append(SelectedColumn(table=t, column=c))
        overrides = join_type_overrides or {}
        used: dict[tuple, JoinSpec] = {}
        for j in (existing_joins or []):
            used[j.dedup_key] = j
        for target in needed[1:]:
            if target in [spec.from_table] + [j.to_table for j in spec.joins]:
                path = self._path_from_connected(spec, target)
            else:
                path = self._choose_path(spec.from_table, target, preferred_paths)
            current = spec.from_table
            for rel in path:
                nxt = rel.to_table if rel.from_table == current else rel.from_table
                # flip rel so traversal direction is current -> nxt for ON rendering
                js = JoinSpec(relationship=rel, from_table=current, to_table=nxt,
                              join_type=overrides.get(rel.dedup_key if hasattr(rel, "dedup_key") else
                                                       (rel.from_table, rel.from_column, rel.to_table, rel.to_column),
                                                      "INNER JOIN"))
                key = (rel.from_table, rel.from_column, rel.to_table, rel.to_column)
                if key not in used and all(j.dedup_key != key for j in spec.joins):
                    spec.joins.append(js)
                    used[key] = js
                current = nxt
        return spec

    def _choose_path(self, start: str, goal: str, preferred_paths) -> list[Relationship]:
        """Use the user-chosen path when several valid routes exist (§3);
        otherwise the shortest path. Never invents a route."""
        if preferred_paths:
            pref = preferred_paths.get((start, goal)) or preferred_paths.get((goal, start))
            if pref:
                for cand in all_paths(self.relationships, start, goal, max_paths=12):
                    if [r.id for r in cand] == list(pref):
                        return cand
                for cand in all_paths(self.relationships, goal, start, max_paths=12):
                    if [r.id for r in cand] == list(pref):
                        return list(reversed(cand))
        return find_join_path(self.relationships, start, goal)

    def _path_from_connected(self, spec: QuerySpec, target: str):
        connected = spec.tables_involved
        best = None
        for src in connected:
            try:
                p = find_join_path(self.relationships, src, target)
            except NoJoinPathError:
                continue
            if best is None or len(p) < len(best[1]):
                best = (src, p)
        if best is None:
            raise NoJoinPathError(
                f"No relationship path from {connected} to '{target}'. "
                "No join was invented; select connected tables or add a virtual relationship.")
        # Re-express path starting at spec.from_table traversal is handled by caller
        # ordering via current=node walk; return path (walk starts at from_table,
        # so we need a path anchored at from_table when possible)
        try:
            return find_join_path(self.relationships, spec.from_table, target)
        except NoJoinPathError:
            return best[1]


def generate_sql(spec: QuerySpec, dialect: str | None = None,
                 param_sink: list | None = None) -> str:
    """Render a QuerySpec to dialect-correct, pretty SQL.

    When ``param_sink`` is a list, WHERE values are appended to it in order
    and placeholders are emitted instead of literals (the safe execution
    path, §12) — no fragile string replacement of literals."""
    d_id = dialect or spec.dialect
    d = get_dialect(d_id)

    def _lit(v) -> str:
        if param_sink is None:
            return literal(v)
        param_sink.append(v)
        ph = d.param_placeholder
        if ph.startswith(":") and ph[1:].isdigit():  # Oracle-style :1, :2, ...
            return f":{len(param_sink)}"
        return ph
    if not spec.from_table or not spec.selects:
        return "-- Select at least one column to generate a query."
    sel_parts = []
    for s in spec.selects:
        expr = quote_qualified(s.table, s.column, d_id)
        if s.aggregate:
            expr = f"{s.aggregate}({expr})"
        if getattr(s, "function", ""):
            expr = render_function_expr(
                s.function, expr, d_id,
                [_lit(a) for a in (getattr(s, "function_args", []) or [])])
        if s.alias:
            expr += f" AS {quote_ident(s.alias, d_id)}"
        sel_parts.append(expr)
    def _render_inner(inner_spec) -> str:
        """Render a nested QuerySpec without its trailing semicolon.

        Rendering happens inline (FROM is built before WHERE conditions,
        IN-subqueries at their condition's position) so parameter order in
        ``param_sink`` always matches textual placeholder order."""
        return generate_sql(inner_spec, d_id, param_sink=param_sink).strip().rstrip(";")

    head = "SELECT " + ("DISTINCT " if spec.distinct else "") + ", ".join(sel_parts)
    if spec.from_subquery is not None:
        _alias = spec.from_alias or "subquery"
        from_line = (f"FROM ({_render_inner(spec.from_subquery)}) "
                     f"AS {quote_ident(_alias, d_id)}")
    else:
        from_line = f"FROM {quote_ident(spec.from_table, d_id)}"
    lines = [head, from_line]
    for j in spec.joins:
        r = j.relationship
        jt = j.join_type.upper()
        if jt == "CROSS JOIN":
            lines.append(f"CROSS JOIN {quote_ident(j.to_table, d_id)}")
        else:
            # ON equality oriented along traversal: j.from_table.col = j.to_table.col
            if r.from_table == j.from_table and r.to_table == j.to_table:
                left = quote_qualified(r.from_table, r.from_column, d_id)
                right = quote_qualified(r.to_table, r.to_column, d_id)
            elif r.to_table == j.from_table and r.from_table == j.to_table:
                left = quote_qualified(r.from_table, r.from_column, d_id)
                right = quote_qualified(r.to_table, r.to_column, d_id)
                left, right = right, left
            else:  # path through an intermediate already joined: orient by relationship ends
                left = quote_qualified(r.from_table, r.from_column, d_id)
                right = quote_qualified(r.to_table, r.to_column, d_id)
            lines.append(f"{jt} {quote_ident(j.to_table, d_id)} ON {left} = {right}")
    if spec.where:
        conds = []
        for w in spec.where:
            col = quote_qualified(w.table, w.column, d_id)
            if getattr(w, "function", ""):
                col = render_function_expr(
                    w.function, col, d_id,
                    [_lit(a) for a in (getattr(w, "function_args", []) or [])])
            if getattr(w, "subquery", None) is not None:
                op = w.operator.upper()
                if op not in ("IN", "NOT IN", "=", "<>", "<", "<=", ">", ">="):
                    op = "IN"
                conds.append(f"{col} {op} ({_render_inner(w.subquery)})")
            elif w.operator.upper() == "IS NULL":
                conds.append(f"{col} IS NULL")
            elif w.operator.upper() == "IS NOT NULL":
                conds.append(f"{col} IS NOT NULL")
            elif w.operator.upper() == "IN":
                vals = w.value if isinstance(w.value, (list, tuple)) else [w.value]
                conds.append(f"{col} IN ({', '.join(_lit(v) for v in vals)})")
            elif w.operator.upper() == "BETWEEN":
                lo, hi = (list(w.value) + ["", ""])[:2] if isinstance(w.value, (list, tuple)) else (w.value, w.value)
                conds.append(f"{col} BETWEEN {_lit(lo)} AND {_lit(hi)}")
            else:
                conds.append(f"{col} {w.operator} {_lit(w.value)}")
        lines.append("WHERE " + " AND ".join(conds))
    if spec.group_by:
        lines.append("GROUP BY " + ", ".join(quote_qualified(t, c, d_id) for t, c in spec.group_by))
    if spec.having.strip():
        lines.append(f"HAVING {spec.having.strip()}")
    order_sql = ""
    if spec.order_by:
        order_sql = "ORDER BY " + ", ".join(
            f"{quote_qualified(o.table, o.column, d_id)} {o.direction.upper()}" for o in spec.order_by)
    limit_sql = ""
    if spec.limit is not None:
        if d.limit_style == "top":
            head_top = f"SELECT TOP {spec.limit}"
            lines[0] = head_top + lines[0][len("SELECT"):]
            if spec.offset:
                order_sql = (order_sql or "ORDER BY (SELECT NULL)") + f" OFFSET {spec.offset} ROWS"
        elif d.limit_style == "fetch":
            if not order_sql and spec.offset:
                order_sql = "ORDER BY 1"
            limit_sql = (f"OFFSET {spec.offset} ROWS FETCH NEXT {spec.limit} ROWS ONLY" if spec.offset
                         else f"FETCH FIRST {spec.limit} ROWS ONLY")
        else:
            limit_sql = f"LIMIT {spec.limit}" + (f" OFFSET {spec.offset}" if spec.offset else "")
    if order_sql:
        lines.append(order_sql)
    if limit_sql:
        lines.append(limit_sql)
    sql = "\n".join(lines)
    if spec.union_sql.strip():
        sql += ("\nUNION ALL\n" if spec.union_all else "\nUNION\n") + spec.union_sql.strip().rstrip(";")
    return sql + ";"


def generate_parameterized(spec: QuerySpec, dialect: str | None = None) -> tuple[str, list]:
    """Same generation but WHERE values become bound parameters (safe execution).

    Values are collected during rendering (never string-replaced afterwards),
    so a value that coincidentally looks like a LIMIT or appears in an
    earlier literal cannot corrupt placeholder alignment."""
    params: list = []
    sql = generate_sql(spec, dialect, param_sink=params)
    return sql, params
