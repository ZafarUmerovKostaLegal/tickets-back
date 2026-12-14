"""Show, without changing anything, which database each office module would use and what it holds.

    docker compose run --rm --no-deps office python -m office.check
    docker compose exec office python -m office.check

Prints each module's database (password hidden), the data-guard verdict and the row count of each of its
tables. Only SELECT count(*) is run, inside a read-only transaction on PostgreSQL. Run it before switching to
office: the counts must match the old services' databases.
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import func, select, text

from backend_common.blob_crypto import load_key
from office import guard
from office.modules import BLOB_STORES, OfficeConfigError, check_no_global_per_module_vars, enabled_modules, load


def _report_storage(module) -> None:
    for attr, path in guard.storage_paths(module).items():
        if path.is_dir():
            files = sum(len(names) for _, _, names in os.walk(path))
            print(f"  {attr}: {path} ({files} files)")
        else:
            print(f"  {attr}: {path} (does not exist yet)")
    attr = BLOB_STORES.get(module.name)
    if attr:
        encrypted = guard.encrypted_blob_sample(guard.storage_paths(module)[attr]) is not None
        print(f"  BLOB_ENCRYPTION_KEY {'set' if load_key() else 'NOT set'}; encrypted files found: {'yes' if encrypted else 'no'}")


async def _report(module) -> bool:
    print(f"[{module.name}] port {module.port}  {guard.safe_url(module.engine.url)}")
    try:
        found = await guard.check(module)
    except guard.DataGuardError as exc:
        print(f"  REFUSED: {exc}")
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"  ERROR: {exc!r}")
        return False
    _report_storage(module)
    if not found:
        print("  allowed to start on an empty database (OFFICE_ALLOW_EMPTY_DB)")
        return True
    tables = {table.name: table for table in module.metadata.tables.values()}
    async with module.engine.connect() as conn:
        if module.engine.dialect.name == "postgresql":
            await conn.execute(text("SET TRANSACTION READ ONLY"))
        for table in found:
            count = (await conn.execute(select(func.count()).select_from(tables[table]))).scalar_one()
            print(f"  {table}: {count}")
        await conn.rollback()
    missing = sorted(guard.own_tables(module) - set(found))
    if missing:
        print(f"  not created yet (the module creates them at start): {', '.join(missing)}")
    return True


async def _main() -> int:
    ok = True
    for name in enabled_modules():
        module = load(name)
        ok = await _report(module) and ok
        await module.engine.dispose()
    return 0 if ok else 1


def main() -> int:
    try:
        check_no_global_per_module_vars()
        return asyncio.run(_main())
    except OfficeConfigError as exc:
        print(f"config error: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
