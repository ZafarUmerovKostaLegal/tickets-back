"""Mobile push via FCM HTTP v1 (Android directly, iOS through APNs).

Sends a `notification` message so the OS shows it while the app is closed;
`data.roomId` lets a tap open the chat. Auth is a service-account JWT
exchanged for an OAuth token (RS256 via `cryptography`, already pulled in by
pywebpush), so no firebase-admin dependency.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from infrastructure.config import get_settings

_log = logging.getLogger("chat.fcm_push")
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_ANDROID_CHANNEL = "kosta_chat"
_TTL_SECONDS = 60 * 60 * 12


@dataclass(frozen=True)
class FcmCredentials:
    project_id: str
    client_email: str
    private_key: str
    token_uri: str = _DEFAULT_TOKEN_URI


def _parse_account(raw: str) -> FcmCredentials | None:
    text = raw.strip()
    if not text:
        return None
    if not text.startswith("{"):
        try:
            text = base64.b64decode(text).decode("utf-8")
        except Exception:
            _log.warning("FCM service account is neither JSON nor base64 JSON")
            return None
    try:
        data = json.loads(text)
        return FcmCredentials(
            project_id=str(data["project_id"]),
            client_email=str(data["client_email"]),
            private_key=str(data["private_key"]),
            token_uri=str(data.get("token_uri") or _DEFAULT_TOKEN_URI),
        )
    except Exception as exc:
        _log.warning("FCM service account is invalid: %r", exc)
        return None


_creds_cache: tuple[tuple[str, str], FcmCredentials | None] | None = None


def fcm_credentials() -> FcmCredentials | None:
    """None when FCM isn't configured; parsed once per setting value."""
    global _creds_cache
    settings = get_settings()
    path = (settings.fcm_service_account_file or "").strip()
    inline = settings.fcm_service_account_json or ""
    key = (path, inline)
    if _creds_cache is not None and _creds_cache[0] == key:
        return _creds_cache[1]
    raw = inline
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            _log.warning("FCM service account file unreadable: %r", exc)
            raw = ""
    creds = _parse_account(raw)
    _creds_cache = (key, creds)
    return creds


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def service_account_jwt(creds: FcmCredentials, now: int) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": creds.client_email,
        "scope": _SCOPE,
        "aud": creds.token_uri,
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    key = serialization.load_pem_private_key(creds.private_key.encode(), password=None)
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(signature)}"


class _AccessTokens:
    def __init__(self) -> None:
        self._token: str | None = None
        self._expires_at = 0.0
        self._owner: str | None = None
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._token = None

    async def get(self, client: httpx.AsyncClient, creds: FcmCredentials) -> str:
        async with self._lock:
            now = time.time()
            if self._token and self._owner == creds.client_email and now < self._expires_at - 120:
                return self._token
            response = await client.post(
                creds.token_uri,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": service_account_jwt(creds, int(now)),
                },
            )
            response.raise_for_status()
            body = response.json()
            self._token = str(body["access_token"])
            self._expires_at = now + float(body.get("expires_in") or 3600)
            self._owner = creds.client_email
            return self._token


_access = _AccessTokens()


def fcm_message(
    token: str,
    *,
    room_id: int,
    title: str,
    body: str,
) -> dict[str, Any]:
    thread = f"room_{int(room_id)}"
    return {
        "message": {
            "token": token,
            "notification": {"title": title, "body": body},
            "data": {"type": "chat_message", "roomId": str(int(room_id))},
            "android": {
                "priority": "HIGH",
                "ttl": f"{_TTL_SECONDS}s",
                "notification": {
                    "channel_id": _ANDROID_CHANNEL,
                    "notification_priority": "PRIORITY_HIGH",
                    "default_sound": True,
                },
            },
            "apns": {
                "headers": {
                    "apns-priority": "10",
                    "apns-push-type": "alert",
                    "apns-expiration": str(int(time.time()) + _TTL_SECONDS),
                },
                "payload": {"aps": {"sound": "default", "thread-id": thread}},
            },
        }
    }


def is_dead_token(status: int, body: str) -> bool:
    """FCM says the install is gone (app removed, token rotated or revoked)."""
    if status == 404:
        return True
    if status != 400:
        return False
    try:
        error = json.loads(body).get("error") or {}
    except Exception:
        return False
    for detail in error.get("details") or []:
        if detail.get("errorCode") == "UNREGISTERED":
            return True
    return "registration token" in str(error.get("message") or "").lower()


async def send_fcm(
    creds: FcmCredentials,
    tokens: list[str],
    *,
    room_id: int,
    title: str,
    body: str,
) -> list[str]:
    """Sends to every token; returns the ones FCM rejected as dead."""
    if not tokens:
        return []
    url = f"https://fcm.googleapis.com/v1/projects/{creds.project_id}/messages:send"
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            access = await _access.get(client, creds)
        except Exception as exc:
            _log.warning("FCM auth failed: %r", exc)
            return []

        async def one(token: str) -> str | None:
            payload = fcm_message(token, room_id=room_id, title=title, body=body)
            try:
                response = await client.post(url, json=payload, headers={"Authorization": f"Bearer {access}"})
            except Exception as exc:
                _log.warning("FCM request failed: %r", exc)
                return None
            if response.status_code < 300:
                return None
            if response.status_code == 401:
                _access.invalidate()
            if is_dead_token(response.status_code, response.text or ""):
                return token
            _log.warning("FCM push failed status=%s body=%s", response.status_code, (response.text or "")[:300])
            return None

        results = await asyncio.gather(*(one(t) for t in tokens))
    return [t for t in results if t]
