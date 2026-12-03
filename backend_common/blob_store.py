"""Shared on-disk file storage for services that accept large uploads (file_manager, legal_hub drive).

* ``BlobStore`` — content-addressed files ``<root>/<sha[:2]>/<sha[2:4]>/<sha256>`` plus resumable upload parts
  in ``<root>/tmp``. Blocking I/O: call through ``run_in_threadpool`` from async code.
* ``UploadGate`` — keeps the service alive when many people upload at once from several devices: a bounded
  number of chunk writes / completions run at the same time (memory and disk I/O stay flat), others wait a
  little and then get 503, which clients retry with back-off.
* ``sign_link`` / ``read_link`` — short-lived signed download URLs (the browser downloads straight to disk).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import shutil
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO

from fastapi import HTTPException

from backend_common.blob_crypto import encrypt_bytes, encrypt_file, is_encrypted_file, load_key, open_plain, plain_size

READ_BLOCK = 1024 * 1024


class BlobStore:
    def __init__(self, root: Callable[[], str | Path], key: Callable[[], bytes | None] = load_key):
        self._root = root
        self._key = key

    def key(self) -> bytes | None:
        return self._key()

    def encrypting(self) -> bool:
        return self.key() is not None

    def root(self) -> Path:
        path = Path(self._root())
        path.mkdir(parents=True, exist_ok=True)
        return path

    def tmp_dir(self) -> Path:
        path = self.root() / "tmp"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _valid(sha: str) -> str:
        sha = (sha or "").strip().lower()
        if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise ValueError("bad blob id")
        return sha

    def blob_path(self, sha: str) -> Path:
        sha = self._valid(sha)
        return self.root() / sha[:2] / sha[2:4] / sha

    def has_blob(self, sha: str) -> bool:
        try:
            return self.blob_path(sha).is_file()
        except ValueError:
            return False

    def _place(self, src: Path, sha: str) -> None:
        dest = self.blob_path(sha)
        if dest.is_file():
            src.unlink(missing_ok=True)
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dest)

    def put_bytes(self, content: bytes) -> str:
        sha = hashlib.sha256(content).hexdigest()
        if self.has_blob(sha):
            return sha
        tmp = self.tmp_dir() / f"put-{sha}-{os.getpid()}-{id(content)}"
        key = self.key()
        with open(tmp, "wb") as fh:
            fh.write(encrypt_bytes(content, key) if key else content)
            fh.flush()
            os.fsync(fh.fileno())
        self._place(tmp, sha)
        return sha

    @staticmethod
    def file_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while block := fh.read(READ_BLOCK):
                h.update(block)
        return h.hexdigest()

    def adopt(self, path: Path) -> tuple[str, int]:
        size = path.stat().st_size
        sha = self.file_sha256(path)
        key = self.key()
        if key and not self.has_blob(sha):
            sealed = self.tmp_dir() / f"enc-{sha}-{os.getpid()}"
            try:
                encrypt_file(path, sealed, key)
            except BaseException:
                sealed.unlink(missing_ok=True)
                raise
            path.unlink(missing_ok=True)
            path = sealed
        self._place(path, sha)
        return sha, size

    def open_path(self, path: Path) -> BinaryIO:
        """Plain content of a blob file, whether it was stored encrypted or not."""
        return open_plain(path, self.key())

    def open_blob(self, sha: str) -> BinaryIO:
        return self.open_path(self.blob_path(sha))

    def blob_size(self, sha: str) -> int:
        return plain_size(self.blob_path(sha))

    def read_head(self, sha: str, size: int = 64 * 1024) -> bytes:
        try:
            with self.open_blob(sha) as fh:
                return fh.read(size)
        except (OSError, ValueError):
            return b""

    def read_all(self, sha: str) -> bytes:
        with self.open_blob(sha) as fh:
            return fh.read()

    def iter_blob_paths(self) -> Iterator[Path]:
        root = self.root()
        for first in sorted(root.iterdir()):
            if not first.is_dir() or len(first.name) != 2:
                continue
            for second in sorted(first.iterdir()):
                if not second.is_dir():
                    continue
                for path in sorted(second.iterdir()):
                    if path.is_file() and len(path.name) == 64:
                        yield path

    def encrypt_existing(self, *, dry_run: bool = False, log: Callable[[str], None] = print) -> dict[str, int]:
        """Encrypt blobs that were stored before encryption was turned on. Each file is encrypted into a temp file,
        decrypted back and checked against its SHA-256 name, and only then swapped in — an interrupted run leaves
        every blob readable and can simply be started again."""
        key = self.key()
        if key is None:
            raise RuntimeError("BLOB_ENCRYPTION_KEY is not set")
        stats = {"encrypted": 0, "already": 0, "failed": 0, "bytes": 0}
        for path in self.iter_blob_paths():
            if is_encrypted_file(path):
                stats["already"] += 1
                continue
            size = path.stat().st_size
            if dry_run:
                stats["encrypted"] += 1
                stats["bytes"] += size
                continue
            sealed = self.tmp_dir() / f"migrate-{path.name}-{os.getpid()}"
            try:
                encrypt_file(path, sealed, key)
                h = hashlib.sha256()
                with open_plain(sealed, key) as fh:
                    while block := fh.read(READ_BLOCK):
                        h.update(block)
                if h.hexdigest() != path.name:
                    raise OSError("content check failed")
                os.replace(sealed, path)
                stats["encrypted"] += 1
                stats["bytes"] += size
            except Exception as exc:  # noqa: BLE001 — keep going, the plain blob stays as it was
                sealed.unlink(missing_ok=True)
                stats["failed"] += 1
                log(f"skip {path.name}: {exc}")
        return stats

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root()).free

    def part_path(self, upload_id: str) -> Path:
        safe = "".join(ch for ch in upload_id if ch.isalnum() or ch == "-")[:64]
        return self.tmp_dir() / f"{safe}.part"

    def append_chunk(self, upload_id: str, offset: int, data: bytes) -> int:
        path = self.part_path(upload_id)
        mode = "r+b" if path.exists() else "wb"
        with open(path, mode) as fh:
            fh.seek(offset)
            fh.write(data)
            fh.truncate(offset + len(data))
            fh.flush()
            os.fsync(fh.fileno())
        return offset + len(data)

    def part_size(self, upload_id: str) -> int:
        path = self.part_path(upload_id)
        return path.stat().st_size if path.exists() else 0

    def drop_part(self, upload_id: str) -> None:
        self.part_path(upload_id).unlink(missing_ok=True)

    def link_secret(self, env_name: str) -> bytes:
        configured = (os.environ.get(env_name) or "").strip()
        if configured:
            return configured.encode()
        path = self.root() / ".link-secret"
        try:
            return path.read_bytes()
        except FileNotFoundError:
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(os.urandom(32))
            os.replace(tmp, path)
            return path.read_bytes()


def sign_link(secret: bytes, payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(secret, raw.encode(), hashlib.sha256).hexdigest()[:40]
    return f"{raw}.{mac}"


def read_link(secret: bytes, token: str) -> dict:
    raw, _, mac = token.partition(".")
    good = hmac.new(secret, raw.encode(), hashlib.sha256).hexdigest()[:40]
    if not mac or not hmac.compare_digest(mac, good):
        raise HTTPException(status_code=403, detail="Ссылка недействительна")
    payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=410, detail="Ссылка устарела — нажмите «Скачать» ещё раз")
    return payload


class UploadGate:
    """Back-pressure for uploads coming from many devices at once."""

    def __init__(self, *, writers: int = 6, finishers: int = 2, wait_seconds: float = 20.0):
        self._writers_n = writers
        self._finishers_n = finishers
        self._wait = wait_seconds
        self._writers: asyncio.Semaphore | None = None
        self._finishers: asyncio.Semaphore | None = None

    def _sem(self, kind: str) -> asyncio.Semaphore:
        if kind == "write":
            if self._writers is None:
                self._writers = asyncio.Semaphore(self._writers_n)
            return self._writers
        if self._finishers is None:
            self._finishers = asyncio.Semaphore(self._finishers_n)
        return self._finishers

    @asynccontextmanager
    async def slot(self, kind: str) -> AsyncIterator[None]:
        sem = self._sem(kind)
        try:
            await asyncio.wait_for(sem.acquire(), timeout=self._wait)
        except TimeoutError:
            raise HTTPException(
                status_code=503,
                detail="Сервер сейчас принимает много файлов — загрузка продолжится автоматически",
                headers={"Retry-After": "5"},
            ) from None
        try:
            yield
        finally:
            sem.release()
