"""One keep-alive connection pool per process for every ``httpx.AsyncClient`` the code creates, plus a short-lived
Redis cache of ``GET <auth>/users/me``.

Why: the services create ``httpx.AsyncClient()`` per call (gateway: auth check + proxy; every service: its own auth
check). Each new client loads the CA bundle and opens a fresh TCP connection — milliseconds on every request.
``install()`` makes ``httpx.AsyncClient`` default to a shared transport, so existing ``async with
httpx.AsyncClient(...)`` code keeps working unchanged but reuses connections. Clients built with their own transport,
TLS settings or proxies are left alone.

The ``/users/me`` cache (``AUTH_ME_CACHE_SECONDS``, default 30, 0 = off) stores only successful answers, keyed by a
hash of the bearer token and device header. The auth service bumps ``auth:epoch`` whenever users, roles or sessions
change (logout, block, archive, role change), which voids every cached answer at once; the TTL bounds staleness if
that signal is ever lost. Without Redis nothing is cached.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import time
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend_common.redis_conn import get_redis, mark_down

_log = logging.getLogger(__name__)

EPOCH_KEY = b"auth:epoch"
_ME_PREFIX = b"auth:me:"
# Below uvicorn's 5 s keep-alive so a pooled connection is never reused just as the server closes it.
_LIMITS = httpx.Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=4.0)
_OWN_TRANSPORT_KWARGS = ("transport", "mounts", "verify", "cert", "proxy", "proxies", "http1", "http2", "app", "uds")

_Original = httpx.AsyncClient
_transports: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _SharedTransport]" = weakref.WeakKeyDictionary()
_installed = False


def _auth_me_ttl() -> int:
    try:
        return max(0, int(os.environ.get("AUTH_ME_CACHE_SECONDS", "30")))
    except ValueError:
        return 30


def _auth_netloc() -> str:
    return urlsplit((os.environ.get("AUTH_SERVICE_URL") or "http://auth:1236").strip()).netloc.lower()


def _cache_seconds(authorization: str) -> int:
    """Configured TTL, but never past the token's own expiry (read from the JWT without trusting it)."""
    ttl = _auth_me_ttl()
    token = authorization.split(" ", 1)[-1].strip()
    parts = token.split(".")
    if ttl and len(parts) == 3:
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            exp = int(payload.get("exp") or 0)
        except (ValueError, TypeError, json.JSONDecodeError):
            exp = 0
        if exp:
            ttl = min(ttl, exp - int(time.time()))
    return max(0, ttl)


def _me_cache_key(request: httpx.Request) -> bytes | None:
    if request.method != "GET" or not request.url.path.rstrip("/").endswith("/users/me") or request.url.query:
        return None
    netloc = _auth_netloc()
    if not netloc or request.url.netloc.decode().lower() != netloc:
        return None
    authorization = request.headers.get("authorization", "").strip()
    if not authorization:
        return None
    device = request.headers.get("x-outlook-device-id", "").strip()
    digest = hashlib.sha256(f"{authorization}\0{device}".encode()).hexdigest()
    return _ME_PREFIX + digest.encode()


class _SharedTransport(httpx.AsyncBaseTransport):
    """Pooled transport shared by all clients of one event loop; a client closing does not close it."""

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport(limits=_LIMITS, retries=1)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = _me_cache_key(request) if _auth_me_ttl() else None
        redis = get_redis() if key else None
        if redis is None:
            return await self._inner.handle_async_request(request)
        epoch = b"0"
        try:
            current, cached = await redis.mget(EPOCH_KEY, key)
            epoch = current or b"0"
            if cached:
                entry = json.loads(cached)
                if entry.get("e") == epoch.decode():
                    return httpx.Response(
                        200, headers=entry["h"], content=entry["b"].encode("latin-1"), request=request,
                        extensions={"auth_cache": "hit"},
                    )
        except Exception as exc:  # noqa: BLE001 — cache trouble must never fail auth
            mark_down(exc)
            return await self._inner.handle_async_request(request)
        response = await self._inner.handle_async_request(request)
        if response.status_code != 200:
            return response
        try:
            body = b"".join([chunk async for chunk in response.stream])
        finally:
            await response.aclose()
        headers = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in {"content-length", "transfer-encoding", "connection"}]
        try:
            entry = {"e": epoch.decode(), "h": headers, "b": body.decode("latin-1")}
            ttl = _cache_seconds(request.headers.get("authorization", ""))
            if ttl > 0:
                await redis.set(key, json.dumps(entry), ex=ttl)
        except Exception as exc:  # noqa: BLE001
            mark_down(exc)
        return httpx.Response(200, headers=headers, content=body, request=request)

    async def aclose(self) -> None:
        return None

    async def close_pool(self) -> None:
        await self._inner.aclose()


def shared_transport() -> _SharedTransport | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    transport = _transports.get(loop)
    if transport is None:
        transport = _SharedTransport()
        _transports[loop] = transport
    return transport


def _wants_own_transport(kwargs: dict[str, Any]) -> bool:
    for name in _OWN_TRANSPORT_KWARGS:
        if name not in kwargs:
            continue
        value = kwargs[name]
        if name == "verify" and value in (True, None):
            continue
        if name == "http1" and value is True:
            continue
        if name == "http2" and not value:
            continue
        return True
    return False

class PooledAsyncClient(_Original):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if not _wants_own_transport(kwargs):
            transport = shared_transport()
            if transport is not None:
                kwargs["transport"] = transport
        super().__init__(*args, **kwargs)

def _env_proxies() -> bool:
    return any(os.environ.get(name) for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"))

def install() -> None:
    """Route ``httpx.AsyncClient(...)`` through the shared pool. Idempotent; skipped when outbound proxies are set
    (a custom transport would ignore them)."""
    global _installed
    if _installed or _env_proxies() or os.environ.get("HTTP_POOL_DISABLED", "").strip() in {"1", "true", "yes"}:
        return
    httpx.AsyncClient = PooledAsyncClient  # type: ignore[misc]
    _installed = True

async def close() -> None:
    try:
        transport = _transports.pop(asyncio.get_running_loop(), None)
    except RuntimeError:
        return
    if transport is not None:
        await transport.close_pool()
