"""Expense notifications (mail to moderators, partners and authors) run off the request path.

Approve/reject/pay used to await the mail before answering, and each mail waits on the auth service and SMTP with
a 90-second timeout, so one slow SMTP round kept the moderator's dialog spinning. The request now only saves the
status and hands the mail to the Redis job worker (``backend_common.jobs``). Without a worker (no Redis, tests,
scripts) the mail is sent by an in-process task instead, so the answer is still immediate.

Job arguments must be JSON, so the jobs take the expense id and reload the row themselves.
Every handler goes through the existing ``*_safe`` senders, which swallow errors: a failed mail is logged, never
retried, so the queue's at-least-once delivery cannot send the same mail twice.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, Optional

from backend_common.jobs import defer, job, worker_running
from infrastructure.auth_users import fetch_user_by_id
from infrastructure.config import get_settings
from infrastructure.database import async_session_factory
from infrastructure.expense_author_decision_notify import (
    run_author_decision_notification_safe,
    run_employee_reimbursed_notification_safe,
    run_expense_paid_notification_safe,
)
from infrastructure.expense_payment_confirmation_notify import run_payment_confirmation_notification_safe
from infrastructure.repositories import ExpenseRepository

_log = logging.getLogger(__name__)

_inflight: set[asyncio.Task] = set()


def actor_of(user: dict) -> dict[str, Any]:
    """The parts of the acting user the mail shows: plain JSON for the job payload."""
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "display_name": user.get("display_name"),
    }


async def enqueue(name: str, /, **kwargs: Any) -> None:
    """Queue a notification job and return at once."""
    if worker_running():
        try:
            await defer(name, **kwargs)
            return
        except Exception:  # noqa: BLE001 — fall back to an in-process task below
            _log.exception("expense notify: could not queue %s, sending in-process", name)
    handler = _HANDLERS[name]
    task = asyncio.create_task(_guarded(name, handler, kwargs), name=f"expense-notify-{name}")
    _inflight.add(task)
    task.add_done_callback(_inflight.discard)


async def _guarded(name: str, handler, kwargs: dict[str, Any]) -> None:
    try:
        await handler(**kwargs)
    except Exception:  # noqa: BLE001
        _log.exception("expense notify %s failed", name)


async def _load(expense_id: str):
    async with async_session_factory() as session:
        return await ExpenseRepository(session).get_by_id(expense_id, load_children=True)


@job("expenses.author_decision")
async def author_decision_job(
    *,
    authorization: Optional[str],
    author_user_id: int,
    expense_id: str,
    decision: Literal["approved", "rejected", "revision_required"],
    reject_reason: Optional[str] = None,
) -> None:
    await run_author_decision_notification_safe(
        get_settings(),
        authorization=authorization,
        author_user_id=author_user_id,
        expense_id=expense_id,
        decision=decision,
        reject_reason=reject_reason,
    )


@job("expenses.payment_confirmation")
async def payment_confirmation_job(*, authorization: Optional[str], expense_id: str) -> None:
    settings = get_settings()
    row = await _load(expense_id)
    if row is None:
        return
    author_name = None
    try:
        profile = await fetch_user_by_id(
            settings.auth_service_url,
            authorization,
            row.created_by_user_id,
            fallback_bearer=(settings.expense_auth_bearer_for_author_email or "").strip() or None,
        )
        author_name = (profile or {}).get("display_name")
    except Exception:  # noqa: BLE001 — the mail still goes without the author's name
        _log.warning("expense payment confirmation: author profile unavailable expense_id=%s", expense_id)
    await run_payment_confirmation_notification_safe(
        settings,
        expense_id=row.id,
        amount_uzs=row.amount_uzs,
        description=row.description,
        author_name=author_name,
    )


@job("expenses.paid")
async def paid_job(
    *,
    authorization: Optional[str],
    expense_id: str,
    paid_by_user_id: int,
    paid_by_display_name: Optional[str],
    paid_by_email: Optional[str],
    personal_payout: bool,
) -> None:
    settings = get_settings()
    row = await _load(expense_id)
    if row is None:
        return
    await run_expense_paid_notification_safe(
        settings,
        authorization=authorization,
        author_user_id=row.created_by_user_id,
        expense_id=row.id,
        paid_by_user_id=paid_by_user_id,
        paid_by_display_name=paid_by_display_name,
        paid_by_email=paid_by_email,
    )
    if personal_payout:
        await run_employee_reimbursed_notification_safe(
            settings,
            authorization=authorization,
            author_user_id=row.created_by_user_id,
            expense_id=row.id,
            description=row.description,
            amount_uzs=row.amount_uzs,
            expense_date=row.expense_date,
            paid_by_user_id=paid_by_user_id,
            paid_by_display_name=paid_by_display_name,
            paid_by_email=paid_by_email,
        )


@job("expenses.moderation_mail")
async def moderation_mail_job(*, authorization: Optional[str], expense_id: str, actor: dict[str, Any]) -> None:
    from presentation.routes.expenses import _moderation_email_context, _run_moderation_mail

    row = await _load(expense_id)
    if row is None:
        return
    await _run_moderation_mail(_moderation_email_context(row, actor, authorization=authorization))


@job("expenses.partner_recorded_mail")
async def partner_recorded_mail_job(*, authorization: Optional[str], expense_id: str, actor: dict[str, Any]) -> None:
    from presentation.routes.expenses import _moderation_email_context, _run_partner_recorded_mail

    settings = get_settings()
    row = await _load(expense_id)
    if row is None:
        return
    partner_profile = None
    if row.partner_user_id is not None:
        try:
            partner_profile = await fetch_user_by_id(settings.auth_service_url, authorization, row.partner_user_id)
        except Exception:  # noqa: BLE001
            _log.warning("expense partner mail: partner profile unavailable expense_id=%s", expense_id)
    await _run_partner_recorded_mail(
        _moderation_email_context(row, actor, partner_profile=partner_profile, authorization=authorization),
    )


_HANDLERS = {
    "expenses.author_decision": author_decision_job,
    "expenses.payment_confirmation": payment_confirmation_job,
    "expenses.paid": paid_job,
    "expenses.moderation_mail": moderation_mail_job,
    "expenses.partner_recorded_mail": partner_recorded_mail_job,
}
