"""Refuse to start a module whose database is not the one that already holds its data.

Each module creates missing tables at startup. Pointed at a wrong or new database, it would quietly start
on an empty one: the data would still be in the old database, but the app would show none of it and new
rows would go to the wrong place. So before any module starts:

* SQLite: the path must be absolute and the file must already exist (it is never created here);
* any database: at least one of the module's tables must already exist;
* file stores (STORAGE_SETTINGS): absolute paths inside the module's volume (DATA_DIR), so a wrong mount or a
  relative path cannot show an empty store while the files sit elsewhere;
* encrypted file stores (BLOB_STORES): when the store already holds encrypted files, BLOB_ENCRYPTION_KEY must be
  set, or those files could not be opened and new ones would be written unencrypted.

``OFFICE_ALLOW_EMPTY_DB=tickets,contacts`` (or ``all``) lets the listed modules start on an empty database,
which is only right for a brand-new installation.

Nothing here writes: it only looks up table names and reads directory listings and file headers.
"""

from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from backend_common.blob_crypto import HEADER, TAG, BlobKeyError, is_encrypted_file, load_key, open_plain
from office.modules import BLOB_STORES, STORAGE_SETTINGS, LoadedModule

# How many stored files to look at when deciding whether a store is encrypted: encryption applies to the whole
# store, so a few files are enough, and the check must stay fast on a store with many thousands of files.
_ENCRYPTION_SAMPLE = 200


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


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def storage_paths(module: LoadedModule) -> dict[str, Path]:
    """The module's file store directories that are configured (an empty optional setting is skipped)."""
    out: dict[str, Path] = {}
    for attr in STORAGE_SETTINGS.get(module.name, ()):
        value = str(getattr(module.settings, attr, "") or "").strip()
        if value:
            out[attr] = Path(value)
    return out


def iter_stored_blobs(root: Path):
    """Blob files of a backend_common.blob_store directory (``ab/cd/<64 hex>``), without creating anything."""
    if not root.is_dir():
        return
    for first in root.iterdir():
        if not first.is_dir() or len(first.name) != 2:
            continue
        for second in first.iterdir():
            if not second.is_dir():
                continue
            for path in second.iterdir():
                if path.is_file() and len(path.name) == 64:
                    yield path


def encrypted_blob_sample(root: Path, limit: int = _ENCRYPTION_SAMPLE) -> Path | None:
    """An encrypted, non-empty stored file (so that opening it proves the key), or None."""
    for index, path in enumerate(iter_stored_blobs(root)):
        if index >= limit:
            return None
        if path.stat().st_size > HEADER + TAG and is_encrypted_file(path):
            return path
    return None


def check_storage(module: LoadedModule) -> None:
    for attr, path in storage_paths(module).items():
        if not path.is_absolute():
            raise DataGuardError(
                f"{module.name}: {attr} must be an absolute path, got {str(path)!r}; set it under {module.data_dir or 'the module volume'}"
            )
        if module.data_dir and not _inside(path, Path(module.data_dir)):
            raise DataGuardError(
                f"{module.name}: {attr} = {path} is outside the module volume {module.data_dir}; its files would not be found"
            )
    attr = BLOB_STORES.get(module.name)
    if not attr:
        return
    try:
        key = load_key()
    except BlobKeyError as exc:
        raise DataGuardError(f"{module.name}: {exc}") from exc
    sample = encrypted_blob_sample(Path(str(getattr(module.settings, attr))))
    if sample is None:
        return
    if key is None:
        raise DataGuardError(
            f"{module.name}: the file store holds encrypted files (for example {sample.name}) but "
            f"BLOB_ENCRYPTION_KEY is not set; set it (without a module prefix) to the key the service used before"
        )
    # A wrong key would leave the old files unreadable and encrypt new ones with it: refuse instead.
    try:
        with open_plain(sample, key) as fh:
            fh.read(1)
    except Exception as exc:  # noqa: BLE001 — any failure means this key does not open the store
        raise DataGuardError(
            f"{module.name}: BLOB_ENCRYPTION_KEY does not open the stored file {sample.name} "
            f"({exc.__class__.__name__}); it is not the key these files were encrypted with"
        ) from exc


async def check(module: LoadedModule) -> list[str]:
    """Return the module's tables found in its database; raise DataGuardError when it must not start."""
    check_storage(module)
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
