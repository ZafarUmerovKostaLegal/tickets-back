"""Encrypt files that were stored before BLOB_ENCRYPTION_KEY was set. Safe to stop and run again.

Run inside the service container (it already has the key and the volume):

    docker compose exec file_manager python -m backend_common.encrypt_blobs --dry-run
    docker compose exec file_manager python -m backend_common.encrypt_blobs
    docker compose exec legal_hub python -m backend_common.encrypt_blobs

Make a backup of the volume and keep a copy of the key somewhere else before the first real run.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from backend_common.blob_crypto import KEY_ENV, load_key
from backend_common.blob_store import BlobStore

DEFAULT_DIRS = ("./data/blobs", "./data/drive-blobs")


def _default_dir() -> str:
    for env in ("FILE_MANAGER_BLOB_DIR", "LEGAL_HUB_DRIVE_BLOB_DIR"):
        if os.environ.get(env, "").strip():
            return os.environ[env].strip()
    for candidate in DEFAULT_DIRS:
        if Path(candidate).is_dir():
            return candidate
    raise SystemExit("blob folder not found — pass --dir")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", help="blob folder (default: this service's)")
    parser.add_argument("--dry-run", action="store_true", help="only count what would be encrypted")
    args = parser.parse_args(argv)
    if load_key() is None:
        print(f"{KEY_ENV} is not set — nothing to do", file=sys.stderr)
        return 2
    folder = Path(args.dir or _default_dir())
    if not folder.is_dir():
        print(f"no such folder: {folder}", file=sys.stderr)
        return 2
    store = BlobStore(lambda: folder)
    stats = store.encrypt_existing(dry_run=args.dry_run, log=lambda line: print(line, file=sys.stderr))
    label = "would encrypt" if args.dry_run else "encrypted"
    print(f"{folder}: {label} {stats['encrypted']} files ({stats['bytes'] / 1024 ** 3:.2f} GB), "
          f"already encrypted {stats['already']}, failed {stats['failed']}")
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
