"""Database access layer.

Prefers psycopg (used in production on Render). Falls back to the pure-Python
pg8000 driver when psycopg's native libpq is unavailable (e.g. local machines
where an OS policy blocks the native wrapper). The execute() interface, %s
parameter style, and dict-row results are identical for both drivers.
"""
from contextlib import contextmanager
import threading
from config import settings

# Per-thread connection + transaction state. A single shared connection is NOT
# thread-safe (neither psycopg nor pg8000 is), and this app runs sync routes in a
# threadpool and fires background audit-log threads, so a shared connection gets
# its protocol stream corrupted when two threads use it at once. Each thread gets
# its own connection and its own in-transaction flag.
_state = threading.local()
_driver = None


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
    conn = getattr(_state, "conn", None)
    if conn is None or getattr(conn, "closed", False):
        conn = _connect()
        _state.conn = conn
        # Local testing only: pin the session to a throwaway schema so the app can
        # run against the new ID-joined tables without touching production `public`.
        # Unset in production -> no-op (stays on the default search_path).
        import os
        _schema = os.environ.get("APP_SCHEMA", "").strip()
        if _schema:
            cur = conn.cursor()
            cur.execute(f"SET search_path TO {_schema}, public")
            cur.close()
            conn.commit()
    return conn


def execute(sql, params=None, fetch=False):
    conn = get_conn()
    in_tx = getattr(_state, "in_tx", False)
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
            if not in_tx:
                conn.commit()
            return None
        finally:
            cur.close()
    except Exception:
        if not in_tx:
            conn.rollback()
        raise


@contextmanager
def transaction():
    """Run several execute() calls atomically. Within the block, execute() does
    not auto-commit; the whole block commits on success or rolls back on error.
    The in-transaction flag is per-thread, so a background thread's writes never
    disturb another thread's transaction."""
    conn = get_conn()
    _state.in_tx = True
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _state.in_tx = False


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
