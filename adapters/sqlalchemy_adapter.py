"""Generic SQLAlchemy adapter for server databases.

One real inspection implementation (sqlalchemy.inspect) serves PostgreSQL,
MySQL, MariaDB, SQL Server, Oracle, CockroachDB, Firebird, Snowflake,
ClickHouse and Hive. If the DBAPI driver is not installed, create_engine
raises a clear error naming the missing driver — connection failures are
never faked. DuckDB has its own native adapter (adapters.duckdb_adapter).
"""
from __future__ import annotations
import re
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError, column_filter_clause
from core.dialect_manager import quote_ident
from core.models import Column, ForeignKey, Index, Schema, Table


# adapter_id -> (display, default port, sqlalchemy driver prefix or None)
REMOTE_PROVIDERS = {
    "postgresql":  ("PostgreSQL",          5432,  "postgresql+psycopg2"),
    "mysql":       ("MySQL",               3306,  "mysql+pymysql"),
    "mariadb":     ("MariaDB",             3306,  "mysql+pymysql"),
    "sqlserver":   ("Microsoft SQL Server", 1433, "mssql+pyodbc"),
    "oracle":      ("Oracle",              1521,  "oracle+oracledb"),
    "cockroachdb": ("CockroachDB",         26257, "postgresql+psycopg2"),
    "firebird":    ("Firebird",            3050,  "firebirdsql"),
    "snowflake":   ("Snowflake",           443,   "snowflake"),
    "clickhouse":  ("ClickHouse",          9000,  "clickhouse+connect"),
    "hive":        ("Apache Hive",         10000, "hive"),
    "h2":          ("H2 (via JDBC bridge / H2 TCP)", 9090, "h2"),
    "hsqldb":      ("HSQLDB",              9001,  "hsqldb"),
}


_PLACEHOLDER_RE = re.compile(r"%s|\?|:\d+")


def _named_params(sql: str, params):
    """Convert DBAPI-style sequence placeholders (%s / ? / :1) from
    generate_parameterized() into SQLAlchemy text() named binds (:p0...).
    Dict params are passed through unchanged. Returns (sql, bind_dict)."""
    if not params:
        return sql, {}
    if isinstance(params, dict):
        return sql, dict(params)
    bind: dict = {}
    counter = [0]

    def repl(_m):
        name = f"p{counter[0]}"
        counter[0] += 1
        return f":{name}"

    sql2 = _PLACEHOLDER_RE.sub(repl, sql)
    for i, v in enumerate(params):
        bind[f"p{i}"] = v
    return sql2, bind


class SQLAlchemyAdapter(BaseAdapter):
    kind = "remote"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        from sqlalchemy import create_engine
        info = REMOTE_PROVIDERS[config.adapter_id]
        self.display_name = info[0]
        self.dialect = config.adapter_id if config.adapter_id in (
            "postgresql", "mysql", "mariadb", "sqlserver", "oracle", "cockroachdb") else \
            ("postgresql" if config.adapter_id == "cockroachdb" else "sqlite")
        if config.adapter_id == "cockroachdb":
            self.dialect = "cockroachdb"
        url = config.extra.get("url") or self._build_url(info[2])
        try:
            if config.extra.get("url"):
                url = config.extra["url"]
            else:
                url = self._build_url(info[2])
            self._engine = create_engine(url)
        except Exception as e:  # missing driver etc.
            raise AdapterError(
                f"Could not create connection for {info[0]}. The database driver "
                f"('{info[2]}') may not be installed. Details: {e}") from e
        self._schema_name = config.extra.get("schema") or config.database or None

    def _build_url(self, driver: str) -> str:
        from sqlalchemy.engine import URL
        c = self.config
        kwargs = dict(drivername=driver, username=c.username or None,
                      password=c.password or None, host=c.host, port=c.port or None,
                      database=c.database or None)
        if self.config.adapter_id == "sqlserver":
            kwargs["query"] = {"driver": c.extra.get("odbc_driver", "ODBC Driver 17 for SQL Server")}
        if self.config.adapter_id == "snowflake":
            kwargs = dict(drivername=driver, username=c.username or None,
                          password=c.password or None, host=c.host or None,
                          database=c.database or None,
                          query={"account": c.extra.get("account", "")})
        return URL.create(**kwargs).render_as_string(hide_password=False)

    def close(self) -> None:
        try:
            self._engine.dispose()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        from sqlalchemy import inspect as sa_inspect
        schema = Schema(database_name=self.config.database or self.config.host,
                        dialect=self.dialect, source=self.config.safe_label())
        # Fail fast with a REAL connection attempt
        try:
            insp = sa_inspect(self._engine)
            names = insp.get_table_names(schema=self._schema_name)
            view_names = []
            try:
                view_names = insp.get_view_names(schema=self._schema_name)
            except Exception:
                view_names = []
        except Exception as e:
            raise AdapterError(f"Connection/inspection failed for {self.display_name}: {e}") from e

        def build(name, ttype):
            t = Table(name=name, table_type=ttype)
            for c in insp.get_columns(name, schema=self._schema_name):
                t.columns.append(Column(
                    name=c["name"], data_type=str(c["type"]),
                    nullable=bool(c.get("nullable", True)),
                    primary_key=name_pk.get(c["name"], False),
                    default=str(c["default"]) if c.get("default") is not None else None))
            for ix in insp.get_indexes(name, schema=self._schema_name) or []:
                t.indexes.append(Index(name=ix["name"] or "", columns=list(ix.get("column_names") or []),
                                       unique=bool(ix.get("unique"))))
            for uc in insp.get_unique_constraints(name, schema=self._schema_name) or []:
                for cn in uc.get("column_names") or []:
                    col = t.column(cn)
                    if col:
                        col.unique = True
            if ttype == "TABLE":
                for fk in insp.get_foreign_keys(name, schema=self._schema_name) or []:
                    t.foreign_keys.append(ForeignKey(
                        name=fk.get("name") or f"fk_{name}",
                        from_table=name, from_columns=list(fk.get("constrained_columns") or []),
                        to_table=fk.get("referred_table") or "",
                        to_columns=list(fk.get("referred_columns") or []),
                        on_delete=fk.get("options", {}).get("ondelete", "") if fk.get("options") else "",
                        on_update=fk.get("options", {}).get("onupdate", "") if fk.get("options") else ""))
            for col in t.columns:
                col.indexed = any(col.name in ix.columns for ix in t.indexes)
            return t

        for name in names:
            pk = (insp.get_pk_constraint(name, schema=self._schema_name) or {}).get("constrained_columns") or []
            name_pk = {c: True for c in pk}
            schema.tables.append(build(name, "TABLE"))
        for name in view_names:
            name_pk = {}
            schema.tables.append(build(name, "VIEW"))
        return schema

    def _limit_clause(self, page_size, offset, order_by=None):
        d = self.config.adapter_id
        if d == "sqlserver":
            ob = f"ORDER BY {order_by}" if order_by else "ORDER BY (SELECT NULL)"
            return f"{ob} OFFSET {offset} ROWS FETCH NEXT {page_size} ROWS ONLY", order_by is not None
        if d == "oracle":
            return f"OFFSET {offset} ROWS FETCH NEXT {page_size} ROWS ONLY", False
        return f"LIMIT {page_size} OFFSET {offset}", False

    supports_column_filter = True

    def fetch_page(self, table, page=1, page_size=100, order_by=None,
                   order_dir="ASC", search="", column_filter=None):
        from sqlalchemy import text
        d = self.dialect
        qt = quote_ident(table, d)
        offset = max(0, page - 1) * page_size
        with self._engine.connect() as conn:
            probe = conn.execute(text(f"SELECT * FROM {qt} LIMIT 0")) if \
                self.config.adapter_id not in ("sqlserver", "oracle") else \
                conn.execute(text(f"SELECT * FROM {qt} WHERE 1=0"))
            cols = list(probe.keys())
            conds: list[str] = []
            params: dict = {}
            if search and cols:
                parts = [f"CAST({quote_ident(c, d)} AS VARCHAR) LIKE :s" for c in cols]
                conds.append("(" + " OR ".join(parts) + ")")
                params["s"] = f"%{search}%"
            cf_sql, cf_params = column_filter_clause(
                column_filter, cols, lambda c: quote_ident(c, d), ":cf", named=True)
            if cf_sql:
                # column_filter_clause renders CAST AS VARCHAR in named mode
                conds.append(cf_sql)
                params.update(cf_params)
            where = (" WHERE " + " AND ".join(conds)) if conds else ""
            total = conn.execute(text(f"SELECT COUNT(*) FROM {qt}{where}"),
                                 params).scalar() or 0
            order_sql = ""
            if order_by and order_by in cols:
                order_sql = f" ORDER BY {quote_ident(order_by, d)} " + \
                            ("DESC" if order_dir.upper() == "DESC" else "ASC")
            limit_sql, _ = self._limit_clause(page_size, offset, order_by)
            if self.config.adapter_id == "sqlserver" and order_sql:
                sql = f"SELECT * FROM {qt}{where}{order_sql} OFFSET {offset} ROWS FETCH NEXT {page_size} ROWS ONLY"
            elif self.config.adapter_id in ("sqlserver", "oracle"):
                sql = f"SELECT * FROM {qt}{where}{limit_sql}"
            else:
                sql = f"SELECT * FROM {qt}{where}{order_sql}{limit_sql}"
            rows = [tuple(r) for r in conn.execute(text(sql), params).fetchall()]
            return cols, rows, int(total)

    def execute_query(self, sql, params=()):
        from sqlalchemy import text
        sql_text, bind = _named_params(sql, params)
        with self._engine.connect() as conn:
            result = conn.execute(text(sql_text), bind)
            if result.returns_rows:
                cols = list(result.keys())
                rows = [tuple(r) for r in result.fetchmany(10001)]
                return cols, rows
            conn.commit()
            return [], []
