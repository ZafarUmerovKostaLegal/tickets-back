"""Employee chat keys kept by the server, so signing in is enough to read encrypted chats on any device.

A key is stored sealed with CHAT_E2E_SERVER_SECRET, which lives outside the database: a copy of the
database alone opens nothing. Whoever has both the secret and the database can read the chats.
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MIN_SECRET_LENGTH = 32
_IV_BYTES = 12


def server_keys_enabled(server_secret: str) -> bool:
    return len(server_secret.strip()) >= MIN_SECRET_LENGTH


def _cipher(server_secret: str, user_id: int) -> tuple[AESGCM, bytes]:
    info = f"kosta-daily/server-key/{user_id}".encode()
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(server_secret.strip().encode())
    return AESGCM(key), info


def seal_user_secret(server_secret: str, user_id: int, secret: str) -> str:
    cipher, info = _cipher(server_secret, user_id)
    iv = os.urandom(_IV_BYTES)
    return base64.b64encode(iv + cipher.encrypt(iv, secret.encode(), info)).decode()


def open_user_secret(server_secret: str, user_id: int, sealed: str) -> str | None:
    """None when it was sealed with another server secret or is damaged."""
    cipher, info = _cipher(server_secret, user_id)
    try:
        raw = base64.b64decode(sealed)
        return cipher.decrypt(raw[:_IV_BYTES], raw[_IV_BYTES:], info).decode()
    except (InvalidTag, ValueError):
        return None


def secret_matches(secret: str, public_key: str) -> bool:
    """The private key (base64 PKCS#8) belongs to the public key the employee has registered."""
    try:
        key = serialization.load_der_private_key(base64.b64decode(secret, validate=True), password=None)
    except (ValueError, TypeError, binascii.Error):
        return False
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        return False
    point = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return base64.b64encode(point).decode() == public_key
