"""Microsoft Access (.mdb/.accdb) adapter via ODBC (Windows Access driver).

On systems without the Access ODBC driver this raises a clear, honest error
explaining that the format cannot be opened directly here — DBUniverse never
pretends an unsupported file opened successfully.
"""
from __future__ import annotations
from adapters.base import BaseAdapter, ConnectionConfig, AdapterError
from core.models import Column, Schema, Table


class AccessAdapter(BaseAdapter):
    adapter_id = "access"
    display_name = "Microsoft Access (.mdb/.accdb)"
    dialect = "sqlserver"
    kind = "file"

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        try:
            import pyodbc
        except ImportError as e:
            raise AdapterError("Access support requires the 'pyodbc' package "
                               "(pip install pyodbc) and the Microsoft Access ODBC driver.") from e
        driver = config.extra.get("odbc_driver", "Microsoft Access Driver (*.mdb, *.accdb)")
        conn_str = f"DRIVER={{{driver}}};DBQ={config.path};ReadOnly=1"
        try:
            self._conn = pyodbc.connect(conn_str, timeout=5)
        except Exception as e:
            raise AdapterError(
                f"Could not open Access database '{config.path}'. The ODBC driver "
                f"'{driver}' may not be installed on this system. Details: {e}") from e

    @classmethod
    def matches_file(cls, head: bytes, path: str) -> bool:
        return (len(head) > 20 and head[4:20] in (b"Standard Jet DB", b"\x00\x00\x00\x00ACE\x00\x00")
                or path.lower().endswith((".mdb", ".accdb")))

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def inspect_schema(self) -> Schema:
        schema = Schema(database_name=self.config.path, dialect="sqlserver", source=self.config.path)
        cur = self._conn.cursor()
        table_rows = cur.tables(tableType="TABLE")
        for r in table_rows:
            t = Table(name=r.table_name)
            pk = {c.column_name for c in cur.primaryKeys(r.table_name)}
            for c in cur.columns(r.table_name):
                t.columns.append(Column(name=c.column_name, data_type=str(c.type_name),
                                        nullable=bool(c.nullable), primary_key=c.column_name in pk))
            schema.tables.append(t)
        return schema

    def fetch_page(self, table, page=1, page_size=100, order_by=None, order_dir="ASC",
                   search="", column_filter=None):  # column_filter unsupported (ODBC/Jet)
        cur = self._conn.cursor()
        total = cur.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        sql = f'SELECT * FROM "{table}"'
        if order_by:
            sql += f' ORDER BY "{order_by}"'
        offset = max(0, page-1) * page_size
        # Access/Jet has no OFFSET; page in Python after fetch (documented limitation).
        rows_all = cur.execute(sql).fetchall()
        cols = [d[0] for d in cur.description]
        return cols, [tuple(r) for r in rows_all[offset:offset+page_size]], int(total)

    def execute_query(self, sql, params=()):
        cur = self._conn.cursor()
        cur.execute(sql, params)
        if cur.description is None:
            return [], []
        return [d[0] for d in cur.description], [tuple(r) for r in cur.fetchmany(10001)]
