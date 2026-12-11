"""Refuse to start a module whose database is not the one that already holds its data.

Each module creates missing tables at startup. Pointed at a wrong or new database, it would quietly start
on an empty one: the data would still be in the old database, but the app would show none of it and new
rows would go to the wrong place. So before any module starts:

* SQLite: the path must be absolute and the file must already exist (it is never created here);
* any database: at least one of the module's tables must already exist.

``OFFICE_ALLOW_EMPTY_DB=tickets,contacts`` (or ``all``) lets the listed modules start on an empty database,
which is only right for a brand-new installation.

Nothing here writes: it only looks up table names.
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from office.modules import LoadedModule


class DataGuardError(RuntimeError):
    pass


def _allowed_empty() -> set[str]:
    raw = (os.environ.get("OFFICE_ALLOW_EMPTY_DB") or "").strip()
    return {part.strip() for part in raw.split(",") if part.strip()}


def safe_url(url) -> str:
    return make_url(str(url)).render_as_string(hide_password=True)


def sqlite_path(url) -> Path | None:
    parsed = make_url(str(url))
    if not parsed.drivername.startswith("sqlite"):
        return None
    return Path(parsed.database or "")


async def table_names(module: LoadedModule) -> list[str]:
    async with module.engine.connect() as conn:
        return await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())


def own_tables(module: LoadedModule) -> set[str]:
    return {table.name for table in module.metadata.tables.values()}


async def check(module: LoadedModule) -> list[str]:
    """Return the module's tables found in its database; raise DataGuardError when it must not start."""
    url = module.engine.url
    allowed = _allowed_empty()
    may_be_empty = module.name in allowed or "all" in allowed

    path = sqlite_path(url)
    if path is not None:
        if not path.is_absolute() or str(path) in {"", ":memory:"}:
            raise DataGuardError(f"{module.name}: SQLite path must be absolute, got {safe_url(url)}")
        if not path.is_file():
            if may_be_empty:
                return []
            raise DataGuardError(
                f"{module.name}: database file {path} does not exist; refusing to create a new empty one "
                f"(check the volume mount, or set OFFICE_ALLOW_EMPTY_DB={module.name} for a new installation)"
            )

    found = sorted(own_tables(module) & set(await table_names(module)))
    if not found and not may_be_empty:
        raise DataGuardError(
            f"{module.name}: none of its tables exist in {safe_url(url)}; refusing to start on an empty database "
            f"(check the URL, or set OFFICE_ALLOW_EMPTY_DB={module.name} for a new installation)"
        )
    return found
