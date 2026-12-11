from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from backend_common.jobs import defer, job, worker_running
from infrastructure.database import _factory
from infrastructure.config import get_settings
from infrastructure.apns_push import ApnsCredentials, ApnsTarget, apns_credentials, send_apns
from infrastructure.models import ROOM_TYPE_DM
from infrastructure.repositories import ChatRepository

_log = logging.getLogger("chat.web_push")
_PREVIEW_MAX = 180


def chat_push_preview(
    *,
    body: str,
    message_kind: str,
    has_file: bool = False,
    content_type: str | None = None,
) -> str:
    kind = (message_kind or "text").strip()
    text = " ".join((body or "").split())
    if kind == "checklist":
        return (f"Чеклист: {text}" if text else "Чеклист")[:_PREVIEW_MAX]
    if kind == "quiz":
        return (f"Викторина: {text}" if text else "Викторина")[:_PREVIEW_MAX]
    if kind == "poll":
        return (f"Опрос: {text}" if text else "Опрос")[:_PREVIEW_MAX]
    if has_file and not text:
        if (content_type or "").lower().startswith("image/"):
            return "Фото"
        return "Файл"
    return (text or "Новое сообщение")[:_PREVIEW_MAX]


def chat_push_title_and_body(
    *,
    room_type: str,
    room_title: str,
    sender_name: str,
    preview: str,
) -> tuple[str, str]:
    sender = sender_name.strip() or "Коллега"
    text = preview.strip() or "Новое сообщение"
    if room_type == ROOM_TYPE_DM:
        return sender, text
    title = room_title.strip() or "Kosta Daily"
    return title, f"{sender}: {text}"


def _b64url_decode(value: str) -> bytes:
    padded = value.strip() + "=" * (-len(value.strip()) % 4)
    return base64.urlsafe_b64decode(padded)


def vapid_private_key_raw(raw_b64: str) -> str:
    """Chrome's push service accepts the 32-byte raw VAPID key.

    A PEM string is decoded as garbage by py-vapid, the request is never
    signed, and FCM drops it. Edge's Windows service still showed the
    local notification, so the failure looked Chrome-only.
    """
    cleaned = "".join((raw_b64 or "").split())
    if len(_b64url_decode(cleaned)) != 32:
        raise ValueError("VAPID private key must be 32 bytes")
    return cleaned


def _vapid_ready() -> tuple[str, str, str] | None:
    settings = get_settings()
    public_key = (settings.chat_vapid_public_key or "").strip()
    private_key = (settings.chat_vapid_private_key or "").strip()
    subject = (settings.chat_vapid_subject or "").strip() or "mailto:notifications@kostalegal.com"
    if not public_key or not private_key:
        return None
    return public_key, private_key, subject


async def _sender_profile(user_id: int) -> tuple[str, str | None]:
    settings = get_settings()
    secret = (settings.ws_internal_secret or "").strip()
    base = (settings.auth_service_url or "").rstrip("/")
    if not secret or not base:
        return "", None
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            response = await client.get(
                f"{base}/internal/users/by-ids",
                params={"ids": str(int(user_id))},
                headers={"X-Internal-Key": secret},
            )
        if response.status_code >= 400:
            return "", None
        row = response.json().get(str(int(user_id))) or {}
        name = str(row.get("display_name") or "").strip()
        picture = str(row.get("picture") or "").strip()
        if not picture.startswith("https://"):
            picture = ""
        return name, picture or None
    except Exception as exc:
        _log.warning("chat push profile lookup failed: %r", exc)
        return "", None


def _send_one(subscription: dict[str, Any], payload: str, private_key: str, subject: str) -> int | None:
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info=subscription,
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": subject},
            content_encoding="aes128gcm",
            ttl=60 * 60 * 12,
            headers={"Urgency": "high"},
        )
        return None
    except WebPushException as exc:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if status in (404, 410):
            return int(status)
        detail = ""
        if response is not None:
            try:
                detail = (response.text or "")[:300]
            except Exception:
                detail = ""
        _log.warning(
            "web push failed status=%s detail=%s endpoint=%s",
            status,
            detail,
            subscription.get("endpoint", "")[:80],
        )
        return None
    except Exception as exc:
        _log.warning("web push request failed: %r", exc)
        return None


async def deliver_chat_browser_push(
    session: AsyncSession,
    *,
    room_id: int,
    author_user_id: int,
    body: str,
    message_kind: str,
    has_file: bool = False,
    content_type: str | None = None,
) -> None:
    """New-message push to every member except the author and those who muted
    the room: browsers via Web Push (VAPID), iPhones via APNs. Android apps
    keep their own socket open and notify themselves."""
    ready = _vapid_ready()
    apns = apns_credentials()
    if ready is None and apns is None:
        return
    try:
        await _deliver(
            session,
            ready,
            apns,
            room_id=room_id,
            author_user_id=author_user_id,
            body=body,
            message_kind=message_kind,
            has_file=has_file,
            content_type=content_type,
        )
    except Exception as exc:
        _log.warning("chat push skipped: %r", exc)


async def _deliver(
    session: AsyncSession,
    ready: tuple[str, str, str] | None,
    apns: ApnsCredentials | None,
    *,
    room_id: int,
    author_user_id: int,
    body: str,
    message_kind: str,
    has_file: bool,
    content_type: str | None,
) -> None:
    repo = ChatRepository(session)
    room = await repo.get_room(room_id)
    if room is None:
        return
    muted = await repo.muted_user_ids(room_id)
    recipients = [uid for uid in await repo.member_user_ids(room_id) if uid != author_user_id and uid not in muted]
    subscriptions = await repo.push_subscriptions_for_users(recipients) if ready else []
    devices = await repo.device_tokens_for_users(recipients) if apns else []
    if not subscriptions and not devices:
        return
    sender_name, picture = await _sender_profile(author_user_id)
    preview = chat_push_preview(
        body=body,
        message_kind=message_kind,
        has_file=has_file,
        content_type=content_type,
    )
    title, text = chat_push_title_and_body(
        room_type=room.room_type,
        room_title=room.title,
        sender_name=sender_name,
        preview=preview,
    )

    stale_endpoints: list[str] = []
    stale_tokens: list[str] = []
    moved_tokens: dict[str, str] = {}

    async def browsers() -> None:
        if not subscriptions or ready is None:
            return
        _public_key, private_key, subject = ready
        try:
            private_raw = vapid_private_key_raw(private_key)
        except Exception as exc:
            _log.warning("vapid private key is invalid: %r", exc)
            return
        payload = json.dumps(
            {
                "title": title,
                "body": text,
                "image": picture,
                "roomId": int(room_id),
                "url": f"/kosta-daily?room={int(room_id)}",
            },
            ensure_ascii=False,
        )

        async def _one(row) -> str | None:
            status = await asyncio.to_thread(
                _send_one,
                {
                    "endpoint": row.endpoint,
                    "keys": {"p256dh": row.p256dh, "auth": row.auth},
                },
                payload,
                private_raw,
                subject,
            )
            if status in (404, 410):
                return row.endpoint
            return None

        expired = await asyncio.gather(*(_one(row) for row in subscriptions))
        stale_endpoints.extend(endpoint for endpoint in expired if endpoint)

    async def phones() -> None:
        if not devices or apns is None:
            return
        result = await send_apns(
            apns,
            [ApnsTarget(row.token, row.platform) for row in devices],
            room_id=room_id,
            title=title,
            body=text,
        )
        stale_tokens.extend(result.dead)
        moved_tokens.update(result.moved)

    await asyncio.gather(browsers(), phones())
    for endpoint in stale_endpoints:
        await repo.delete_push_subscription_by_endpoint(endpoint)
    await repo.delete_device_tokens(stale_tokens)
    for token, platform in moved_tokens.items():
        await repo.set_device_platform(token, platform)
    if stale_endpoints or stale_tokens or moved_tokens:
        await session.commit()


@job("kosta_daily.chat_push")
async def chat_push_job(**kwargs) -> None:
    async with _factory()() as session:
        await deliver_chat_browser_push(session, **kwargs)


async def queue_chat_browser_push(session: AsyncSession, **kwargs) -> None:
    """Request path: hand the push to the job worker (the message is already saved); without a worker deliver now."""
    if worker_running():
        await defer("kosta_daily.chat_push", **kwargs)
    else:
        await deliver_chat_browser_push(session, **kwargs)
