"""Service-to-service authentication with the shared ``WS_INTERNAL_SECRET``.

Some services (attendance, inventory, tickets, vacation, parts of time_tracking) trust the gateway to check users
and do not check anyone themselves. They are not published outside Docker, but anything that can reach the Docker
network (a compromised container, an SSRF bug) could call them directly. This module closes that gap without
changing any request flow:

* ``install_outbound()`` makes every httpx request (async and sync, pooled or not) to one of *our* services carry
  ``X-Internal-Key``. Only hosts taken from ``<NAME>_SERVICE_URL`` of known internal services get the key — never
  Microsoft Graph, cameras, the Smart Home box or any other external address.
* ``InternalKeyMiddleware`` refuses HTTP requests without a valid key. Health probes stay open (Docker health checks
  call them without headers).

Both are inert while ``WS_INTERNAL_SECRET`` is empty, so a deployment without the secret behaves exactly as before.
``INTERNAL_AUTH_ENFORCE=false`` switches the inbound check off (outbound keys are still sent) as an escape hatch.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from urllib.parse import urlsplit

import httpx

_log = logging.getLogger("internal_auth")

HEADER = "X-Internal-Key"
_HEADER_LOWER = HEADER.lower().encode("latin-1")

# Our own services. SMART_HOME_SERVICE_URL is deliberately absent: it is a third-party device.
_INTERNAL_SERVICES = (
    "AUTH", "GATEWAY", "TICKETS", "NOTIFICATIONS", "INVENTORY", "TODOS", "TIME_TRACKING", "EXPENSES", "ATTENDANCE",
    "VACATION", "CALL_SCHEDULE", "CONTACTS", "CORRESPONDENCE", "HR", "LEGAL_HUB", "FILE_MANAGER", "KOSTA_DAILY",
    "FILE_GUARD", "BACKUP",
)
# Docker service names, used when a URL comes from code defaults instead of the environment.
_DEFAULT_HOSTS = frozenset(name.lower() for name in _INTERNAL_SERVICES)

_EXEMPT_PATHS = ("/health", "/live", "/ready", "/metrics")

_outbound_installed = False


def internal_secret() -> str:
    return (os.environ.get("WS_INTERNAL_SECRET") or "").strip()


def key_is_valid(provided: str | None) -> bool:
    required = internal_secret()
    given = (provided or "").strip()
    if not required or not given:
        return False
    return hmac.compare_digest(given.encode("utf-8"), required.encode("utf-8"))


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def internal_targets() -> frozenset[tuple[str, int | None]]:
    """(host, port) of our services; port ``None`` = any port (bare Docker service names)."""
    targets: set[tuple[str, int | None]] = {(host, None) for host in _DEFAULT_HOSTS}
    for name in _INTERNAL_SERVICES:
        raw = (os.environ.get(f"{name}_SERVICE_URL") or "").strip()
        if not raw:
            continue
        parts = urlsplit(raw)
        if parts.hostname:
            targets.add((parts.hostname.lower(), parts.port or _default_port(parts.scheme)))
    return frozenset(targets)


def _wants_key(request: httpx.Request) -> bool:
    if not internal_secret() or HEADER in request.headers:
        return False
    host = (request.url.host or "").lower()
    if not host:
        return False
    port = request.url.port or _default_port(request.url.scheme)
    targets = internal_targets()
    return (host, None) in targets or (host, port) in targets


def install_outbound() -> None:
    """Patch httpx transports so calls to internal services carry the key. Idempotent."""
    global _outbound_installed
    if _outbound_installed:
        return

    async_original = httpx.AsyncHTTPTransport.handle_async_request
    sync_original = httpx.HTTPTransport.handle_request

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _wants_key(request):
            request.headers[HEADER] = internal_secret()
        return await async_original(self, request)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if _wants_key(request):
            request.headers[HEADER] = internal_secret()
        return sync_original(self, request)

    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request  # type: ignore[method-assign]
    httpx.HTTPTransport.handle_request = handle_request  # type: ignore[method-assign]
    _outbound_installed = True


def _enforced() -> bool:
    if not internal_secret():
        return False
    return (os.environ.get("INTERNAL_AUTH_ENFORCE") or "true").strip().lower() not in {"0", "false", "no", "off"}


def _exempt(path: str) -> bool:
    p = (path or "/").rstrip("/") or "/"
    return any(p == e or p.startswith(e + "/") for e in _EXEMPT_PATHS)


class InternalKeyMiddleware:
    """Reject HTTP calls that do not come from one of our services. WebSockets keep their own key checks."""

    def __init__(self, app, service_name: str = "") -> None:
        self.app = app
        self.service = service_name
        if not internal_secret():
            _log.warning("%s: WS_INTERNAL_SECRET is empty — internal calls are not authenticated", service_name or "service")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not _enforced() or _exempt(scope.get("path") or ""):
            await self.app(scope, receive, send)
            return
        provided = ""
        for name, value in scope.get("headers") or ():
            if name.lower() == _HEADER_LOWER:
                provided = value.decode("latin-1")
                break
        if key_is_valid(provided):
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("?", 0)
        _log.warning("%s: refused %s %s from %s without a valid %s",
                     self.service, scope.get("method"), scope.get("path"), client[0], HEADER)
        body = json.dumps({"detail": "Internal endpoint"}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))],
        })
        await send({"type": "http.response.body", "body": body})
