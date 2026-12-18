from __future__ import annotations

import html
import logging
from email.message import EmailMessage

import aiosmtplib
import httpx
from office.legal_hub.infrastructure.config import Settings, get_settings

from backend_common.jobs import job

_log = logging.getLogger("legal_hub.mail")


def smtp_ready(settings: Settings) -> bool:
    return bool((settings.smtp_host or "").strip() and (settings.smtp_user or "").strip() and (settings.smtp_password or "").strip())


def _display(user: dict) -> str:
    for key in ("display_name", "name", "email"):
        value = user.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return str(user.get("id", ""))


async def _profile(settings: Settings, authorization: str, user_id: int) -> dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            f"{settings.auth_service_url.rstrip('/')}/users/{user_id}/public",
            headers={"Authorization": authorization},
        )
    if response.status_code >= 400:
        return {}
    data = response.json()
    return data if isinstance(data, dict) else {}


async def _send(settings: Settings, *, to: str, subject: str, text: str) -> None:
    message = EmailMessage()
    message["From"] = (settings.mail_from or settings.smtp_user).strip()
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(f"<p>{html.escape(text).replace(chr(10), '<br>')}</p>", subtype="html")
    await aiosmtplib.send(
        message,
        hostname=settings.smtp_host.strip(),
        port=int(settings.smtp_port),
        username=settings.smtp_user.strip(),
        password=settings.smtp_password,
        start_tls=bool(settings.smtp_use_tls),
    )


async def _push(settings: Settings, *, recipient_user_id: int, title: str, description: str, kind: str) -> bool:
    """In-app notification (the bell in the Hub header), delivered live over the notifications websocket."""
    secret = (settings.ws_internal_secret or "").strip()
    if not secret:
        _log.warning("legal hub notify skipped: WS_INTERNAL_SECRET is empty")
        return False
    urls = [url for url in ((settings.notification_push_url or "").strip(),) if url]
    service = (settings.notifications_service_url or "").strip().rstrip("/")
    if service and f"{service}/notifications/system" not in urls:
        urls.append(f"{service}/notifications/system")
    body = {
        "recipient_user_id": int(recipient_user_id),
        "title": title[:500],
        "description": description[:2000],
        "notification_type": f"legal_hub_{kind}"[:64],
    }
    async with httpx.AsyncClient(timeout=8.0) as client:
        for url in urls:
            try:
                response = await client.post(url, json=body, headers={"X-Internal-Key": secret})
            except Exception as exc:  # noqa: BLE001 — try the next endpoint
                _log.warning("legal hub notify error url=%s err=%s", url, exc)
                continue
            if response.status_code < 400:
                return True
            _log.warning("legal hub notify failed url=%s status=%s", url, response.status_code)
    return False


def task_message(kind: str, *, who: str, title: str, project: str, due_on: str | None) -> tuple[str, str]:
    """Subject and body (without the link) of a task notification."""
    when = f"\nСрок: {due_on}" if due_on else ""
    matter = f"\nПроект: {project}" if project else ""
    if kind == "comment":
        return f"Комментарий к задаче: {title}", f"{who} написал в задаче «{title}».{matter}"
    if kind == "review":
        return f"Задача на проверке: {title}", f"{who} отправил вам на проверку задачу «{title}».{matter}{when}"
    if kind == "returned":
        return f"Задача возвращена на доработку: {title}", f"{who} вернул(а) вам задачу «{title}» на доработку.{matter}{when}"
    if kind == "approved":        return f"Работа принята: {title}", f"{who} принял(а) вашу работу по задаче «{title}».{matter}"
    if kind == "reminder":
        return f"Напоминание по задаче: {title}", f"{who} напоминает вам о задаче «{title}».{matter}{when}"
    if kind == "dates":
        extra = f"\n{due_on}" if due_on else ""
        return f"Изменены сроки: {title}", f"{who} изменил сроки задачи «{title}».{matter}{extra}"
    return f"Новая задача: {title}", f"{who} назначил вам задачу «{title}».{matter}{when}"


async def notify_assignee(
    settings: Settings,
    *,
    authorization: str,
    assignee_user_id: int,
    actor: dict,
    title: str,
    project: str,
    due_on: str | None,
    kind: str,
) -> None:
    if assignee_user_id <= 0 or int(actor.get("id") or 0) == assignee_user_id:
        return
    subject, text = task_message(kind, who=_display(actor), title=title, project=project, due_on=due_on)
    try:
        await _push(settings, recipient_user_id=assignee_user_id, title=subject, description=text, kind=kind)
    except Exception:
        _log.exception("legal hub in-app notification was not sent")
    if not smtp_ready(settings) or not authorization:
        return
    try:
        profile = await _profile(settings, authorization, assignee_user_id)
        email = str(profile.get("email") or "").strip()
        if not email or "@" not in email:
            return
        link = f"{settings.public_app_url.rstrip('/')}/legal-hub"
        await _send(settings, to=email, subject=subject, text=f"{text}\n\n{link}")
    except Exception:
        _log.exception("legal hub mail was not sent")


def public_actor(user: dict) -> dict:
    """The acting user for a queued notification, without the bearer token."""
    return {key: value for key, value in user.items() if key != "authorization"}


@job("legal_hub.notify_assignee")
async def notify_assignee_job(**kwargs) -> None:
    await notify_assignee(get_settings(), **kwargs)
