"""Cross-process locks. PostgreSQL advisory locks; a no-op on SQLite (tests, demo)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import text
from sqlalchemy.engine import Engine

POLL_LOCK = 734_101
WORKER_LOCK = 734_102


@contextmanager
def advisory_lock(engine: Engine, key: int) -> Iterator[bool]:
    """Try to take a session-level advisory lock; yields False if another process holds it."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    conn = engine.connect()
    try:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar())
        conn.commit()
        try:
            yield got
        finally:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                conn.commit()
    finally:
        conn.close()
