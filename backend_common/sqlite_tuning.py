"""Faster file-backed SQLite without weakening durability.

WAL lets reads run while a write is in progress (the default rollback journal blocks them), and ``busy_timeout``
makes a writer wait for the lock instead of failing with "database is locked". ``synchronous`` stays at the
SQLite default (FULL), so a committed transaction survives a power loss. The database then lives in three files
(``.db``, ``.db-wal``, ``.db-shm``): copy the whole data folder for backups, never the ``.db`` file alone.
"""

from __future__ import annotations

import os

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


def tune_sqlite(engine: AsyncEngine) -> None:
    url = engine.url
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:" or "mode=memory" in str(url):
        return
    if os.environ.get("SQLITE_WAL_DISABLED", "").strip() in {"1", "true", "yes"}:
        return

    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_conn, _record) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=10000")
        finally:
            cursor.close()
