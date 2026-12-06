"""One CORS policy for HTTP (CORSMiddleware) and for WebSocket handshakes authenticated by the session cookie."""

from __future__ import annotations

import re

from backend_common.cors_origins import resolve_cors_origins
from infrastructure.config import get_settings

_CORS_PRIVATE_ORIGIN_REGEX = (
    r"^https?://("
    r"localhost|127\.0\.0\.1|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(1[6-9]|2[0-9]|3[0-1])\.\d{1,3}\.\d{1,3}"
    r")(:\d+)?$"
)

_CORS_KOSTALEGAL_ORIGIN_REGEX = r"^https://([a-z0-9-]+\.)*kostalegal\.com$"


def cors_origins() -> list[str]:
    settings = get_settings()
    return resolve_cors_origins(
        frontend_url=settings.frontend_url,
        environment=settings.environment,
        include_local_defaults=True,
    )


def cors_origin_regex(settings=None) -> str | None:
    settings = settings or get_settings()
    parts: list[str] = [_CORS_KOSTALEGAL_ORIGIN_REGEX]
    if settings.cors_allow_private_network:
        parts.append(_CORS_PRIVATE_ORIGIN_REGEX)
    if len(parts) == 1:
        return parts[0]
    return "|".join(f"(?:{p})" for p in parts)


def origin_allowed(origin: str | None) -> bool:
    """Same answer CORSMiddleware gives for HTTP. A missing Origin means a non-browser client."""
    value = (origin or "").strip()
    if not value:
        return True
    if value in cors_origins():
        return True
    pattern = cors_origin_regex()
    return bool(pattern and re.fullmatch(pattern, value))


def ws_cookie_allowed(websocket) -> bool:
    """Cross-site WebSocket hijacking guard: a page from a foreign origin must not ride on the session cookie.

    Only the cookie fallback is gated — clients that send their token explicitly are unaffected.
    """
    return origin_allowed(websocket.headers.get("origin"))
