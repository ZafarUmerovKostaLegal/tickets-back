"""Live updates of Legal Hub: after a task changes, everyone who can see it gets the new card over the
notifications websocket of the gateway, so boards and open cards refresh without polling."""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from office.legal_hub.application.assignees import responsible_ids
from office.legal_hub.application.reviewers import reviewer_ids
from office.legal_hub.infrastructure.config import get_settings
from office.legal_hub.infrastructure.models import LegalHubTaskModel, LegalHubTeamRosterModel, LegalHubTempAccessModel

_log = logging.getLogger(__name__)
_pending: set[asyncio.Task] = set()


def live_url() -> str:
    base = (get_settings().notification_push_url or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base[: -len('/system')]}/live" if base.endswith("/system") else f"{base}/live"


def involved(row: LegalHubTaskModel) -> set[int]:
    return {int(x) for x in (*responsible_ids(row), *reviewer_ids(row), row.created_by_user_id) if x}


async def audience(session: AsyncSession, people: set[int]) -> set[int]:
    """The people themselves plus everyone who shares a team with one of them (same rule as `in_scope`)."""
    out = set(people)
    if not people:
        return out
    today = date.today()
    temps: dict[str, set[int]] = {}
    for grant in await session.scalars(select(LegalHubTempAccessModel)):
        if not grant.revoked and grant.expires_on >= today:
            temps.setdefault(grant.team_id, set()).add(int(grant.user_id))
    for roster in await session.scalars(select(LegalHubTeamRosterModel)):
        team = {int(roster.partner_user_id or 0)}
        team.update(int(x) for x in roster.member_ids or [] if str(x).lstrip("-").isdigit())
        team |= temps.get(roster.team_id, set())
        team.discard(0)
        if team & people:
            out |= team
    out.discard(0)
    return out


async def _post(url: str, secret: str, body: dict) -> None:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(url, json=body, headers={"X-Internal-Key": secret})
        if response.status_code >= 400:
            _log.warning("legal hub live push failed status=%s", response.status_code)
    except Exception as exc:  # noqa: BLE001 — live updates are best effort, polling still catches up
        _log.warning("legal hub live push error err=%s", exc)


def publish(user_ids: set[int], event: dict[str, Any]) -> None:
    """Fire and forget: the response to the user never waits for the push."""
    url = live_url()
    secret = (get_settings().ws_internal_secret or "").strip()
    if not url or not secret or not user_ids:
        return
    body = {"user_ids": sorted(user_ids), "event": {"topic": "legal_hub", **event}}
    try:
        task = asyncio.get_running_loop().create_task(_post(url, secret, body))
    except RuntimeError:
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def task_changed(
    session: AsyncSession,
    row: LegalHubTaskModel,
    *,
    actor_id: int,
    change: str,
    item: dict | None = None,
    extra_people: set[int] | None = None,
) -> None:
    try:
        now = await audience(session, involved(row))
        base = {"kind": "task", "taskId": row.id, "actorId": int(actor_id)}
        publish(now, {**base, "change": change, "item": item})
        if extra_people:
            gone = await audience(session, extra_people) - now
            if gone:
                publish(gone, {**base, "change": "removed", "item": None})
    except Exception:  # noqa: BLE001 — never fail the request because of a live update
        _log.exception("legal hub live update was not sent")
