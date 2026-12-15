"""End-to-end encrypted chat bodies.

The server never holds a key: it only tells an encrypted body from a plain one,
checks its key generation (epoch) and shows a neutral stub to old clients.
Format: e2e1.<epoch>.<base64(iv || AES-GCM ciphertext)>
"""

from __future__ import annotations

import re

_CIPHER = re.compile(r"e2e1\.([1-9]\d{0,8})\.[A-Za-z0-9+/]{38,}={0,2}")

# 4000 characters of text take up to 12 KB in UTF-8, plus JSON, base64 and poll options.
CIPHER_MAX_LENGTH = 60_000
# AES-GCM adds a 12-byte IV and a 16-byte tag to a file.
CIPHER_FILE_OVERHEAD = 28
ENCRYPTED_FILE_NAME = "encrypted.bin"
ENCRYPTED_FILE_TYPE = "application/octet-stream"
ENCRYPTED_STUB = "🔒 Зашифрованное сообщение"


def cipher_epoch(value: str | None) -> int | None:
    """Key generation of an encrypted body, None for plain text."""
    found = _CIPHER.fullmatch(value or "")
    return int(found.group(1)) if found else None


def split_body(value: str | None) -> tuple[str, str | None]:
    """(text safe to show to any client, ciphertext or None)."""
    body = value or ""
    if cipher_epoch(body) is None:
        return body, None
    return ENCRYPTED_STUB, body
