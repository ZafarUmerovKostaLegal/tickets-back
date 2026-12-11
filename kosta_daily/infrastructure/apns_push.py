"""iOS push straight to Apple (APNs, token-based auth). No Firebase.

Needs an APNs auth key (.p8) from Apple Developer → Keys, its Key ID, the
Team ID and the app's bundle id. Tokens registered as `ios-sandbox` come from
development-signed builds and go to the sandbox host; if Apple answers
BadDeviceToken the other environment is tried once and the stored tag fixed.
APNs only speaks HTTP/2 (httpx + `h2`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from infrastructure.config import get_settings

_log = logging.getLogger("chat.apns_push")
_HOSTS = {
    "ios": "https://api.push.apple.com",
    "ios-sandbox": "https://api.sandbox.push.apple.com",
}
_TTL_SECONDS = 60 * 60 * 12
# Apple rejects provider tokens older than an hour and throttles refreshing
# more often than every 20 minutes.
_JWT_LIFETIME = 45 * 60


@dataclass(frozen=True)
class ApnsCredentials:
    key_id: str
    team_id: str
    bundle_id: str
    private_key: str


def _read_key(raw: str) -> str:
    text = raw.strip()
    if text and "BEGIN" not in text:
        try:
            text = base64.b64decode(text).decode("utf-8")
        except Exception:
            return ""
    return text


_creds_cache: tuple[tuple[str, ...], ApnsCredentials | None] | None = None


def apns_credentials() -> ApnsCredentials | None:
    """None until key, key id, team id and bundle id are all configured."""
    global _creds_cache
    s = get_settings()
    key = (s.apns_key_file, s.apns_key, s.apns_key_id, s.apns_team_id, s.apns_bundle_id)
    if _creds_cache is not None and _creds_cache[0] == key:
        return _creds_cache[1]
    raw = s.apns_key or ""
    path = (s.apns_key_file or "").strip()
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            _log.warning("APNs key file unreadable: %r", exc)
            raw = ""
    private_key = _read_key(raw)
    fields = [s.apns_key_id.strip(), s.apns_team_id.strip(), s.apns_bundle_id.strip()]
    creds = ApnsCredentials(*fields, private_key) if private_key and all(fields) else None
    _creds_cache = (key, creds)
    return creds


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def provider_jwt(creds: ApnsCredentials, now: int) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    header = {"alg": "ES256", "kid": creds.key_id}
    claims = {"iss": creds.team_id, "iat": now}
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    key = serialization.load_pem_private_key(creds.private_key.encode(), password=None)
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    # JWS wants raw r||s, not the DER that cryptography returns.
    return f"{signing_input}.{_b64url(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


class _ProviderTokens:
    def __init__(self) -> None:
        self._token: str | None = None
        self._issued = 0
        self._owner: ApnsCredentials | None = None

    def get(self, creds: ApnsCredentials) -> str:
        now = int(time.time())
        if self._token is None or self._owner != creds or now - self._issued > _JWT_LIFETIME:
            self._token = provider_jwt(creds, now)
            self._issued = now
            self._owner = creds
        return self._token

    def invalidate(self) -> None:
        self._token = None


_tokens = _ProviderTokens()


def apns_payload(*, room_id: int, title: str, body: str) -> dict[str, Any]:
    return {
        "aps": {
            "alert": {"title": title, "body": body},
            "sound": "default",
            "thread-id": f"room_{int(room_id)}",
        },
        "roomId": int(room_id),
    }


def _reason(response: httpx.Response) -> str:
    try:
        return str(response.json().get("reason") or "")
    except Exception:
        return ""


@dataclass(frozen=True)
class ApnsTarget:
    token: str
    platform: str  # ios | ios-sandbox


@dataclass
class ApnsResult:
    dead: list[str]
    moved: dict[str, str]  # token -> platform it actually belongs to


def _default_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(http2=True, timeout=10.0)


async def send_apns(
    creds: ApnsCredentials,
    targets: list[ApnsTarget],
    *,
    room_id: int,
    title: str,
    body: str,
    client_factory: Callable[[], httpx.AsyncClient] = _default_client,
) -> ApnsResult:
    result = ApnsResult(dead=[], moved={})
    if not targets:
        return result
    payload = apns_payload(room_id=room_id, title=title, body=body)
    try:
        client = client_factory()
    except ImportError:
        _log.warning("APNs needs HTTP/2: install the 'h2' package")
        return result

    async def post(target: ApnsTarget, platform: str) -> httpx.Response | None:
        host = _HOSTS.get(platform, _HOSTS["ios"])
        headers = {
            "authorization": f"bearer {_tokens.get(creds)}",
            "apns-topic": creds.bundle_id,
            "apns-push-type": "alert",
            "apns-priority": "10",
            "apns-expiration": str(int(time.time()) + _TTL_SECONDS),
        }
        try:
            return await client.post(f"{host}/3/device/{target.token}", json=payload, headers=headers)
        except Exception as exc:
            _log.warning("APNs request failed: %r", exc)
            return None

    async def one(target: ApnsTarget) -> None:
        response = await post(target, target.platform)
        if response is None or response.status_code == 200:
            return
        reason = _reason(response)
        if response.status_code == 403 and reason == "ExpiredProviderToken":
            _tokens.invalidate()
            response = await post(target, target.platform)
            if response is None or response.status_code == 200:
                return
            reason = _reason(response)
        if response.status_code == 400 and reason == "BadDeviceToken":
            other = "ios" if target.platform == "ios-sandbox" else "ios-sandbox"
            retry = await post(target, other)
            if retry is not None and retry.status_code == 200:
                result.moved[target.token] = other
                return
            result.dead.append(target.token)
            return
        if response.status_code == 410 or reason in ("Unregistered", "DeviceTokenNotForTopic"):
            result.dead.append(target.token)
            return
        _log.warning("APNs push failed status=%s reason=%s", response.status_code, reason)

    async with client:
        await asyncio.gather(*(one(t) for t in targets))
    return result
