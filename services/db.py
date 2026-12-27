"""Database access layer.

Prefers psycopg (used in production on Render). Falls back to the pure-Python
pg8000 driver when psycopg's native libpq is unavailable (e.g. local machines
where an OS policy blocks the native wrapper). The execute() interface, %s
parameter style, and dict-row results are identical for both drivers.
"""
from contextlib import contextmanager
from config import settings

_conn = None
_driver = None
_in_tx = False


def _connect():
    global _driver
    url = settings.DATABASE_URL
    try:
        import psycopg
        from psycopg.rows import dict_row
        _driver = "psycopg"
        return psycopg.connect(url, row_factory=dict_row)
    except Exception:
        import ssl
        from urllib.parse import urlparse, unquote
        import pg8000.dbapi
        u = urlparse(url)
        _driver = "pg8000"
        return pg8000.dbapi.connect(
            user=unquote(u.username or ""),
            password=unquote(u.password or ""),
            host=u.hostname,
            port=u.port or 5432,
            database=(u.path.lstrip("/") or "neondb"),
            ssl_context=ssl.create_default_context(),
        )


def get_conn():
    global _conn
    if _conn is None or getattr(_conn, "closed", False):
        _conn = _connect()
    return _conn


def execute(sql, params=None, fetch=False):
    conn = get_conn()
    try:
        cur = conn.cursor()
        try:
            if params is None:
                cur.execute(sql)
            else:
                cur.execute(sql, params)
            if fetch:
                rows = cur.fetchall()
                if _driver == "psycopg":
                    return rows  # already dict rows via row_factory
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, r)) for r in rows]
            if not _in_tx:
                conn.commit()
            return None
        finally:
            cur.close()
    except Exception:
        if not _in_tx:
            conn.rollback()
        raise


@contextmanager
def transaction():
    """Run several execute() calls atomically. Within the block, execute() does
    not auto-commit; the whole block commits on success or rolls back on error."""
    global _in_tx
    conn = get_conn()
    _in_tx = True
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _in_tx = False


def initialize_db(sheet_headers: dict):
    rows = execute(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'",
        fetch=True,
    )
    existing = {}
    for row in rows:
        existing.setdefault(row["table_name"], set()).add(row["column_name"])
    for table, cols in sheet_headers.items():
        col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
        pk = cols[0]
        execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs}, PRIMARY KEY ("{pk}"))')
        table_cols = existing.get(table, set())
        for col in cols[1:]:
            if col not in table_cols:
                execute(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{col}" TEXT')
    print("PostgreSQL tables initialized")
