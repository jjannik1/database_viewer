"""SQL helpers: formatting (via SQLGlot when available), destructive checks."""
from __future__ import annotations
import re

DESTRUCTIVE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|REPLACE|GRANT|REVOKE|COPY|VACUUM|REINDEX)\b",
    re.IGNORECASE)
WRITE_KEYWORDS = ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "CREATE", "REPLACE")

SQL_KEYWORDS = [
    "SELECT", "FROM", "WHERE", "JOIN", "LEFT JOIN", "RIGHT JOIN", "INNER JOIN",
    "FULL OUTER JOIN", "CROSS JOIN", "ON", "GROUP BY", "ORDER BY", "HAVING",
    "LIMIT", "OFFSET", "DISTINCT", "AS", "AND", "OR", "NOT", "NULL", "IN",
    "LIKE", "BETWEEN", "EXISTS", "CASE", "WHEN", "THEN", "ELSE", "END",
    "UNION", "UNION ALL", "INTERSECT", "EXCEPT", "ASC", "DESC",
    "COUNT", "SUM", "AVG", "MIN", "MAX", "COALESCE", "CAST",
]


def is_destructive(sql: str) -> bool:
    """True if the statement mutates data/schema (used to gate execution)."""
    cleaned = re.sub(r"(--[^\n]*|/\*.*?\*/)", " ", sql, flags=re.S)
    first = cleaned.strip().split(None, 1)[0].upper() if cleaned.strip() else ""
    return first in WRITE_KEYWORDS or bool(DESTRUCTIVE.search(cleaned))


def strip_statement_terminator(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def ensure_single_statement(sql: str) -> str:
    """Reject multi-statement input so execution is predictable & safe."""
    body = strip_statement_terminator(re.sub(r"(--[^\n]*|/\*.*?\*/)", " ", sql, flags=re.S))
    # crude but effective for the editor: a ';' followed by non-empty text
    if re.search(r";\s*\S", body):
        raise ValueError("Only a single SQL statement may be executed at a time.")
    return sql.strip()


def format_sql(sql: str, dialect: str = "sqlite") -> str:
    """Format with SQLGlot for the target dialect; fall back to the input."""
    try:
        import sqlglot
        from core.dialect_manager import sqlglot_name
        parsed = sqlglot.parse_one(sql, read=sqlglot_name(dialect))
        if parsed is None:
            return sql
        return parsed.sql(dialect=sqlglot_name(dialect), pretty=True)
    except Exception:
        return sql.strip()


def literal(value) -> str:
    """Render a Python value as a safely-escaped SQL literal (for display SQL)."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"
