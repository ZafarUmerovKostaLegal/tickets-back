"""Encryption at rest for stored files (file manager, Legal Hub drive).

A blob is either the plain file (written before encryption was turned on) or::

    MAGIC (8) | nonce prefix (8) | plain size (8, big-endian) | chunk 0 | chunk 1 | ...

Each chunk is up to ``CHUNK`` bytes of the file sealed with AES-256-GCM (+16 byte tag). The nonce is the file's random
prefix plus the chunk number, and the whole header is authenticated with every chunk, so chunks cannot be swapped,
reordered or cut off unnoticed. Fixed-size chunks give random access: downloads with Range, video seeking and ZIP
reading decrypt only the chunks they touch.

The key is ``BLOB_ENCRYPTION_KEY`` (32 bytes, base64). Without it nothing is encrypted and old files stay readable;
with it new files are written encrypted and both kinds are read. Losing the key means losing every encrypted file.
"""

from __future__ import annotations

import base64
import binascii
import errno
import io
import os
import struct
from pathlib import Path
from typing import BinaryIO

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"KLBLOB1\n"
HEADER = 24
CHUNK = 64 * 1024
TAG = 16
KEY_ENV = "BLOB_ENCRYPTION_KEY"


class BlobKeyError(RuntimeError):
    pass


def load_key(raw: str | None = None) -> bytes | None:
    value = (os.environ.get(KEY_ENV, "") if raw is None else raw).strip()
    if not value:
        return None
    try:
        key = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_" if ("-" in value or "_" in value) else None, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BlobKeyError(f"{KEY_ENV} must be base64") from exc
    if len(key) != 32:
        raise BlobKeyError(f"{KEY_ENV} must be 32 bytes (got {len(key)})")
    return key


def new_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + struct.pack(">I", index)


def is_encrypted_file(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def encrypt_stream(source: BinaryIO, target: BinaryIO, size: int, key: bytes) -> None:
    prefix = os.urandom(8)
    header = MAGIC + prefix + struct.pack(">Q", size)
    target.write(header)
    aes = AESGCM(key)
    for index in range(max(1, -(-size // CHUNK))):
        want = min(CHUNK, size - index * CHUNK)
        block = source.read(want)
        if len(block) != want:
            raise OSError("file changed while encrypting")
        target.write(aes.encrypt(_nonce(prefix, index), block, header))


def encrypt_bytes(content: bytes, key: bytes) -> bytes:
    out = io.BytesIO()
    encrypt_stream(io.BytesIO(content), out, len(content), key)
    return out.getvalue()


def encrypt_file(src: Path, dest: Path, key: bytes) -> None:
    size = src.stat().st_size
    with open(src, "rb") as source, open(dest, "wb") as target:
        encrypt_stream(source, target, size, key)
        target.flush()
        os.fsync(target.fileno())


class DecryptingReader(io.RawIOBase):
    """Seekable read-only view of the plain content of an encrypted blob."""

    def __init__(self, path: Path, key: bytes | None):
        super().__init__()
        self._fh = open(path, "rb")
        try:
            header = self._fh.read(HEADER)
            if len(header) != HEADER or header[: len(MAGIC)] != MAGIC:
                raise ValueError("not an encrypted blob")
            if key is None:
                raise BlobKeyError(f"{KEY_ENV} is not set but the file is encrypted")
        except BaseException:
            self._fh.close()
            raise
        self._header = header
        self._prefix = header[8:16]
        self.size = struct.unpack(">Q", header[16:24])[0]
        self._aes = AESGCM(key)
        self._pos = 0
        self._chunk_index = -1
        self._chunk = b""

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            pos = offset
        elif whence == io.SEEK_CUR:
            pos = self._pos + offset
        elif whence == io.SEEK_END:
            pos = self.size + offset
        else:
            raise ValueError("bad whence")
        if pos < 0:
            raise OSError(errno.EINVAL, "Invalid argument")
        self._pos = pos
        return pos

    def _load(self, index: int) -> bytes:
        if index != self._chunk_index:
            self._fh.seek(HEADER + index * (CHUNK + TAG))
            plain_len = min(CHUNK, self.size - index * CHUNK)
            sealed = self._fh.read(plain_len + TAG)
            if len(sealed) != plain_len + TAG:
                raise OSError("encrypted blob is truncated")
            self._chunk = self._aes.decrypt(_nonce(self._prefix, index), sealed, self._header)
            self._chunk_index = index
        return self._chunk

    def readinto(self, buffer) -> int:
        if self._pos >= self.size:
            return 0
        view = memoryview(buffer).cast("B")
        done = 0
        while done < len(view) and self._pos < self.size:
            index, offset = divmod(self._pos, CHUNK)
            chunk = self._load(index)
            piece = chunk[offset: offset + len(view) - done]
            view[done: done + len(piece)] = piece
            done += len(piece)
            self._pos += len(piece)
        return done

    def close(self) -> None:
        if not self.closed:
            self._fh.close()
        super().close()


def open_plain(path: Path, key: bytes | None) -> BinaryIO:
    """Readable, seekable plain content of a stored blob, encrypted or not."""
    if is_encrypted_file(path):
        return io.BufferedReader(DecryptingReader(path, key), buffer_size=CHUNK)
    return open(path, "rb")


def plain_size(path: Path) -> int:
    with open(path, "rb") as fh:
        header = fh.read(HEADER)
    if len(header) == HEADER and header[: len(MAGIC)] == MAGIC:
        return struct.unpack(">Q", header[16:24])[0]
    return path.stat().st_size
