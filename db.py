"""
One shared pool of Postgres connections for the whole app (Kateryna
2026-12-07: "the app hangs a little").

Before this every `with _get_conn() as conn:` opened a brand-new SSL
connection to the database -- a page like ניהול משרד makes a few API calls,
each touching the database several times, so it paid that handshake again
and again. psycopg2's own `with conn:` only commits; it never closed the
connection either, so they piled up until garbage collection.

get_conn() keeps the same `with ... as conn:` shape: inside, `conn` is a
real psycopg2 connection. On leaving the block the transaction is
committed (or rolled back on an error) and the connection goes back to the
pool instead of being thrown away.
"""
import os
import threading
import time

import psycopg2
from psycopg2 import pool as _pg_pool

_MAX = int(os.environ.get("DB_POOL_MAX", "12"))
_IDLE_CHECK_S = 30  # a connection unused for this long is pinged before use

_lock = threading.Lock()
_pool = None
_last_used = {}  # id(conn) -> time it went back to the pool


def _url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is not set")
    # Render sometimes gives postgres://, which older psycopg2 rejects.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def _get_pool():
    global _pool
    if _pool is None:
        with _lock:
            if _pool is None:
                _pool = _pg_pool.ThreadedConnectionPool(1, _MAX, _url())
    return _pool


def _alive(conn) -> bool:
    if conn.closed:
        return False
    if time.monotonic() - _last_used.get(id(conn), 0) < _IDLE_CHECK_S:
        return True
    # Idle for a while: the server may have dropped it -- ping it.
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return True
    except Exception:  # noqa: BLE001
        return False


class _Conn:
    """`with get_conn() as conn:` -- a pooled connection for the block."""

    def __init__(self):
        self.conn = None
        self.pooled = False

    def __enter__(self):
        p = _get_pool()
        for _ in range(3):
            try:
                conn = p.getconn()
            except _pg_pool.PoolError:
                break  # every pooled connection is busy -- use a one-off below
            if _alive(conn):
                self.conn, self.pooled = conn, True
                return conn
            p.putconn(conn, close=True)
        self.conn = psycopg2.connect(_url())
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        conn = self.conn
        broken = False
        try:
            if exc_type is None:
                conn.commit()
            else:
                conn.rollback()
        except Exception:  # noqa: BLE001
            broken = True
            if exc_type is None:
                raise
        finally:
            if not self.pooled:
                conn.close()
            else:
                broken = broken or conn.closed or isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
                if not broken:
                    _last_used[id(conn)] = time.monotonic()
                else:
                    _last_used.pop(id(conn), None)
                _get_pool().putconn(conn, close=broken)
        return False


def get_conn():
    return _Conn()
