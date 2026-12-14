"""Universal query-language engine.

Each language is a registered generator plug-in:
  dialect_id -> fn(schema, spec) -> str
SQL dialects are rendered by core.query_builder; NoSQL languages get honest,
native generators instead of pretending everything is SQL:
  MongoDB aggregation pipeline, Redis commands, Elasticsearch Query DSL,
  Cassandra CQL (no JOINs — reported, not invented).
Register more with register_language(dialect_id, fn).
"""
from __future__ import annotations
import json
from core.models import Schema
from core.query_builder import QuerySpec

_GENERATORS = {}


def register_language(dialect_id: str, fn=None):
    """Usable as register_language(id, fn) or as @register_language(id)."""
    if fn is None:
        def decorator(real_fn):
            _GENERATORS[dialect_id] = real_fn
            return real_fn
        return decorator
    _GENERATORS[dialect_id] = fn
    return fn


def registered_languages() -> dict:
    return dict(_GENERATORS)


def is_nosql(dialect_id: str) -> bool:
    return dialect_id in _GENERATORS


def generate(dialect_id: str, schema: Schema, spec: QuerySpec) -> str:
    fn = _GENERATORS.get(dialect_id)
    if fn is None:
        raise ValueError(f"No language generator registered for '{dialect_id}'. "
                         f"Available: {sorted(_GENERATORS)}")
    return fn(schema, spec)


def extract_runnable(dialect_id: str, text: str):
    """Turn generated NoSQL text into (adapter_sql, params) for execution.

    MongoDB: the JSON pipeline inside ``aggregate([...])`` -> params=list.
    Elasticsearch: the JSON body after the ``GET .../_search`` line -> params=dict.
    Redis: the first non-comment command line -> (command, ()).
    Cassandra: the CQL statement up to its ``;`` -> (sql, ()).
    Raises ValueError with an honest explanation when nothing runnable is
    found, so the UI never silently executes the wrong thing."""
    text = text or ""
    if dialect_id == "mongodb":
        start = text.find("[")
        end = text.rfind("]")
        if start < 0 or end <= start:
            raise ValueError("No JSON aggregation pipeline found. Paste only the "
                             "JSON stages, e.g. [{\"$match\": {...}}].")
        try:
            stages = json.loads(text[start:end + 1])
        except Exception as e:
            raise ValueError(f"Pipeline is not valid JSON: {e}") from e
        if not isinstance(stages, list):
            raise ValueError("Pipeline must be a JSON list of stages.")
        # Carry the target collection (from db.getCollection("…")) so the
        # adapter executes on the right collection even when several exist.
        import re as _re
        m = _re.search(r'getCollection\(["\']([^"\']+)["\']\)', text)
        hint = f"// collection: {m.group(1)}\n" if m else ""
        return hint + json.dumps(stages), stages
    if dialect_id == "elasticsearch":
        start = text.find("{")
        if start < 0:
            raise ValueError("No JSON Query DSL body found.")
        try:
            body = json.loads(text[start:])
        except Exception as e:
            raise ValueError(f"Elasticsearch body is not valid JSON: {e}") from e
        return json.dumps(body), body
    if dialect_id == "redis":
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                return line, ()
        raise ValueError("No Redis command found.")
    if dialect_id == "cassandra":
        head = text.split(";", 1)[0]
        stmt = flat = " ".join(l.split("--", 1)[0] for l in head.splitlines()).strip()
        if not stmt:
            raise ValueError("No CQL statement found.")
        return stmt + ";", ()
    raise ValueError(f"'{dialect_id}' is not a NoSQL dialect handled by extract_runnable().")


def _reject_subqueries(spec: QuerySpec, label: str):
    """Subqueries/derived tables are SQL concepts (§3); NoSQL generators
    refuse them explicitly instead of silently dropping the nesting."""
    if getattr(spec, "from_subquery", None) is not None:
        raise ValueError(f"Derived tables (FROM (SELECT …)) are not supported by the "
                         f"{label} generator — nest the query in SQL instead.")
    for w in spec.where or []:
        if getattr(w, "subquery", None) is not None:
            raise ValueError(f"IN-subqueries are not supported by the {label} generator — "
                             "express the filter natively (e.g. a $match/$lookup stage).")


def _mongo_coll(table: str) -> str:
    """Adapter table names are ``<db>.<collection>``; a $lookup ``from``
    must be the bare collection name (verified live against MongoDB 7 —
    ``"dbu_live.orders"`` looks up a non-existent dotted collection)."""
    table = table or ""
    return table.split(".", 1)[1] if "." in table else table


def _mongo_alias(table: str) -> str:
    """Field-safe $lookup ``as`` name (dots are path separators in Mongo)."""
    import re as _re
    return _re.sub(r"[^A-Za-z0-9_]+", "_", table or "") or "joined"


def _join_alias_map(spec: QuerySpec) -> dict:
    """traversal to_table -> $lookup ``as`` alias."""
    out = {}
    for j in spec.joins or []:
        out[j.to_table or j.relationship.to_table] = _mongo_alias(
            j.to_table or j.relationship.to_table)
    return out


def _project(spec: QuerySpec, alias_map: dict | None = None) -> dict:
    alias_map = alias_map or _join_alias_map(spec)
    proj = {"_id": 0}
    for s in spec.selects:
        key = s.alias or s.column
        # Columns from a joined collection live under its $lookup alias.
        src = f"${alias_map[s.table]}.{s.column}" if s.table in alias_map else f"${s.column}"
        proj[key] = src
    return proj


@register_language("mongodb")
def _mongo(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "MongoDB")
    stages = []
    alias_map = _join_alias_map(spec)
    # $lookup for each join FIRST (so $match/$project can use joined paths).
    # Direction follows traversal order: JoinSpec.from_table is the side we
    # start from, so local/foreign swap when traversal reverses the FK.
    for j in spec.joins:
        r = j.relationship
        to_table = j.to_table or r.to_table
        if j.from_table and j.from_table == r.to_table and to_table == r.from_table:
            local_field, foreign_field = r.to_column, r.from_column
        else:
            local_field, foreign_field = r.from_column, r.to_column
        stages.append({"$lookup": {"from": _mongo_coll(to_table),
                                   "localField": local_field,
                                   "foreignField": foreign_field,
                                   "as": alias_map[to_table]}})
    if spec.where:
        match = {}
        for w in spec.where:
            field = f"{alias_map[w.table]}.{w.column}" if w.table in alias_map else w.column
            opmap = {"=": "$eq", "<>": "$ne", "<": "$lt", "<=": "$lte", ">": "$gt", ">=": "$gte",
                     "LIKE": "$regex", "IN": "$in"}
            if w.operator.upper() in ("IS NULL", "IS NOT NULL"):
                match[field] = None if w.operator.upper() == "IS NULL" else {"$ne": None}
            else:
                match[field] = {opmap.get(w.operator, "$eq"): w.value}
        stages.append({"$match": match})
    proj = _project(spec, alias_map)
    if spec.group_by:
        gid = {c: f"${c}" for _t, c in spec.group_by}
        stages.append({"$group": {"_id": gid}})
        # after grouping only the group keys (and aggregates over them) survive
        stages.append({"$project": {k: (f"$_id.{k}" if k in gid else v)
                                    for k, v in proj.items()}})
    elif spec.distinct:
        keys = [k for k in proj if k != "_id"]
        stages.append({"$group": {"_id": {k: proj[k] for k in keys}}})
        stages.append({"$project": {**{"_id": 0},
                                    **{k: f"$_id.{k}" for k in keys}}})
    else:
        stages.append({"$project": proj})
    if spec.order_by:
        stages.append({"$sort": {o.column: (-1 if o.direction.upper() == "DESC" else 1)
                                 for o in spec.order_by}})
    if spec.limit:
        stages.append({"$limit": spec.limit})
    coll = spec.from_table or "<collection>"
    return (f"// MongoDB aggregation pipeline on: {coll}\n"
            f"db.getCollection(\"{coll}\").aggregate([\n"
            + ",\n".join("  " + json.dumps(s) for s in stages) + "\n])")


@register_language("redis")
def _redis(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "Redis")
    lines = ["# Redis: browse keys, then read values by type (no SQL joins exist in Redis)"]
    pat = "*"
    for w in spec.where:
        if w.column == "key" and w.operator == "LIKE":
            pat = str(w.value)
    lines.append(f"SCAN 0 MATCH {pat} COUNT 1000")
    lines.append("TYPE <key>        # -> string | hash | set | list | zset | stream")
    lines.append("GET <key>         # string keys")
    lines.append("HGETALL <key>     # hash keys")
    lines.append("SMEMBERS <key>    # set keys")
    lines.append("LRANGE <key> 0 -1 # list keys")
    if spec.selects:
        lines.append("# Selected fields map to the Data Explorer columns: "
                     + ", ".join(s.column for s in spec.selects))
    return "\n".join(lines)


@register_language("elasticsearch")
def _elastic(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "Elasticsearch")
    must = []
    for w in spec.where:
        if w.operator == "=":
            must.append({"term": {w.column: {"value": w.value}}})
        elif w.operator in ("<", "<=", ">", ">="):
            _es_op = {"<": "lt", "<=": "lte", ">": "gt", ">=": "gte"}[w.operator]
            must.append({"range": {w.column: {_es_op: w.value}}})
        elif w.operator.upper() == "IN":
            must.append({"terms": {w.column: w.value if isinstance(w.value, list) else [w.value]}})
        elif w.operator.upper() == "LIKE":
            must.append({"wildcard": {w.column: {"value": w.value}}})
        else:
            must.append({"term": {w.column: {"value": w.value}}})
    body = {"query": {"bool": {"must": must}} if must else {"match_all": {}}}
    if spec.selects:
        body["_source"] = [s.column for s in spec.selects]
    if spec.order_by:
        body["sort"] = [{o.column: o.direction.lower()} for o in spec.order_by]
    if spec.limit:
        body["size"] = spec.limit
    agg_fields = [s for s in spec.selects if s.aggregate]
    if agg_fields:
        aggs = {}
        for s in agg_fields:
            aggs[f"{s.aggregate.lower()}_{s.column}"] = {
                s.aggregate.lower(): {"field": s.column}}
        body["aggs"] = aggs
    idx = spec.from_table or "<index>"
    return (f"// Elasticsearch Query DSL for index: {idx}\n"
            f"GET {idx}/_search\n" + json.dumps(body, indent=2))


@register_language("cassandra")
def _cql(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "Cassandra")
    if spec.joins:
        raise ValueError("Cassandra CQL has no JOINs. Query one table at a time "
                         "(remove columns from other tables) — DBUniverse will not invent a join.")
    cols = []
    for s in spec.selects:
        expr = s.column
        if s.aggregate:
            expr = f"{s.aggregate}({s.column})"
        if s.alias:
            expr += f" AS {s.alias}"
        cols.append(expr)
    sql = f"SELECT {', '.join(cols) or '*'} FROM {spec.from_table or '<keyspace.table>'}"
    if spec.where:
        conds = []
        for w in spec.where:
            if w.operator.upper() in ("IS NULL", "IS NOT NULL"):
                continue  # CQL: no IS NULL predicates on columns
            val = w.value
            lit = f"'{str(val).replace(chr(39), chr(39)*2)}'" if isinstance(val, str) else repr(val)
            conds.append(f"{w.column} {w.operator} {lit}")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
    if spec.limit:
        sql += f" LIMIT {spec.limit}"
    return sql + ";  -- Cassandra CQL"
