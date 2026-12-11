

import logging
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from office.todos.infrastructure.config import get_settings
from office.todos.infrastructure.database import get_session
from office.todos.infrastructure.microsoft_graph import (
    create_calendar_event as graph_create_event,
    exchange_code_for_tokens,
    fetch_mailbox_addresses,
    get_authorize_url,
    list_calendars as graph_list_calendars,
    list_calendar_events as graph_list_events,
    probe_mail_access,
    refresh_tokens,
)
from office.todos.infrastructure.models import OutlookCalendarTokenModel
from office.todos.infrastructure.oauth_state import (
    DEFAULT_STATE_MAX_AGE_SECONDS,
    decode_oauth_state,
    decode_oauth_state_bound,
    email_binding,
    encode_oauth_state,
    resolve_oauth_state_secret,
)
from office.todos.infrastructure.repositories import OutlookCalendarTokenRepository
from office.todos.presentation.dependencies import get_current_user, get_current_user_id

router = APIRouter(prefix="/calendar", tags=["calendar"])
_log = logging.getLogger(__name__)


def _oauth_state_secret() -> str:
    settings = get_settings()
    return resolve_oauth_state_secret(
        settings.microsoft_oauth_state_secret,
        settings.microsoft_client_secret,
    )


def _encode_state(user_id: int, email: str | None = None) -> str:
    return encode_oauth_state(user_id, _oauth_state_secret(), bind=email_binding(email))


def _decode_state(state: str, *, max_age_seconds: int = DEFAULT_STATE_MAX_AGE_SECONDS) -> int | None:
    return decode_oauth_state(state, _oauth_state_secret(), max_age_seconds=max_age_seconds)


async def _get_valid_token(
    repo: OutlookCalendarTokenRepository,
    user_id: int,
    session: AsyncSession,
) -> OutlookCalendarTokenModel | None:
    row = await repo.get_by_user_id(user_id)
    if not row:
        return None
    now = datetime.now(timezone.utc)
    if row.expires_at and row.expires_at <= now:
        try:
            refreshed = await refresh_tokens(row.refresh_token)
            await repo.upsert(
                user_id=user_id,
                access_token=refreshed["access_token"],
                refresh_token=refreshed["refresh_token"],
                expires_at=refreshed["expires_at"],
            )
            await session.commit()
            row = await repo.get_by_user_id(user_id)
        except Exception as exc:
            _log.warning(
                "Outlook token refresh failed for user_id=%s: %s — reconnect required",
                user_id,
                exc,
            )
            return None
    access = (row.access_token or "").strip() if row else ""
    if row and (not access or access.startswith("fernet:v1:")):
        _log.warning(
            "Outlook token unreadable for user_id=%s (fernet/decrypt) — reconnect required",
            user_id,
        )
        return None
    return row


@router.get("/connect", summary="Подключение календаря Outlook")
async def calendar_connect(
    user: Annotated[dict, Depends(get_current_user)],
    force_consent: bool = Query(
        False,
        description="Запросить повторное согласие Microsoft (нужно после расширения scopes, напр. Mail.ReadWrite)",
    ),
):

    settings = get_settings()
    cid = (settings.microsoft_client_id or "").strip()
    ruri = (settings.microsoft_redirect_uri or "").strip()
    if not cid or not ruri:
        raise HTTPException(
            status_code=503,
            detail=(
                "Calendar OAuth is not configured: set MICROSOFT_CLIENT_ID and MICROSOFT_REDIRECT_URI "
                "for the todos service (see docker-compose / .env). "
                "MICROSOFT_REDIRECT_URI must be the gateway callback URL, e.g. "
                "http://localhost:1234/api/v1/todos/calendar/callback (not http://localhost:5173/...)."
            ),
        )
    try:
        email = str(user.get("email") or "").strip()
        if not email:
            raise HTTPException(status_code=400, detail="У пользователя нет email — нельзя привязать Outlook")
        state = _encode_state(user["id"], email)
        url = get_authorize_url(state, force_consent=force_consent)
    except ValueError as e:
        _log.warning("calendar connect: invalid OAuth settings: %s", e)
        raise HTTPException(
            status_code=503,
            detail=str(e),
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        _log.exception("calendar connect: unexpected error building authorize URL")
        raise HTTPException(
            status_code=503,
            detail=f"Could not build Microsoft sign-in URL: {e!s}",
        ) from e
    return JSONResponse(content={"url": url})


@router.delete("/disconnect", summary="Отключить Outlook (удалить токены)")
async def calendar_disconnect(
    user_id: Annotated[int, Depends(get_current_user_id)],
    session: AsyncSession = Depends(get_session),
):
    repo = OutlookCalendarTokenRepository(session)
    await repo.delete_by_user_id(user_id)
    await session.commit()
    return JSONResponse(content={"connected": False})


@router.get("/callback", summary="OAuth callback от Microsoft")
async def calendar_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    session: AsyncSession = Depends(get_session),
):

    if error or not code or not state:
        redirect_url = get_settings().calendar_connected_redirect_url or "/"
        return RedirectResponse(url=f"{redirect_url}?calendar=error")
    decoded = decode_oauth_state_bound(state, _oauth_state_secret())
    # The state must pin the hub user's mailbox: otherwise a link minted by one user could store
    # someone else's Outlook tokens (mail + calendar) in that user's account.
    if decoded is None or not decoded[1]:
        redirect_url = get_settings().calendar_connected_redirect_url or "/"
        return RedirectResponse(url=f"{redirect_url}?calendar=error")
    user_id, bind = decoded
    try:
        tokens = await exchange_code_for_tokens(code)
        addresses = await fetch_mailbox_addresses(tokens["access_token"])
    except Exception:
        redirect_url = get_settings().calendar_connected_redirect_url or "/"
        return RedirectResponse(url=f"{redirect_url}?calendar=error")
    if not any(email_binding(a) == bind for a in addresses):
        _log.warning("calendar callback: Microsoft account does not match hub user %s", user_id)
        redirect_url = get_settings().calendar_connected_redirect_url or "/"
        return RedirectResponse(url=f"{redirect_url}?calendar=account_mismatch")
    repo = OutlookCalendarTokenRepository(session)
    await repo.upsert(
        user_id=user_id,
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        expires_at=tokens["expires_at"],
    )
    await session.commit()
    redirect_url = get_settings().calendar_connected_redirect_url or "/"
    return RedirectResponse(url=f"{redirect_url}?calendar=connected")


@router.get("/status", summary="Статус подключения календаря")
async def calendar_status(
    user_id: Annotated[int, Depends(get_current_user_id)],
    session: AsyncSession = Depends(get_session),
):

    try:
        repo = OutlookCalendarTokenRepository(session)
        row = await _get_valid_token(repo, user_id, session)
        if not row:
            return JSONResponse(content={"connected": False, "mailReady": False})
        mail = await probe_mail_access(row.access_token)
        out = {
            "connected": True,
            "mailReady": bool(mail.get("mailReady")),
        }
        reason = mail.get("mailReadyReason")
        if isinstance(reason, str) and reason.strip():
            out["mailReadyReason"] = reason.strip()
        return JSONResponse(content=out)
    except HTTPException:
        raise
    except Exception as e:
        _log.warning("calendar status: DB or query failed: %s", e, exc_info=True)

        return JSONResponse(
            status_code=503,
            content={"connected": False, "mailReady": False, "error": "unavailable", "detail": str(e)[:500]},
        )


class CreateCalendarEventBody(BaseModel):
    subject: str
    start: datetime
    end: datetime
    body: str | None = None


@router.get("/calendars", summary="Список календарей пользователя")
async def list_user_calendars(
    user_id: Annotated[int, Depends(get_current_user_id)],
    session: AsyncSession = Depends(get_session),
):
    try:
        repo = OutlookCalendarTokenRepository(session)
        row = await _get_valid_token(repo, user_id, session)
        if not row:
            raise HTTPException(status_code=403, detail="Calendar not connected")
        if not (row.access_token or "").strip():
            raise HTTPException(status_code=403, detail="Calendar token missing")
        try:
            calendars = await graph_list_calendars(row.access_token)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Calendar API error: {e!s}")
        return {
            "value": [
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or "").strip() or str(item.get("id") or ""),
                }
                for item in calendars
                if item.get("id")
            ],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Error loading calendars") from e


@router.get("/events", summary="Список событий календаря")
async def list_events(
    user_id: Annotated[int, Depends(get_current_user_id)],
    session: AsyncSession = Depends(get_session),
    start: datetime | None = Query(None, description="Начало периода"),
    end: datetime | None = Query(None, description="Конец периода"),
    calendar_id: str | None = Query(None, description="ID календаря (default — основной)"),
):

    try:
        repo = OutlookCalendarTokenRepository(session)
        row = await _get_valid_token(repo, user_id, session)
        if not row:
            raise HTTPException(status_code=403, detail="Calendar not connected")
        if not (row.access_token or "").strip():
            raise HTTPException(status_code=403, detail="Calendar token missing")
        try:
            events = await graph_list_events(
                row.access_token,
                start=start,
                end=end,
                calendar_id=calendar_id,
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Calendar API error: {e!s}")
        return {"value": events}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Error loading calendar events") from e


@router.post("/events", summary="Создание события в календаре")
async def create_event(
    user_id: Annotated[int, Depends(get_current_user_id)],
    body: CreateCalendarEventBody,
    session: AsyncSession = Depends(get_session),
):

    repo = OutlookCalendarTokenRepository(session)
    row = await _get_valid_token(repo, user_id, session)
    if not row:
        raise HTTPException(status_code=403, detail="Calendar not connected")
    try:
        event = await graph_create_event(
            row.access_token,
            subject=body.subject,
            start=body.start,
            end=body.end,
            body=body.body,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Calendar API error: {e}")
    return event
