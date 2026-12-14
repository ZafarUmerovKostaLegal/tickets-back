"""Separate password in front of the monitoring page.

The password lives only in FILE_MANAGER_MONITORING_PASSWORD. After it is entered the user gets a short-lived
signed token bound to their user id; /stats and the tree rebuild want it in the X-Monitoring-Token header.
The signing key is derived from the password, so changing the password closes every open page at once.
Without a configured password the page stays closed for everyone.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from office.file_manager.infrastructure.config import get_settings
from office.file_manager.presentation.common import require_manager
from office.file_manager.presentation.deps import Viewer, get_viewer

TOKEN_HEADER = "X-Monitoring-Token"
TOKEN_TTL_SECONDS = 8 * 60 * 60
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 5 * 60
# 423 is not used by the auth layer, so the page can tell "enter the password" from a lost session.
LOCKED_STATUS = 423

_failures: dict[int, list[float]] = {}
_failures_lock = threading.Lock()


def configured_password() -> str:
    return (get_settings().monitoring_password or "").strip()


def _signing_key(password: str) -> bytes:
    return hashlib.sha256(f"kosta-file-manager-monitoring:{password}".encode("utf-8")).digest()


def _signature(password: str, user_id: int, expires: int) -> str:
    return hmac.new(_signing_key(password), f"{user_id}.{expires}".encode("ascii"), hashlib.sha256).hexdigest()


def password_matches(candidate: str, password: str) -> bool:
    if not password:
        return False
    # Compare digests so the timing does not depend on the length of either string.
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode("utf-8")).digest(),
        hashlib.sha256(password.encode("utf-8")).digest(),
    )


def issue_token(user_id: int, password: str, *, now: float | None = None) -> tuple[str, int]:
    expires = int((now if now is not None else time.time()) + TOKEN_TTL_SECONDS)
    return f"{user_id}.{expires}.{_signature(password, user_id, expires)}", expires


def token_valid(token: str, user_id: int, password: str, *, now: float | None = None) -> bool:
    if not password or not token:
        return False
    parts = token.strip().split(".")
    if len(parts) != 3:
        return False
    raw_user, raw_expires, signature = parts
    try:
        token_user, expires = int(raw_user), int(raw_expires)
    except ValueError:
        return False
    if token_user != user_id or expires < (now if now is not None else time.time()):
        return False
    return hmac.compare_digest(signature, _signature(password, user_id, expires))


def _recent_failures(user_id: int, now: float) -> list[float]:
    recent = [at for at in _failures.get(user_id, []) if now - at < FAILURE_WINDOW_SECONDS]
    if recent:
        _failures[user_id] = recent
    else:
        _failures.pop(user_id, None)
    return recent


def too_many_failures(user_id: int, *, now: float | None = None) -> bool:
    with _failures_lock:
        return len(_recent_failures(user_id, now if now is not None else time.time())) >= MAX_FAILURES


def record_failure(user_id: int, *, now: float | None = None) -> None:
    stamp = now if now is not None else time.time()
    with _failures_lock:
        _failures[user_id] = [*_recent_failures(user_id, stamp), stamp]


def clear_failures(user_id: int) -> None:
    with _failures_lock:
        _failures.pop(user_id, None)


def _not_configured() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Пароль мониторинга не настроен: задайте FILE_MANAGER_MONITORING_PASSWORD на сервере",
    )


async def require_monitoring_unlock(
    viewer: Annotated[Viewer, Depends(get_viewer)],
    token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None,
) -> Viewer:
    await require_manager(viewer)
    password = configured_password()
    if not password:
        raise _not_configured()
    if not token_valid(token or "", viewer.user_id, password):
        raise HTTPException(status_code=LOCKED_STATUS, detail="Введите пароль мониторинга")
    return viewer


def unlock(viewer: Viewer, candidate: str) -> dict[str, object]:
    password = configured_password()
    if not password:
        raise _not_configured()
    if too_many_failures(viewer.user_id):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте через 5 минут")
    if not password_matches(candidate, password):
        record_failure(viewer.user_id)
        raise HTTPException(status_code=403, detail="Неверный пароль")
    clear_failures(viewer.user_id)
    token, expires = issue_token(viewer.user_id, password)
    return {"token": token, "expiresAt": expires}
