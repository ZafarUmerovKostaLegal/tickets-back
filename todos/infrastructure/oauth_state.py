from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
import hashlib
import hmac
import time


DEFAULT_STATE_MAX_AGE_SECONDS = 3600


def resolve_oauth_state_secret(
    state_secret: str | None,
    fallback_secret: str | None = None,
) -> str:
    return ((state_secret or "").strip() or (fallback_secret or "").strip())


def encode_oauth_state(
    user_id: int,
    secret: str,
    *,
    issued_at: int | None = None,
    bind: str = "",
) -> str:
    if not secret:
        raise ValueError("OAuth state secret is required")
    if ":" in bind:
        raise ValueError("bind must not contain ':'")
    issued = int(time.time()) if issued_at is None else int(issued_at)
    payload = f"{user_id}:{issued}:{bind}" if bind else f"{user_id}:{issued}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    token = f"{payload}:{signature}"
    return urlsafe_b64encode(token.encode()).decode()


def decode_oauth_state(
    state: str,
    secret: str,
    *,
    max_age_seconds: int = DEFAULT_STATE_MAX_AGE_SECONDS,
) -> int | None:
    try:
        if not secret:
            return None
        raw = urlsafe_b64decode(state.encode()).decode()
        user_id_raw, issued_at_raw, signature = raw.split(":", 2)
        payload = f"{user_id_raw}:{issued_at_raw}"
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        issued_at = int(issued_at_raw)
        if issued_at <= 0 or int(time.time()) - issued_at > max_age_seconds:
            return None
        return int(user_id_raw)
    except Exception:
        return None


def email_binding(email: str | None) -> str:
    """Opaque digest of a mailbox address, carried in the OAuth state to pin who may complete the flow."""
    norm = (email or "").strip().lower()
    return hashlib.sha256(norm.encode()).hexdigest()[:32] if norm else ""


def decode_oauth_state_bound(
    state: str,
    secret: str,
    *,
    max_age_seconds: int = DEFAULT_STATE_MAX_AGE_SECONDS,
) -> tuple[int, str] | None:
    """Like ``decode_oauth_state`` but also returns the ``bind`` value ("" for unbound states)."""
    try:
        if not secret:
            return None
        raw = urlsafe_b64decode(state.encode()).decode()
        payload, _, signature = raw.rpartition(":")
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not payload or not hmac.compare_digest(signature, expected):
            return None
        parts = payload.split(":")
        if len(parts) not in (2, 3):
            return None
        issued_at = int(parts[1])
        if issued_at <= 0 or int(time.time()) - issued_at > max_age_seconds:
            return None
        return int(parts[0]), (parts[2] if len(parts) == 3 else "")
    except Exception:
        return None
