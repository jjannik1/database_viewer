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
from core.function_catalog import get_function, validate_function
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


def _mongo_expr(fn_key, path: str, extra_args=()):
    """Mongo expression for a scalar function on field `path` (no leading $):
    UPPER -> {"$toUpper": "$name"}, ROUND(x,2) -> {"$round": ["$x", 2]},
    COALESCE(x, 'n/a') -> {"$ifNull": ["$x", "n/a"]}, etc."""
    spec = get_function(fn_key, "mongodb")
    op = (spec.mongo_op if spec and spec.mongo_op else str(fn_key))
    field_ref = "$" + path
    extras = list(extra_args or ())
    if op in ("$trim", "$ltrim", "$rtrim"):
        return {op: {"input": field_ref}}
    if op in ("$concat",):
        return {op: [field_ref, *[str(a) for a in extras]]}
    if op in ("$pow", "$mod", "$ifNull", "$substrCP", "$replaceOne"):
        return {op: [field_ref, *extras]}
    if op == "$round" and extras:
        return {op: [field_ref, extras[0]]}
    return {op: field_ref}


def _check_builder_functions(dialect: str, spec: QuerySpec, label: str):
    """Raise ValueError with the catalogue's error text when a builder
    function/aggregate use is invalid for this language — never silently
    drop the function from the generated output."""
    for s in spec.selects or []:
        if getattr(s, "aggregate", ""):
            errs = [i for i in validate_function(dialect, s.aggregate, "select", 1)
                    if i.severity == "error"]
            if errs:
                raise ValueError(f"{label}: {errs[0].message} {errs[0].suggestion}".strip())
        if getattr(s, "function", ""):
            fn_spec = get_function(s.function, dialect)
            is_agg = bool(fn_spec and fn_spec.aggregate)
            errs = [i for i in validate_function(
                        dialect, s.function, "select" if not is_agg else "select",
                        1 + len(getattr(s, "function_args", []) or []),
                        check_builder=not is_agg)
                    if i.severity == "error"]
            if errs:
                raise ValueError(f"{label}: {errs[0].message} {errs[0].suggestion}".strip())
    for w in spec.where or []:
        if getattr(w, "function", ""):
            errs = [i for i in validate_function(
                        dialect, w.function, "where",
                        1 + len(getattr(w, "function_args", []) or []),
                        check_builder=True)
                    if i.severity == "error"]
            if errs:
                raise ValueError(f"{label}: {errs[0].message} {errs[0].suggestion}".strip())


def _project(spec: QuerySpec, alias_map: dict | None = None) -> dict:
    alias_map = alias_map or _join_alias_map(spec)
    proj = {"_id": 0}
    for s in spec.selects:
        key = s.alias or s.column
        # Columns from a joined collection live under its $lookup alias.
        path = f"{alias_map[s.table]}.{s.column}" if s.table in alias_map else s.column
        if getattr(s, "function", ""):
            fn_spec = get_function(s.function, "mongodb")
            if fn_spec is not None and fn_spec.aggregate:
                proj[key] = f"${path}"  # accumulator handled by $group path; kept simple
            else:
                proj[key] = _mongo_expr(s.function, path,
                                        getattr(s, "function_args", []) or [])
        else:
            proj[key] = f"${path}"
    return proj


@register_language("mongodb")
def _mongo(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "MongoDB")
    _check_builder_functions("mongodb", spec, "MongoDB")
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
        fn_clauses = []
        for w in spec.where:
            field = f"{alias_map[w.table]}.{w.column}" if w.table in alias_map else w.column
            if getattr(w, "function", ""):
                fn_clauses.append((w, field))
                continue
            opmap = {"=": "$eq", "<>": "$ne", "<": "$lt", "<=": "$lte", ">": "$gt", ">=": "$gte",
                     "LIKE": "$regex", "IN": "$in"}
            if w.operator.upper() in ("IS NULL", "IS NOT NULL"):
                match[field] = None if w.operator.upper() == "IS NULL" else {"$ne": None}
            else:
                match[field] = {opmap.get(w.operator, "$eq"): w.value}
        if match:
            stages.append({"$match": match})
        # Function conditions need $expr (they compare a computed expression,
        # not a stored field): WHERE UPPER(name)='ADA' ->
        # {"$expr": {"$eq": [{"$toUpper": "$name"}, "ADA"]}}
        _opmap = {"=": "$eq", "<>": "$ne", "<": "$lt", "<=": "$lte", ">": "$gt", ">=": "$gte"}
        for w, field in fn_clauses:
            expr = _mongo_expr(w.function, field, getattr(w, "function_args", []) or [])
            op = w.operator.upper()
            if op == "IS NULL":
                cond = {"$eq": [expr, None]}
            elif op == "IS NOT NULL":
                cond = {"$ne": [expr, None]}
            elif op == "LIKE":
                cond = {"$regexMatch": {"input": expr, "regex": str(w.value)}}
            elif op == "IN":
                vals = w.value if isinstance(w.value, (list, tuple)) else [w.value]
                cond = {"$in": [expr, list(vals)]}
            elif op == "BETWEEN":
                lo, hi = (list(w.value) + ["", ""])[:2] if isinstance(w.value, (list, tuple)) else (w.value, w.value)
                cond = {"$and": [{"$gte": [expr, lo]}, {"$lte": [expr, hi]}]}
            else:
                cond = {_opmap.get(w.operator, "$eq"): [expr, w.value]}
            stages.append({"$match": {"$expr": cond}})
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
    _check_builder_functions("redis", spec, "Redis")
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
    _check_builder_functions("elasticsearch", spec, "Elasticsearch")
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
    def _es_agg_name(s) -> str:
        raw = (s.aggregate or getattr(s, "function", "") or "").lower()
        fspec = get_function(raw, "elasticsearch")
        if fspec is not None:
            return (fspec.names.get("elasticsearch")
                    or ("value_count" if fspec.id == "count" else raw))
        return "value_count" if raw == "count" else raw

    agg_fields = [s for s in spec.selects if s.aggregate or (
        getattr(s, "function", "")
        and (lambda sp: sp is not None and sp.aggregate)(get_function(s.function, "elasticsearch")))]
    if agg_fields:
        aggs = {}
        for s in agg_fields:
            aname = _es_agg_name(s)
            aggs[f"{aname}_{s.column}"] = {aname: {"field": s.column}}
        body["aggs"] = aggs
    idx = spec.from_table or "<index>"
    return (f"// Elasticsearch Query DSL for index: {idx}\n"
            f"GET {idx}/_search\n" + json.dumps(body, indent=2))


def _cql_lit(v) -> str:
    return f"'{str(v).replace(chr(39), chr(39) * 2)}'" if isinstance(v, str) else repr(v)


@register_language("cassandra")
def _cql(schema: Schema, spec: QuerySpec) -> str:
    _reject_subqueries(spec, "Cassandra")
    _check_builder_functions("cassandra", spec, "Cassandra")
    if spec.joins:
        raise ValueError("Cassandra CQL has no JOINs. Query one table at a time "
                         "(remove columns from other tables) — DBUniverse will not invent a join.")
    cols = []
    for s in spec.selects:
        expr = s.column
        if s.aggregate:
            expr = f"{s.aggregate}({s.column})"
        if getattr(s, "function", ""):
            from core.function_catalog import render_function_expr as _rfe
            expr = _rfe(s.function, expr, "cassandra",
                        [_cql_lit(a) for a in (getattr(s, "function_args", []) or [])])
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
            lit = _cql_lit(val)
            col = w.column
            if getattr(w, "function", ""):
                from core.function_catalog import render_function_expr as _rfe
                col = _rfe(w.function, col, "cassandra",
                           [_cql_lit(a) for a in (getattr(w, "function_args", []) or [])])
            conds.append(f"{col} {w.operator} {lit}")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
    if spec.limit:
        sql += f" LIMIT {spec.limit}"
    return sql + ";  -- Cassandra CQL"
