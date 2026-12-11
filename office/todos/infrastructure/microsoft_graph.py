

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from office.todos.infrastructure.config import get_settings

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
AUTHORIZE_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
SCOPES = ["Calendars.ReadWrite", "Mail.ReadWrite", "User.Read", "offline_access"]


def get_authorize_url(state: str, *, force_consent: bool = False) -> str:

    s = get_settings()
    client_id = (s.microsoft_client_id or "").strip()
    if not client_id:
        raise ValueError(
            "MICROSOFT_CLIENT_ID is empty. Set it in the todos service environment (Azure App Registration → Application ID)."
        )
    redirect_uri = (s.microsoft_redirect_uri or "").strip()
    if not redirect_uri.startswith(("http://", "https://")) or " " in redirect_uri or "\n" in redirect_uri:
        raise ValueError(
            "MICROSOFT_REDIRECT_URI must be a single absolute URL (gateway callback), e.g. "
            "http://localhost:1234/api/v1/todos/calendar/callback — not the Vite dev server (5173). "
            "Must match Azure app «Redirect URIs» exactly."
        )
    scope_parts = [
        "https://graph.microsoft.com/Calendars.ReadWrite",
        "https://graph.microsoft.com/Mail.ReadWrite",
        "https://graph.microsoft.com/User.Read",
        "offline_access",
    ]
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": " ".join(scope_parts),
        "response_mode": "query",
        "state": state,
    }
    if force_consent:
        params["prompt"] = "consent"
    base = AUTHORIZE_URL_TEMPLATE.format(tenant=(s.microsoft_tenant_id or "common").strip())
    return f"{base}?{urlencode(params)}"


async def exchange_code_for_tokens(code: str) -> dict[str, Any]:

    s = get_settings()
    url = TOKEN_URL_TEMPLATE.format(tenant=s.microsoft_tenant_id or "common")
    async with httpx.AsyncClient() as client:
        r = await client.post(
            url,
            data={
                "client_id": s.microsoft_client_id,
                "client_secret": s.microsoft_client_secret,
                "code": code,
                "redirect_uri": s.microsoft_redirect_uri,
                "grant_type": "authorization_code",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    r.raise_for_status()
    data = r.json()
    expires_in = data.get("expires_in", 3600)
    from datetime import timedelta
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or "",
        "expires_at": expires_at,
    }


async def fetch_mailbox_addresses(access_token: str) -> set[str]:
    """Lower-cased mail / UPN of the Microsoft account that owns ``access_token``."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(
            f"{GRAPH_BASE}/me",
            params={"$select": "mail,userPrincipalName"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
    r.raise_for_status()
    data = r.json() or {}
    return {str(data.get(k) or "").strip().lower() for k in ("mail", "userPrincipalName")} - {""}


async def refresh_tokens(refresh_token: str) -> dict[str, Any]:

    s = get_settings()
    url = TOKEN_URL_TEMPLATE.format(tenant=s.microsoft_tenant_id or "common")
    async with httpx.AsyncClient() as client:
        r = await client.post(
            url,
            data={
                "client_id": s.microsoft_client_id,
                "client_secret": s.microsoft_client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    r.raise_for_status()
    data = r.json()
    expires_in = data.get("expires_in", 3600)
    from datetime import timedelta
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token") or refresh_token,
        "expires_at": expires_at,
    }


def _calendar_events_base_path(calendar_id: str | None) -> str:
    cid = (calendar_id or "").strip()
    if cid and cid != "default":
        return f"{GRAPH_BASE}/me/calendars/{cid}"
    return f"{GRAPH_BASE}/me/calendar"


async def list_calendars(access_token: str) -> list[dict[str, Any]]:
    url = f"{GRAPH_BASE}/me/calendars"
    async with httpx.AsyncClient() as client:
        r = await client.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    r.raise_for_status()
    data = r.json()
    return data.get("value", [])


async def list_calendar_events(
    access_token: str,
    start: datetime | None = None,
    end: datetime | None = None,
    calendar_id: str | None = None,
) -> list[dict[str, Any]]:

    base = _calendar_events_base_path(calendar_id)
    if start and end:
        params = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
        }
        query = urlencode(params)
        url = f"{base}/calendarView?{query}"
    else:
        url = f"{GRAPH_BASE}/me/events" if not calendar_id or calendar_id == "default" else f"{base}/events"
    async with httpx.AsyncClient() as client:
        r = await client.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    r.raise_for_status()
    data = r.json()
    return data.get("value", [])


async def create_calendar_event(
    access_token: str,
    subject: str,
    start: datetime,
    end: datetime,
    body: str | None = None,
) -> dict[str, Any]:

    payload = {
        "subject": subject,
        "start": {
            "dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "UTC",
        },
        "end": {
            "dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "UTC",
        },
    }
    if body is not None:
        payload["body"] = {"contentType": "text", "content": body}
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{GRAPH_BASE}/me/events",
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )
    r.raise_for_status()
    return r.json()


async def probe_mail_read_write(access_token: str) -> bool:
    """True if the token can access mail (Mail.ReadWrite)."""
    detail = await probe_mail_access(access_token)
    return bool(detail.get("mailReady"))


def _access_token_has_mail_scope(access_token: str) -> bool | None:
    """Parse JWT ``scp`` when possible. None = could not decode."""
    token = (access_token or "").strip()
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        import base64
        import json

        pad = "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(parts[1] + pad)
        payload = json.loads(raw.decode("utf-8"))
        scp = str(payload.get("scp") or "")
        roles = payload.get("roles") or []
        role_list = roles if isinstance(roles, list) else []
        hay = f" {scp} " + " ".join(str(x) for x in role_list)
        return "Mail.ReadWrite" in hay or "Mail.Send" in hay
    except Exception:
        return None


async def probe_mail_access(access_token: str) -> dict[str, Any]:
    """
    Probe Graph mail access.

    ``mailReadyReason`` when not ready:
    - ``missing_scope`` — token has no Mail.ReadWrite (reconnect / admin consent)
    - ``no_exchange_mailbox`` — M365 without Exchange mailbox / REST disabled (license)
    - ``mail_api_error`` — other Graph failure
    """
    token = (access_token or "").strip()
    if not token:
        return {"mailReady": False, "mailReadyReason": "missing_scope"}
    has_scope = _access_token_has_mail_scope(token)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(
                f"{GRAPH_BASE}/me/mailFolders/drafts",
                headers={"Authorization": f"Bearer {token}"},
                params={"$top": "1", "$select": "id"},
            )
    except Exception:
        return {"mailReady": False, "mailReadyReason": "mail_api_error"}

    if r.status_code == 200:
        return {"mailReady": True, "mailReadyReason": None}

    err_code = ""
    err_msg = ""
    try:
        body = r.json() if r.content else {}
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            err_code = str(err.get("code") or "")
            err_msg = str(err.get("message") or "")
    except Exception:
        err_msg = (r.text or "")[:300]

    blob = f"{err_code} {err_msg}".lower()
    if (
        "mailboxnotenabledforrestapi" in blob
        or "mailbox not enabled" in blob
        or ("restapi" in blob and "mailbox" in blob)
        or "no mailbox" in blob
    ):
        return {"mailReady": False, "mailReadyReason": "no_exchange_mailbox"}

    if has_scope is False or r.status_code in (401, 403):
        return {"mailReady": False, "mailReadyReason": "missing_scope"}

    return {"mailReady": False, "mailReadyReason": "mail_api_error"}


async def create_mail_draft(
    access_token: str,
    *,
    to_email: str,
    subject: str,
    body_html: str | None = None,
    body_text: str | None = None,
    to_name: str | None = None,
    pdf_base64: str | None = None,
    pdf_file_name: str | None = None,
    logo_png_base64: str | None = None,
) -> dict[str, Any]:
    """Create an Outlook draft via Graph (does not send). Returns message with webLink when available."""
    addresses = [part.strip() for part in re.split(r"[;,]", to_email or "") if part.strip()]
    if not addresses or any("@" not in part or " " in part for part in addresses):
        raise ValueError("toEmail is required")
    subj = (subject or "").strip() or "(no subject)"
    html = (body_html or "").strip()
    text = (body_text or "").strip()
    if html:
        body = {"contentType": "HTML", "content": html}
    else:
        body = {"contentType": "Text", "content": text or ""}

    name = (to_name or "").strip()
    recipients: list[dict[str, Any]] = []
    for index, address in enumerate(addresses):
        recipient: dict[str, Any] = {"emailAddress": {"address": address}}
        if name and index == 0 and len(addresses) == 1:
            recipient["emailAddress"]["name"] = name
        recipients.append(recipient)

    payload: dict[str, Any] = {
        "subject": subj,
        "body": body,
        "toRecipients": recipients,
    }

    attachments: list[dict[str, Any]] = []
    logo_b64 = (logo_png_base64 or "").strip()
    if logo_b64:
        if "," in logo_b64 and logo_b64.lower().startswith("data:"):
            logo_b64 = logo_b64.split(",", 1)[1]
        if logo_b64:
            attachments.append({
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": "kosta-legal-logo.png",
                "contentType": "image/png",
                "contentBytes": logo_b64,
                "isInline": True,
                "contentId": "kosta-legal-logo",
            })

    pdf_b64 = (pdf_base64 or "").strip()
    if pdf_b64:
        if "," in pdf_b64 and pdf_b64.lower().startswith("data:"):
            pdf_b64 = pdf_b64.split(",", 1)[1]
        fname = (pdf_file_name or "invoice.pdf").strip() or "invoice.pdf"
        if not fname.lower().endswith(".pdf"):
            fname = f"{fname}.pdf"
        approx_bytes = int(len(pdf_b64) * 3 / 4)
        if approx_bytes > 3_000_000:
            raise ValueError(
                "PDF attachment is too large for Outlook draft upload (max ~3 MB). "
                "Reduce the invoice PDF size or send without embedding."
            )
        attachments.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": fname,
            "contentType": "application/pdf",
            "contentBytes": pdf_b64,
        })
    if attachments:
        payload["attachments"] = attachments

    async with httpx.AsyncClient(timeout=120.0) as client:
        r = await client.post(
            f"{GRAPH_BASE}/me/messages",
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
        )
    if r.status_code in (401, 403):
        detail = ""
        try:
            detail = str((r.json() or {}).get("error", {}).get("message") or "")
        except Exception:
            detail = (r.text or "")[:500]
        raise PermissionError(
            detail
            or "Outlook mail permission missing. Reconnect Outlook calendar to grant Mail.ReadWrite."
        )
    r.raise_for_status()
    return r.json()


def _odata_escape(value: str) -> str:
    return (value or "").replace("'", "''")


async def get_mail_draft_delivery_state(
    access_token: str,
    *,
    message_id: str,
    subject: str | None = None,
    created_after_iso: str | None = None,
) -> dict[str, Any]:
    """
    Track whether an Outlook draft was sent or discarded.

    Returns ``state``: ``pending`` | ``sent`` | ``missing``.
    ``missing`` means the draft id is gone; caller should keep polling briefly
    then treat prolonged missing (no Sent Items hit) as discarded.
    """
    token = (access_token or "").strip()
    mid = (message_id or "").strip()
    if not token or not mid:
        raise ValueError("messageId is required")

    headers = {"Authorization": f"Bearer {token}"}
    mid_q = quote(mid, safe="")
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(
            f"{GRAPH_BASE}/me/messages/{mid_q}",
            headers=headers,
            params={"$select": "id,isDraft,sentDateTime,subject"},
        )
        if r.status_code == 200:
            data = r.json() if r.content else {}
            is_draft = bool(data.get("isDraft", True))
            sent_at = data.get("sentDateTime")
            if (not is_draft) or sent_at:
                return {"state": "sent", "isDraft": False, "sentDateTime": sent_at}
            return {"state": "pending", "isDraft": True, "sentDateTime": None}

        if r.status_code not in (404, 410):
            detail = ""
            try:
                detail = str((r.json() or {}).get("error", {}).get("message") or "")
            except Exception:
                detail = (r.text or "")[:500]
            if r.status_code in (401, 403):
                raise PermissionError(
                    detail
                    or "Outlook mail permission missing. Reconnect Outlook calendar to grant Mail.ReadWrite."
                )
            r.raise_for_status()

        subj = (subject or "").strip()
        if not subj:
            return {"state": "missing", "isDraft": None, "sentDateTime": None}

        filt = f"subject eq '{_odata_escape(subj)}'"
        created_after = (created_after_iso or "").strip()
        if created_after:
            filt = f"{filt} and sentDateTime ge {created_after}"

        sr = await client.get(
            f"{GRAPH_BASE}/me/mailFolders/sentitems/messages",
            headers=headers,
            params={
                "$top": "5",
                "$select": "id,sentDateTime,subject",
                "$orderby": "sentDateTime desc",
                "$filter": filt,
            },
        )
        if sr.status_code in (401, 403):
            detail = ""
            try:
                detail = str((sr.json() or {}).get("error", {}).get("message") or "")
            except Exception:
                detail = (sr.text or "")[:500]
            raise PermissionError(
                detail
                or "Outlook mail permission missing. Reconnect Outlook calendar to grant Mail.ReadWrite."
            )
        if sr.status_code >= 400:
            return {"state": "missing", "isDraft": None, "sentDateTime": None}

        items = (sr.json() or {}).get("value") or []
        if isinstance(items, list) and len(items) > 0:
            first = items[0] if isinstance(items[0], dict) else {}
            return {
                "state": "sent",
                "isDraft": False,
                "sentDateTime": first.get("sentDateTime"),
            }
        return {"state": "missing", "isDraft": None, "sentDateTime": None}
