

from __future__ import annotations

import json
import uuid
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

from fastapi import HTTPException
from sqlalchemy import and_, inspect as orm_inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from application.duplicate_time_entries import deduplicate_entries_for_report
from application.entry_pricing import (
    _billable_amount_for_entry,
    _billable_rate_for_entry,
    billable_amount_respecting_package,
)
from application.invoice_fx import (
    FxRateBook,
    convert_expense_amount,
    convert_or_same,
    load_fx_rate_book,
)
from application.package_billing import (
    compute_entry_splits_for_project_entries,
    is_hour_package_project,
    month_key,
    package_fee_description,
    package_fee_x,
    package_hours_n,
)
from application.partner_confirmed_invoice_preview import PartnerInvoicePreview
from application.partner_snapshot_invoice_preview import (
    resolve_partner_invoice_preview,
)
from application.money_amounts import money_product_hours_rate, to_decimal
from application.time_rounding import invoice_hours_for_billing, invoice_rate_for_billing
from application.task_billing import is_flat_fee_task
from application.partner_report_confirmation_service import (
    ensure_fully_confirmed_partner_period_or_403,
)
from application.report_builder import (
    _fetch_expense_report_data,
    _load_user_rates,
)
from application.report_builder import _d as dec
from infrastructure.models import (
    TimeEntryModel,
    TimeManagerClientModel,
    TimeManagerClientProjectModel,
    TimeManagerClientTaskModel,
)
from infrastructure.models_invoices import (
    InvoiceAuditLogModel,
    InvoiceLineItemModel,
    InvoiceModel,
    InvoicePaymentModel,
)
from infrastructure.repositories import ClientProjectRepository, ClientTaskRepository
from infrastructure.repository_invoices import InvoiceRepository
from infrastructure.repository_shared import _now_utc


_INVOICABLE_EXPENSE_STATUSES = frozenset({"approved", "paid", "closed"})

_Q4 = Decimal("0.0001")

def _money4(v: object) -> Decimal:
    return to_decimal(v).quantize(_Q4, rounding=ROUND_HALF_UP)


def _compute_totals(
    subtotal_lines: object,
    discount_percent: object | None,
    tax_percent: object | None,
    tax2_percent: object | None,
) -> tuple[Decimal, Decimal, Decimal]:

    sub = _money4(subtotal_lines)
    dp = to_decimal(discount_percent)
    t1 = to_decimal(tax_percent)
    t2 = to_decimal(tax2_percent)
    disc = _money4(sub * dp / Decimal(100))
    after = _money4(sub - disc)
    tax_amt = _money4(after * t1 / Decimal(100) + after * t2 / Decimal(100))
    total = _money4(after + tax_amt)
    return disc, tax_amt, total


def bank_commission_of(inv: InvoiceModel) -> Decimal:
    """Bank fee withheld from the client's payment; it counts towards settling the invoice."""
    raw = getattr(inv, "bank_commission", None)
    return _money4(raw) if raw is not None else Decimal(0)


def invoice_balance(inv: InvoiceModel, paid: Decimal | None = None) -> Decimal:
    """What the client still owes: total minus payments minus the bank fee."""
    received = _money4(paid) if paid is not None else _money4(inv.amount_paid or 0)
    return _money4(inv.total_amount - received - bank_commission_of(inv))


def effective_invoice_status(
    inv: InvoiceModel,
    *,
    today: date | None = None,
    amount_paid_override: Decimal | None = None,
) -> str:

    today = today or date.today()
    paid = _money4(amount_paid_override) if amount_paid_override is not None else _money4(inv.amount_paid)
    if inv.status == "canceled":
        return "canceled"
    if inv.status == "client_paid":
        return "paid"
    if inv.status in _REGISTRY_NOTE_STATUSES:
        return inv.status
    bal = invoice_balance(inv, paid)
    if inv.total_amount > 0 and bal <= 0:
        return "paid"
    if inv.status == "paid":
        return "paid"
    if (paid > 0 or bank_commission_of(inv) > 0) and bal > 0:
        base = "partial_paid"
    else:
        base = inv.status
    if base in ("sent", "viewed", "partial_paid") and inv.due_date < today and bal > 0:
        return "overdue"
    return base


def _require_draft(inv: InvoiceModel) -> None:
    if inv.status != "draft":
        raise HTTPException(status_code=400, detail="Изменять можно только счёт в статусе draft")


def _require_not_canceled(inv: InvoiceModel) -> None:
    if inv.status == "canceled":
        raise HTTPException(status_code=400, detail="Счёт отменён")


async def _audit(
    session: AsyncSession,
    repo: InvoiceRepository,
    invoice_id: str,
    action: str,
    actor_id: int,
    detail: dict | None = None,
) -> None:
    repo.add_audit(
        InvoiceAuditLogModel(
            invoice_id=invoice_id,
            action=action,
            detail=json.dumps(detail, ensure_ascii=False, default=str) if detail else None,
            actor_auth_user_id=actor_id,
            created_at=_now_utc(),
        )
    )


async def _invoice_lines_for_totals(session: AsyncSession, inv: InvoiceModel) -> list[InvoiceLineItemModel]:
    await session.flush()
    rows = list(
        (
            await session.execute(
                select(InvoiceLineItemModel)
                .where(InvoiceLineItemModel.invoice_id == inv.id)
                .order_by(InvoiceLineItemModel.sort_order, InvoiceLineItemModel.id)
            )
        ).scalars().all()
    )
    if rows:
        return rows
    return sorted(list(inv.line_items or []), key=lambda x: (x.sort_order, x.id))


async def _recalc_invoice_from_lines(session: AsyncSession, inv: InvoiceModel) -> None:
    lines = await _invoice_lines_for_totals(session, inv)
    subtotal = _money4(sum((_money4(x.line_total) for x in lines), Decimal(0)))
    disc_amt, tax_amt, total = _compute_totals(
        subtotal, inv.discount_percent, inv.tax_percent, inv.tax2_percent,
    )
    inv.subtotal = subtotal
    inv.discount_amount = disc_amt
    inv.tax_amount = tax_amt
    manual = getattr(inv, "manual_total_amount", None)
    inv.total_amount = _money4(manual) if manual is not None else total
    inv.updated_at = _now_utc()
    paid = await InvoiceRepository(session).sum_payments(inv.id)
    inv.amount_paid = _money4(paid)
    _sync_payment_status(inv)


_EMPTY_INVOICE_TOTAL = Decimal("0.01")


async def _cancel_empty_partner_invoices(
    session: AsyncSession,
    *,
    actor_auth_user_id: int,
    partner_confirmation_request_id: str | None,
    project_id: str | None,
    date_from: date | None,
    date_to: date | None,
) -> None:
    """Empty partner drafts lock time entries as 'already invoiced' and keep showing 0.00."""
    req = (partner_confirmation_request_id or "").strip()
    pid = (project_id or "").strip()
    match: list[Any] = []
    if req:
        match.append(InvoiceModel.partner_confirmation_request_id == req)
    if pid and date_from is not None and date_to is not None:
        match.append(
            and_(
                InvoiceModel.project_id == pid,
                InvoiceModel.partner_billing_period_from == date_from,
                InvoiceModel.partner_billing_period_to == date_to,
            )
        )
    if not match:
        return
    rows = list(
        (
            await session.execute(
                select(InvoiceModel).where(
                    and_(InvoiceModel.status != "canceled", or_(*match))
                )
            )
        ).scalars().all()
    )
    now = _now_utc()
    repo = InvoiceRepository(session)
    for inv in rows:
        if _money4(inv.total_amount) > _EMPTY_INVOICE_TOTAL:
            continue
        if _money4(inv.amount_paid) > 0:
            continue
        inv.status = "canceled"
        inv.canceled_at = now
        inv.updated_at = now
        await _audit(session, repo, inv.id, "canceled", actor_auth_user_id, {"reason": "empty_partner_rebuild"})
    if rows:
        await session.flush()


def _sync_payment_status(inv: InvoiceModel) -> None:
    if inv.status == "canceled" or inv.status == "draft":
        return
    bal = invoice_balance(inv)
    if inv.total_amount > 0 and bal <= 0:
        inv.status = "paid"
    elif inv.amount_paid > 0 or bank_commission_of(inv) > 0:
        inv.status = "partial_paid"


def sync_payment_status(inv: InvoiceModel) -> None:
    """Recompute paid / partly paid after the bank fee changed. Only plain payment states are touched;
    draft, canceled and the manual registry statuses stay as they are."""
    if inv.status not in ("sent", "viewed", "overdue", "partial_paid", "paid"):
        return
    if inv.total_amount > 0 and invoice_balance(inv) <= 0:
        inv.status = "paid"
    elif _money4(inv.amount_paid or 0) > 0 or bank_commission_of(inv) > 0:
        inv.status = "partial_paid"
    elif inv.status in ("partial_paid", "paid"):
        inv.status = "viewed" if inv.viewed_at is not None else "sent"


def outdated_pdf_total(inv: InvoiceModel) -> Decimal | None:
    """The total still printed in the invoice PDF when it differs from the invoice, otherwise None."""
    printed = getattr(inv, "pdf_total_amount", None)
    if printed is None or _money4(printed) == _money4(inv.total_amount):
        return None
    return _money4(printed)


def set_invoice_total(inv: InvoiceModel, total: Decimal) -> None:
    """Replace the invoice total by hand. Lines and payments stay; balance and paid status follow the new total."""
    if getattr(inv, "pdf_total_amount", None) is None:
        inv.pdf_total_amount = inv.total_amount
    inv.manual_total_amount = total
    inv.total_amount = total
    sync_payment_status(inv)
    inv.updated_at = _now_utc()


def format_invoice_total_display(amount: Decimal, currency: str) -> str:
    """Match FE formatTimeReportAmount: ``USD 1,234.56``."""
    cur = (currency or "USD").strip().upper()[:10] or "USD"
    n = _money4(Decimal(str(amount)))
    neg = n < 0
    abs_n = abs(n)
    whole, frac = f"{abs_n:.2f}".split(".")
    parts: list[str] = []
    while whole:
        parts.insert(0, whole[-3:])
        whole = whole[:-3]
    num = ",".join(parts) + "." + frac
    return f"−{cur} {num}" if neg else f"{cur} {num}"


_FIXED_FEE_LINE_KIND = "fixed_fee"
_DEFAULT_FIXED_FEE_DESCRIPTION = "Fixed amount"


def _refresh_cover_after_fixed_fee(
    inv: InvoiceModel,
    *,
    fee_display: str | None,
    removed_display: str | None,
) -> None:
    """Keep the saved cover total aligned with the invoice. The fixed fee stays in that total, not in EXTRA EXPENSES."""
    cur = (inv.currency or "USD").strip().upper()[:10] or "USD"
    total_fmt = format_invoice_total_display(inv.total_amount, cur)
    doc = _parse_document_overrides_json(getattr(inv, "document_overrides_json", None)) or {"v": 1}
    if not isinstance(doc, dict):
        doc = {"v": 1}
    cover = dict(doc.get("cover") or {})
    old_total = cover.get("totalFormatted")
    if isinstance(old_total, str) and old_total and old_total != total_fmt:
        for key in ("invoiceParagraphOverride", "introParagraphOverride"):
            text = cover.get(key)
            if isinstance(text, str) and old_total in text:
                cover[key] = text.replace(old_total, total_fmt)
    cover["totalFormatted"] = total_fmt
    legal = dict(doc.get("legal") or {})
    current = legal.get("extraExpensesAmount")
    if (fee_display and current == fee_display) or (removed_display and current == removed_display):
        legal["extraExpensesAmount"] = format_invoice_total_display(Decimal(0), cur)
    doc["v"] = 1
    doc["cover"] = cover
    if legal:
        doc["legal"] = legal
    inv.document_overrides_json = _serialize_document_overrides(doc)


async def _sync_fixed_fee_line(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    amount: Decimal | None,
    description: str | None,
) -> tuple[bool, str | None]:
    """Upsert or remove the single hours-plus-fee line. Amount is invoice currency."""
    await session.refresh(inv, ["line_items"])
    existing = [li for li in list(inv.line_items or []) if (li.line_kind or "") == _FIXED_FEE_LINE_KIND]
    cur = (inv.currency or "USD").strip().upper()[:10] or "USD"
    removed_display = None
    if existing:
        removed_display = format_invoice_total_display(existing[0].line_total, cur)
    fee = _money4(amount) if amount is not None else Decimal(0)
    if fee <= 0:
        if not existing:
            return False, None
        for li in existing:
            await session.delete(li)
        return True, removed_display
    desc = (description or "").strip()
    if not desc and existing:
        desc = (existing[0].description or "").strip()
    if not desc:
        desc = _DEFAULT_FIXED_FEE_DESCRIPTION
    desc = desc[:2000]
    if (
        len(existing) == 1
        and _money4(existing[0].line_total) == fee
        and (existing[0].description or "") == desc
    ):
        return False, None
    if existing:
        li = existing[0]
        li.description = desc
        li.quantity = Decimal(1)
        li.unit_amount = fee
        li.line_total = fee
        li.source_currency = None
        li.source_amount = None
        li.fx_rate = None
        for extra in existing[1:]:
            await session.delete(extra)
        return True, removed_display
    sort_order = 0
    for li in inv.line_items or []:
        sort_order = max(sort_order, int(li.sort_order or 0) + 1)
    repo.add_line(
        InvoiceLineItemModel(
            id=str(uuid.uuid4()),
            invoice_id=inv.id,
            sort_order=sort_order,
            line_kind=_FIXED_FEE_LINE_KIND,
            description=desc[:2000],
            quantity=Decimal(1),
            unit_amount=fee,
            line_total=fee,
            time_entry_id=None,
            expense_request_id=None,
        )
    )
    return True, None


async def _apply_extra_fixed_fee(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    proj: TimeManagerClientProjectModel | None,
    fx_book: FxRateBook | None,
    *,
    specified: bool,
    amount: Decimal | None,
    description: str | None,
) -> None:
    """Add the project exception after hour lines, so the partner total check still matches hours."""
    if specified:
        fee: Decimal | None = _money4(amount) if amount is not None else Decimal(0)
        desc = description
    else:
        raw = getattr(proj, "extra_fixed_fee_amount", None) if proj is not None else None
        if raw is None or _money4(raw) <= 0:
            return
        project_ccy = (getattr(proj, "currency", None) or inv.currency or "USD").strip().upper()[:10] or "USD"
        inv_ccy = (inv.currency or "USD").strip().upper()[:10] or "USD"
        book = fx_book or await load_fx_rate_book(session)
        conv = convert_or_same(book, _money4(raw), project_ccy, inv_ccy, inv.issue_date)
        fee = conv.converted_amount
        desc = description if (description or "").strip() else getattr(proj, "extra_fixed_fee_description", None)
    changed, removed_display = await _sync_fixed_fee_line(session, repo, inv, fee, desc)
    if not changed:
        return
    await session.flush()
    await _recalc_invoice_from_lines(session, inv)
    fee_display = None
    if fee is not None and fee > 0:
        fee_display = format_invoice_total_display(fee, inv.currency or "USD")
    _refresh_cover_after_fixed_fee(inv, fee_display=fee_display, removed_display=removed_display)


def last_day_of_previous_month(on: date) -> date:
    """CBU rate date for custom billed invoices: last day of month before issue date."""
    y, m = on.year, on.month
    if m == 1:
        return date(y - 1, 12, 31)
    last = monthrange(y, m - 1)[1]
    return date(y, m - 1, last)


def resolve_billed_amount_fx_display(
    book: FxRateBook,
    *,
    billed_amount: Decimal,
    currency: str,
    issue_date: date | None,
) -> dict[str, Any]:
    """Alt amount (usually USD) + FX fields for legal invoice dual total.

    Rate date = last day of the previous month relative to issue_date (CBU).
    Always quotes against USD: ``1 USD = X QUOTE``.
    """
    inv_ccy = (currency or "USD").strip().upper()[:10] or "USD"
    billed = _money4(billed_amount)
    if issue_date is None:
        return {}
    rate_date = last_day_of_previous_month(issue_date)
    try:
        if inv_ccy == "USD":
            conv = convert_or_same(book, billed, "USD", "UZS", rate_date)
            quote_ccy = "UZS"
            rate = conv.fx_rate
            alt_fmt = format_invoice_total_display(conv.converted_amount, quote_ccy)
            source_ccy, source_amt = "USD", billed
        else:
            to_usd = convert_or_same(book, billed, inv_ccy, "USD", rate_date)
            rate = book.rate("USD", inv_ccy, rate_date)
            quote_ccy = inv_ccy
            alt_fmt = format_invoice_total_display(to_usd.converted_amount, "USD")
            source_ccy, source_amt = "USD", to_usd.converted_amount
    except HTTPException:
        return {}
    except Exception:
        return {}
    if rate is None or rate <= 0:
        return {}
    rate_disp = format(to_decimal(rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")
    rate_disp = rate_disp.rstrip("0").rstrip(".") if "." in rate_disp else rate_disp
    return {
        "fxAltAmountFormatted": alt_fmt,
        "fxBaseCurrency": "USD",
        "fxQuoteCurrency": quote_ccy,
        "fxRate": rate_disp,
        "fxRateDate": rate_date.isoformat(),
        "lineSourceCurrency": source_ccy,
        "lineSourceAmount": source_amt,
        "lineFxRate": rate,
    }


def build_billed_amount_document_overrides(
    *,
    billed_amount: Decimal,
    currency: str,
    service_description: str | None = None,
    service_lines: list[tuple[str, Decimal]] | None = None,
    fx: dict[str, Any] | None = None,
    expenses_amount: Decimal = Decimal(0),
) -> dict[str, Any]:
    """Legal-page-only pack + service line(s) + total matching billed amount (+ billed project expenses)."""
    total_fmt = format_invoice_total_display(billed_amount + expenses_amount, currency)
    rows: list[tuple[str, Decimal]] = []
    if service_lines:
        for desc_raw, amt in service_lines:
            desc = (desc_raw or "").strip()
            if not desc:
                continue
            rows.append((desc[:2000], _money4(amt)))
    if not rows:
        desc = (service_description or "").strip()
        if desc:
            rows.append((desc[:2000], _money4(billed_amount)))
    legal: dict[str, Any] = {}
    if expenses_amount > 0:
        legal["extraExpensesAmount"] = format_invoice_total_display(expenses_amount, currency)
    if rows:
        legal["serviceDescriptionLine"] = rows[0][0]
        legal["serviceLines"] = [
            {
                "description": d,
                "amountFormatted": format_invoice_total_display(a, currency),
            }
            for d, a in rows
        ]
    if fx:
        for key in (
            "fxAltAmountFormatted",
            "fxBaseCurrency",
            "fxQuoteCurrency",
            "fxRate",
            "fxRateDate",
        ):
            val = fx.get(key)
            if val is not None and str(val).strip() != "":
                legal[key] = val
    out: dict[str, Any] = {
        "v": 1,
        "includedPageKeys": ["invoice"],
        "cover": {"totalFormatted": total_fmt},
    }
    if legal:
        out["legal"] = legal
    return out


async def _apply_billed_amount_override(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    *,
    billed_amount: Decimal,
    service_description: str | None,
    sort_order: int,
    fx_book: FxRateBook | None = None,
    service_lines: list[tuple[str, Decimal]] | None = None,
    includes_expenses: bool = False,
) -> int:
    """Zero money on time lines; keep project expenses billed on top (unless the billed sum already
    includes them — then they are zeroed like time); add manual billed line(s); set document overrides."""
    await session.flush()
    await session.refresh(inv, ["line_items"])
    inv_ccy = (inv.currency or "USD").strip().upper()[:10] or "USD"
    expenses_amount = Decimal(0)
    for ln in list(inv.line_items or []):
        if (ln.line_kind or "") == "expense" and ln.expense_request_id and not includes_expenses:
            expenses_amount += _money4(Decimal(str(ln.line_total or 0)))
            continue
        worked = _money4(Decimal(str(ln.line_total or 0)))
        if worked > 0:
            ln.source_amount = worked
            ln.source_currency = inv_ccy
        ln.unit_amount = Decimal(0)
        ln.line_total = Decimal(0)

    billed = _money4(billed_amount)
    rows: list[tuple[str, Decimal]] = []
    if service_lines:
        for desc_raw, amt in service_lines:
            desc = (desc_raw or "").strip()
            if not desc:
                continue
            rows.append((desc[:2000], _money4(amt)))
    if not rows:
        desc = (service_description or "").strip() or "Legal services"
        rows.append((desc[:2000], billed))

    book = fx_book or await load_fx_rate_book(session)
    issue = inv.issue_date if isinstance(inv.issue_date, date) else None
    fx = resolve_billed_amount_fx_display(
        book,
        billed_amount=billed,
        currency=inv_ccy,
        issue_date=issue,
    )
    for idx, (desc, line_amt) in enumerate(rows):
        line_kwargs: dict[str, Any] = {}
        # Put FX alternate on the first presentation line only.
        if idx == 0 and fx.get("lineSourceCurrency") and fx.get("lineSourceAmount") is not None:
            line_kwargs["source_currency"] = str(fx["lineSourceCurrency"])
            line_kwargs["source_amount"] = _money4(Decimal(str(fx["lineSourceAmount"])))
            if fx.get("lineFxRate") is not None:
                line_kwargs["fx_rate"] = Decimal(str(fx["lineFxRate"]))
        repo.add_line(
            InvoiceLineItemModel(
                id=str(uuid.uuid4()),
                invoice_id=inv.id,
                sort_order=sort_order,
                line_kind="manual",
                description=desc,
                quantity=Decimal(1),
                unit_amount=line_amt,
                line_total=line_amt,
                time_entry_id=None,
                expense_request_id=None,
                **line_kwargs,
            )
        )
        sort_order += 1
    inv.document_overrides_json = _serialize_document_overrides(
        build_billed_amount_document_overrides(
            billed_amount=billed,
            currency=inv_ccy,
            service_description=rows[0][0],
            service_lines=rows,
            fx=fx or None,
            expenses_amount=_money4(expenses_amount),
        )
    )
    return sort_order


_DEFERRED_PARTNER_STATUSES = frozenset({"fully_confirmed", "pending_partners"})


async def _deferred_partner_request_id(
    session: AsyncSession,
    *,
    project_id: str,
    date_from: date,
    date_to: date,
    partner_confirmation_request_id: str | None,
    defer: bool,
) -> str | None:
    """Id заявки, если счёт можно выпустить до оставшихся подписей. None — обычный шлюз."""
    if not defer:
        return None
    from infrastructure.repository_partner_report_confirmations import (
        PartnerReportConfirmationRepository,
    )

    repo = PartnerReportConfirmationRepository(session)
    rid = (partner_confirmation_request_id or "").strip()
    if rid:
        req = await repo.get_request_by_id(rid, load_signatures=False)
        status = (getattr(req, "status", None) or "").strip() if req is not None else ""
        if (
            req is not None
            and (req.project_id or "").strip() == (project_id or "").strip()
            and req.date_from <= date_from
            and req.date_to >= date_to
            and status in _DEFERRED_PARTNER_STATUSES
        ):
            return req.id
    covering = await repo.find_submitted_covering_project_period(project_id, date_from, date_to)
    if covering is None:
        return None
    return covering.id


def restrict_partner_preview_to_selected_ids(
    preview: PartnerInvoicePreview,
    *,
    time_entry_ids: list[str] | None,
    expense_ids: list[str] | None,
) -> None:
    """Keep only the time/expense lines the user ticked on the create form."""
    if time_entry_ids is None and expense_ids is None:
        return
    time_set = {str(i).strip() for i in time_entry_ids if str(i).strip()} if time_entry_ids is not None else None
    exp_set = {str(i).strip() for i in expense_ids if str(i).strip()} if expense_ids is not None else None
    kept: list[Any] = []
    time_total = Decimal(0)
    expense_total = Decimal(0)
    for ln in preview.lines:
        tid = (ln.time_entry_id or "").strip() or None
        eid = (ln.expense_request_id or "").strip() or None
        if tid:
            if time_set is not None and tid not in time_set:
                continue
            kept.append(ln)
            time_total += _money4(ln.line_total)
            continue
        if eid:
            if exp_set is not None and eid not in exp_set:
                continue
            kept.append(ln)
            expense_total += _money4(ln.line_total)
            continue
        kept.append(ln)
    preview.lines = kept
    if time_set is not None:
        preview.time_entry_ids = [i for i in preview.time_entry_ids if i in time_set]
    if exp_set is not None:
        preview.expense_ids = [i for i in preview.expense_ids if i in exp_set]
    preview.time_subtotal = _money4(time_total)
    preview.expense_subtotal = _money4(expense_total)
    preview.expected_subtotal = _money4(time_total + expense_total)


async def create_invoice(
    session: AsyncSession,
    *,
    actor_auth_user_id: int,
    client_id: str,
    project_id: str | None,
    issue_date: date,
    due_date: date,
    currency: str | None,
    tax_percent: Decimal | None,
    tax2_percent: Decimal | None,
    discount_percent: Decimal | None,
    client_note: str | None,
    internal_note: str | None,
    lines: list[dict[str, Any]] | None,
    time_entry_ids: list[str] | None,
    expense_ids: list[str] | None,
    partner_billing_period_from: date | None = None,
    partner_billing_period_to: date | None = None,
    invoice_number: str | None = None,
    partner_confirmation_request_id: str | None = None,
    billed_amount: Decimal | None = None,
    service_description: str | None = None,
    billed_service_lines: list[tuple[str, Decimal]] | None = None,
    billed_includes_expenses: bool = False,
    defer_partner_confirmation: bool = False,
    extra_fixed_fee_amount: Decimal | None = None,
    extra_fixed_fee_description: str | None = None,
    extra_fixed_fee_specified: bool = False,
) -> InvoiceModel:
    repo = InvoiceRepository(session)
    client = await session.get(TimeManagerClientModel, client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Клиент не найден")
    fx_book = await load_fx_rate_book(session)

    eff_pid = (project_id or "").strip() or None
    skip_partner_gate = False
    # Combined invoice: no single project, explicit time/expense ids, caller asked to bill
    # before partner signatures. Do not collapse the bill onto the first project's confirmation.
    multi_project_bill = eff_pid is None and defer_partner_confirmation
    proj: TimeManagerClientProjectModel | None = None
    if project_id:
        proj = await session.get(TimeManagerClientProjectModel, project_id)
        if not proj or proj.client_id != client_id:
            raise HTTPException(status_code=400, detail="Проект не принадлежит клиенту")
        skip_partner_gate = bool(getattr(proj, "skip_partner_invoice_confirmation", False))
    elif multi_project_bill:
        skip_partner_gate = True

    project_ccy = (
        (getattr(proj, "currency", None) or "").strip().upper()[:10] if proj is not None else ""
    )
    client_ccy = (client.currency or "").strip().upper()[:10]
    explicit_ccy = (currency or "").strip().upper()[:10] if currency else ""
    if billed_amount is not None and explicit_ccy:
        cur = explicit_ccy
    else:
        cur = project_ccy or explicit_ccy or client_ccy or "USD"
    if not cur:
        cur = "USD"

    pure_billed = (
        billed_amount is not None
        and not time_entry_ids
        and not expense_ids
        and not lines
    )
    # Custom sum with project expenses only: expenses are already approved/paid, there is no time to confirm.
    billed_with_expenses_only = (
        billed_amount is not None
        and not time_entry_ids
        and bool(expense_ids)
        and not lines
    )

    needs_partner_confirmation = (not skip_partner_gate) and (not pure_billed) and (not billed_with_expenses_only) and (
        bool(time_entry_ids)
        or bool(expense_ids)
        or (bool(lines) and len(lines) > 0 and bool((project_id or "").strip()))
        or (
            partner_billing_period_from is not None and partner_billing_period_to is not None
        )
    )
    if needs_partner_confirmation:
        if not eff_pid and time_entry_ids:
            row = (
                await session.execute(
                    select(TimeEntryModel.project_id).where(TimeEntryModel.id == time_entry_ids[0])
                )
            ).scalar_one_or_none()
            eff_pid = str(row).strip() if row is not None else None
            if eff_pid:
                gate_proj = await session.get(TimeManagerClientProjectModel, eff_pid)
                if gate_proj and bool(getattr(gate_proj, "skip_partner_invoice_confirmation", False)):
                    skip_partner_gate = True
                    needs_partner_confirmation = False
        if needs_partner_confirmation and not eff_pid:
            raise HTTPException(
                status_code=400,
                detail="Укажите projectId для счёта с временем, расходами или строками по проекту",
            )
        if needs_partner_confirmation:
            if partner_billing_period_from is None or partner_billing_period_to is None:
                raise HTTPException(
                    status_code=400,
                    detail="Укажите partnerBillingPeriodFrom и partnerBillingPeriodTo "
                    "(интервал биллинга должен полностью входить в уже подтверждённый партнёрами период по проекту)",
                )
            if partner_billing_period_to < partner_billing_period_from:
                raise HTTPException(status_code=400, detail="partnerBillingPeriodTo не может быть раньше partnerBillingPeriodFrom")
            deferred_request_id = await _deferred_partner_request_id(
                session,
                project_id=eff_pid,
                date_from=partner_billing_period_from,
                date_to=partner_billing_period_to,
                partner_confirmation_request_id=partner_confirmation_request_id,
                defer=defer_partner_confirmation,
            )
            if deferred_request_id:
                partner_confirmation_request_id = deferred_request_id
                defer_note = (
                    "Счёт сформирован до подписей всех партнёров. "
                    "Отчёт остаётся на проверке — партнёр должен подписать его позже."
                )
                internal_note = f"{internal_note.rstrip()}\n{defer_note}" if (internal_note or "").strip() else defer_note
            else:
                await ensure_fully_confirmed_partner_period_or_403(
                    session,
                    project_id=eff_pid,
                    date_from=partner_billing_period_from,
                    date_to=partner_billing_period_to,
                )

    partner_preview = None
    requested_time = time_entry_ids
    requested_exp = expense_ids
    if (
        (not pure_billed)
        and (not billed_with_expenses_only)
        and partner_billing_period_from is not None
        and partner_billing_period_to is not None
        and eff_pid
    ):
        await _cancel_empty_partner_invoices(
            session,
            actor_auth_user_id=actor_auth_user_id,
            partner_confirmation_request_id=partner_confirmation_request_id,
            project_id=eff_pid,
            date_from=partner_billing_period_from,
            date_to=partner_billing_period_to,
        )
        partner_preview = await resolve_partner_invoice_preview(
            session,
            project_id=eff_pid,
            date_from=partner_billing_period_from,
            date_to=partner_billing_period_to,
            invoice_currency=cur,
            issue_date=issue_date,
            fx_book=fx_book,
            exclude_invoiced=True,
            partner_confirmation_request_id=partner_confirmation_request_id,
        )
        requested_time = time_entry_ids
        requested_exp = expense_ids
        if requested_time is not None or requested_exp is not None:
            restrict_partner_preview_to_selected_ids(
                partner_preview,
                time_entry_ids=requested_time,
                expense_ids=requested_exp,
            )
            has_selected_line = any(ln.time_entry_id or ln.expense_request_id for ln in partner_preview.lines)
            if not has_selected_line and (requested_time or requested_exp):
                partner_preview = None
                time_entry_ids = requested_time
                expense_ids = requested_exp
            else:
                time_entry_ids = list(partner_preview.time_entry_ids)
                expense_ids = list(partner_preview.expense_ids)
        else:
            time_entry_ids = list(partner_preview.time_entry_ids)
            expense_ids = list(partner_preview.expense_ids)
        if partner_preview is not None and not partner_preview.lines and partner_preview.package_fee_subtotal <= 0:
            raise HTTPException(
                status_code=400,
                detail="Нет невыставленных строк по подтверждённому периоду для счёта",
            )

    tp = tax_percent if tax_percent is not None else client.tax_percent
    t2p = tax2_percent if tax2_percent is not None else client.tax2_percent
    dp = discount_percent if discount_percent is not None else client.discount_percent
    if partner_preview is not None:
        if tax_percent is None:
            tp = Decimal(0)
        if tax2_percent is None:
            t2p = Decimal(0)
        if discount_percent is None:
            dp = Decimal(0)

    billed_override: Decimal | None = None
    if billed_amount is not None:
        billed_override = _money4(Decimal(str(billed_amount)))
        if billed_override <= 0:
            raise HTTPException(status_code=400, detail="billedAmount must be greater than 0")
        tp = Decimal(0)
        t2p = Decimal(0)
        dp = Decimal(0)

    manual_number = (invoice_number or "").strip()
    if manual_number:
        if len(manual_number) > 64:
            raise HTTPException(status_code=400, detail="Номер счёта слишком длинный (макс. 64 символа)")
        if await repo.exists_invoice_number(manual_number):
            raise HTTPException(
                status_code=409,
                detail=f"Счёт с номером «{manual_number}» уже существует",
            )
        number = manual_number
    else:
        year = issue_date.year
        seq = await repo.allocate_next_seq(year)
        number = f"INV-{year}-{seq:05d}"
    iid = str(uuid.uuid4())
    now = _now_utc()
    inv = InvoiceModel(
        id=iid,
        client_id=client_id,
        project_id=project_id,
        invoice_number=number,
        issue_date=issue_date,
        due_date=due_date,
        currency=cur,
        status="draft",
        subtotal=Decimal(0),
        discount_percent=dp,
        tax_percent=tp,
        tax2_percent=t2p,
        discount_amount=Decimal(0),
        tax_amount=Decimal(0),
        total_amount=Decimal(0),
        amount_paid=Decimal(0),
        client_note=client_note,
        internal_note=internal_note,
        created_by_auth_user_id=actor_auth_user_id,
        created_at=now,
        updated_at=now,
        partner_billing_period_from=partner_billing_period_from,
        partner_billing_period_to=partner_billing_period_to,
        partner_confirmation_request_id=(partner_confirmation_request_id or "").strip() or None,
    )
    repo.add(inv)
    await session.flush()

    sort_order = 0
    package_months: set[tuple[str, int, int]] = set()
    if partner_preview is not None:
        for ln in partner_preview.lines:
            if ln.time_entry_id:
                other = await repo.time_entry_on_active_invoice(ln.time_entry_id, exclude_invoice_id=inv.id)
                if other:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Запись времени уже в счёте {other}",
                    )
            if ln.expense_request_id:
                other = await repo.expense_on_active_invoice(
                    ln.expense_request_id, exclude_invoice_id=inv.id
                )
                if other:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Расход уже в счёте {other}",
                    )
            repo.add_line(
                InvoiceLineItemModel(
                    id=str(uuid.uuid4()),
                    invoice_id=inv.id,
                    sort_order=sort_order,
                    line_kind=ln.line_kind,
                    description=(ln.description or "")[:2000],
                    quantity=to_decimal(ln.quantity),
                    unit_amount=_money4(ln.unit_amount),
                    line_total=_money4(ln.line_total),
                    time_entry_id=ln.time_entry_id,
                    expense_request_id=ln.expense_request_id,
                    source_currency=ln.source_currency,
                    source_amount=_money4(ln.source_amount) if ln.source_amount is not None else None,
                    fx_rate=to_decimal(ln.fx_rate) if ln.fx_rate is not None else None,
                )
            )
            sort_order += 1
        present_time = {ln.time_entry_id for ln in partner_preview.lines if ln.time_entry_id}
        present_exp = {ln.expense_request_id for ln in partner_preview.lines if ln.expense_request_id}
        if requested_time:
            for tid in requested_time:
                if tid in present_time:
                    continue
                added, month_hit = await _append_time_line(
                    session, repo, inv, tid, sort_order, actor_auth_user_id, fx_book=fx_book,
                )
                if added:
                    sort_order += 1
                if month_hit:
                    package_months.add(month_hit)
        if requested_exp:
            pid_for_exp = project_id or inv.project_id or eff_pid
            if pid_for_exp:
                exp_rows = await _load_expense_rows_for_project(session, pid_for_exp, requested_exp)
                for eid in requested_exp:
                    if eid in present_exp:
                        continue
                    row = exp_rows.get(eid)
                    if not row:
                        continue
                    await _append_expense_line(
                        session, repo, inv, row, sort_order, actor_auth_user_id, fx_book=fx_book,
                    )
                    sort_order += 1
        if not inv.project_id and eff_pid:
            inv.project_id = eff_pid
        await session.flush()
        if partner_billing_period_from and partner_billing_period_to:
            pid = (inv.project_id or eff_pid or "").strip()
            if pid:
                y, m = partner_billing_period_from.year, partner_billing_period_from.month
                ey, em = partner_billing_period_to.year, partner_billing_period_to.month
                while (y, m) <= (ey, em):
                    package_months.add((pid, y, m))
                    if m == 12:
                        y, m = y + 1, 1
                    else:
                        m += 1
            if package_months:
                sort_order = await _ensure_package_fee_lines(
                    session, repo, inv, package_months, sort_order, fx_book=fx_book,
                )
    else:
        if time_entry_ids:
            for tid in time_entry_ids:
                added, month_hit = await _append_time_line(
                    session, repo, inv, tid, sort_order, actor_auth_user_id, fx_book=fx_book,
                    allow_cross_project=multi_project_bill,
                )
                if added:
                    sort_order += 1
                if month_hit:
                    package_months.add(month_hit)
            await session.flush()
        if expense_ids:
            if multi_project_bill:
                exp_rows = await _load_expense_rows_for_project(
                    session, None, expense_ids, any_project=True,
                )
            else:
                pid_for_exp = project_id or inv.project_id
                if not pid_for_exp:
                    raise HTTPException(
                        status_code=400,
                        detail="Укажите projectId или добавьте сначала строки времени по проекту",
                    )
                exp_rows = await _load_expense_rows_for_project(session, pid_for_exp, expense_ids)
            for eid in expense_ids:
                row = exp_rows.get(eid)
                if not row:
                    raise HTTPException(status_code=400, detail=f"Расход {eid} не найден или не проходит фильтр")
                await _append_expense_line(
                    session, repo, inv, row, sort_order, actor_auth_user_id, fx_book=fx_book,
                    allow_cross_project=multi_project_bill,
                )
                sort_order += 1
        if lines:
            for spec in lines:
                await _append_manual_line(session, repo, inv, spec, sort_order, actor_auth_user_id)
                sort_order += 1

        if partner_billing_period_from and partner_billing_period_to and (project_id or inv.project_id):
            pid = (project_id or inv.project_id or "").strip()
            if pid:
                y, m = partner_billing_period_from.year, partner_billing_period_from.month
                ey, em = partner_billing_period_to.year, partner_billing_period_to.month
                while (y, m) <= (ey, em):
                    package_months.add((pid, y, m))
                    if m == 12:
                        y, m = y + 1, 1
                    else:
                        m += 1

        sort_order = await _ensure_package_fee_lines(
            session, repo, inv, package_months, sort_order, fx_book=fx_book,
        )

    if billed_override is not None:
        sort_order = await _apply_billed_amount_override(
            session,
            repo,
            inv,
            billed_amount=billed_override,
            service_description=service_description,
            sort_order=sort_order,
            fx_book=fx_book,
            service_lines=billed_service_lines,
            includes_expenses=billed_includes_expenses,
        )

    await session.flush()
    await _recalc_invoice_from_lines(session, inv)

    if (
        billed_override is None
        and partner_billing_period_from is not None
        and partner_billing_period_to is not None
    ):
        persisted = await _invoice_lines_for_totals(session, inv)
        if not persisted:
            raise HTTPException(
                status_code=400,
                detail="Не удалось перенести строки подтверждённого отчёта в счёт. "
                "Проверьте, что в отчёте есть время или расходы за период.",
            )

    if partner_preview is not None and billed_override is None:
        expected = _money4(partner_preview.expected_subtotal)
        actual = _money4(inv.subtotal)
        if actual <= 0 and expected > 0:
            db_lines = await _invoice_lines_for_totals(session, inv)
            preview_by_te = {
                str(ln.time_entry_id): ln
                for ln in partner_preview.lines
                if ln.time_entry_id
            }
            for i, row in enumerate(db_lines):
                if _money4(row.line_total) > 0:
                    continue
                src = None
                te = str(row.time_entry_id or "").strip()
                if te and te in preview_by_te:
                    src = preview_by_te[te]
                elif i < len(partner_preview.lines):
                    src = partner_preview.lines[i]
                if src is None or _money4(src.line_total) <= 0:
                    continue
                row.quantity = to_decimal(src.quantity)
                row.unit_amount = _money4(src.unit_amount)
                row.line_total = _money4(src.line_total)
                if src.source_amount is not None:
                    row.source_amount = _money4(src.source_amount)
            await session.flush()
            await _recalc_invoice_from_lines(session, inv)
            actual = _money4(inv.subtotal)
        if actual <= 0 and expected > 0:
            inv.subtotal = expected
            disc_amt, tax_amt, total = _compute_totals(expected, inv.discount_percent, inv.tax_percent, inv.tax2_percent)
            inv.discount_amount = disc_amt
            inv.tax_amount = tax_amt
            inv.total_amount = total
            actual = expected
        if abs(actual - expected) > Decimal("0.01"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "INVOICE_SUBTOTAL_MISMATCH",
                    "message": (
                        "Сумма счёта не совпала с подтверждённым отчётом "
                        f"(ожидалось {float(expected)} {cur}, получилось {float(actual)} {cur})"
                    ),
                    "expectedSubtotal": float(expected),
                    "actualSubtotal": float(actual),
                    "currency": cur,
                    "preview": partner_preview.as_dict(),
                },
            )
        if _money4(inv.total_amount) > _EMPTY_INVOICE_TOTAL:
            total_fmt = format_invoice_total_display(inv.total_amount, cur)
            doc = _parse_document_overrides_json(getattr(inv, "document_overrides_json", None)) or {"v": 1}
            if not isinstance(doc, dict):
                doc = {"v": 1}
            cover = dict(doc.get("cover") or {})
            cover["totalFormatted"] = total_fmt
            doc["v"] = 1
            doc["cover"] = cover
            inv.document_overrides_json = _serialize_document_overrides(doc)

    if billed_override is None:
        await _apply_extra_fixed_fee(
            session,
            repo,
            inv,
            proj,
            fx_book,
            specified=extra_fixed_fee_specified,
            amount=extra_fixed_fee_amount,
            description=extra_fixed_fee_description,
        )

    await _audit(session, repo, iid, "created", actor_auth_user_id, {"invoiceNumber": number})
    return inv


def _package_fee_marker(project_id: str, year: int, month: int) -> str:
    return f"[package_fee:{project_id}:{year:04d}-{month:02d}]"


async def _load_project_billable_entries(
    session: AsyncSession, project_id: str
) -> list[TimeEntryModel]:
    q = select(TimeEntryModel).where(
        TimeEntryModel.project_id == project_id,
        TimeEntryModel.voided_at.is_(None),
        TimeEntryModel.is_billable.is_(True),
    )
    return list((await session.execute(q)).scalars().all())


async def _ensure_package_fee_lines(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    package_months: set[tuple[str, int, int]],
    sort_order: int,
    *,
    fx_book: FxRateBook | None = None,
) -> int:
    if not package_months:
        return sort_order
    await session.refresh(inv, ["line_items"])
    line_items = list(inv.line_items or [])
    existing = {
        (li.description or "")
        for li in line_items
        if (li.line_kind or "") == "package_fee"
    }
    book = fx_book or await load_fx_rate_book(session)
    inv_ccy = (inv.currency or "USD").strip().upper()[:10] or "USD"
    cpr = ClientProjectRepository(session)
    for pid, y, m in sorted(package_months):
        proj = await cpr.get_by_id_global(pid)
        if not proj or not is_hour_package_project(proj):
            continue
        fee = package_fee_x(proj)
        n = package_hours_n(proj)
        if fee <= 0:
            continue
        marker = _package_fee_marker(pid, y, m)
        if any(marker in d for d in existing):
            continue
        if any(marker in (li.description or "") for li in line_items):
            continue
        desc = f"{marker} {package_fee_description(proj.name or pid, y, m, n)}"
        project_ccy = (getattr(proj, "currency", None) or "USD").strip().upper()[:10] or "USD"
        conv = convert_or_same(book, _money4(fee), project_ccy, inv_ccy, inv.issue_date)
        repo.add_line(
            InvoiceLineItemModel(
                id=str(uuid.uuid4()),
                invoice_id=inv.id,
                sort_order=sort_order,
                line_kind="package_fee",
                description=desc[:2000],
                quantity=Decimal(1),
                unit_amount=conv.converted_amount,
                line_total=conv.converted_amount,
                time_entry_id=None,
                expense_request_id=None,
                source_currency=conv.source_currency,
                source_amount=conv.source_amount,
                fx_rate=conv.fx_rate,
            )
        )
        existing.add(desc)
        sort_order += 1
    return sort_order


async def _append_time_line(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    time_entry_id: str,
    sort_order: int,
    actor_id: int,
    *,
    fx_book: FxRateBook | None = None,
    allow_cross_project: bool = False,
) -> tuple[bool, tuple[str, int, int] | None]:
    """Returns (line_added, optional (project_id, year, month) for package fee)."""
    other = await repo.time_entry_on_active_invoice(time_entry_id, exclude_invoice_id=inv.id)
    if other:
        raise HTTPException(
            status_code=400,
            detail=f"Запись времени уже в счёте {other}",
        )
    entry = (
        await session.execute(select(TimeEntryModel).where(TimeEntryModel.id == time_entry_id))
    ).scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Запись времени не найдена")
    if not entry.is_billable:
        raise HTTPException(status_code=400, detail="В счёт можно включать только billable-записи")
    if not allow_cross_project:
        if inv.project_id and entry.project_id and entry.project_id != inv.project_id:
            raise HTTPException(status_code=400, detail="Запись относится к другому проекту")
        if inv.project_id is None and entry.project_id:
            inv.project_id = entry.project_id
            await session.flush()
    rates = await _load_user_rates(session, None)
    user_rates = rates.get(entry.auth_user_id)
    cpr = ClientProjectRepository(session)
    proj = await cpr.get_by_id_global(entry.project_id) if entry.project_id else None
    pc = (getattr(proj, "currency", None) or "USD") if proj else "USD"
    inv_ccy = (inv.currency or "USD").strip().upper()[:10] or "USD"
    book = fx_book or await load_fx_rate_book(session)

    task = None
    if entry.task_id and entry.project_id:
        task = await ClientTaskRepository(session).get_by_id(str(entry.project_id), str(entry.task_id))

    month_hit: tuple[str, int, int] | None = None
    if is_flat_fee_task(task):
        if entry.project_id and proj and is_hour_package_project(proj):
            y, m = month_key(entry.work_date)
            month_hit = (str(entry.project_id), y, m)
        qty = Decimal(1)
        amt, _cur = _billable_amount_for_entry(
            invoice_hours_for_billing(entry.hours) or dec(entry.hours),
            entry.is_billable,
            entry.work_date,
            user_rates,
            project_currency=pc,
            time_entry_project_id=entry.project_id,
            task=task,
            project_row=proj,
        )
        src_total = _money4(amt)
        unit_src = src_total
        desc = (entry.description or "").strip() or f"Время {entry.work_date.isoformat()}"
        if task and (task.name or "").strip():
            desc = f"{(task.name or '').strip()}: {desc}"
        conv = convert_or_same(book, src_total, pc, inv_ccy, inv.issue_date)
        unit_conv = convert_or_same(book, unit_src, pc, inv_ccy, inv.issue_date).converted_amount
        repo.add_line(
            InvoiceLineItemModel(
                id=str(uuid.uuid4()),
                invoice_id=inv.id,
                sort_order=sort_order,
                line_kind="time",
                description=desc[:2000],
                quantity=qty,
                unit_amount=unit_conv,
                line_total=conv.converted_amount,
                time_entry_id=time_entry_id,
                expense_request_id=None,
                source_currency=conv.source_currency,
                source_amount=conv.source_amount,
                fx_rate=conv.fx_rate,
            )
        )
        return True, month_hit

    if entry.project_id and proj and is_hour_package_project(proj):
        y, m = month_key(entry.work_date)
        month_hit = (str(entry.project_id), y, m)
        all_entries = await _load_project_billable_entries(session, str(entry.project_id))
        task_ids = {str(e.task_id) for e in all_entries if e.task_id}
        full_tasks: dict[str, Any] = {}
        if task_ids:
            rows = (
                await session.execute(
                    select(TimeManagerClientTaskModel).where(TimeManagerClientTaskModel.id.in_(list(task_ids)))
                )
            ).scalars().all()
            full_tasks = {str(r.id): r for r in rows}
        _, splits = compute_entry_splits_for_project_entries(proj, all_entries, tasks_map=full_tasks)
        split = splits.get(str(entry.id))
        if not split or split.overage_hours <= 0:
            return False, month_hit
        qty = invoice_hours_for_billing(split.overage_hours)
        if qty <= 0:
            return False, month_hit
    else:
        qty = invoice_hours_for_billing(entry.hours)
        if qty <= 0:
            return False, None

    rate_amt, _rate_cur = _billable_rate_for_entry(
        entry.work_date,
        user_rates,
        project_currency=pc,
        time_entry_project_id=entry.project_id,
        task=task,
        project_row=proj,
    )
    unit_src = invoice_rate_for_billing(rate_amt)
    if unit_src > 0:
        src_total = money_product_hours_rate(qty, unit_src)
    else:
        amt, _cur = _billable_amount_for_entry(
            qty,
            entry.is_billable,
            entry.work_date,
            user_rates,
            project_currency=pc,
            time_entry_project_id=entry.project_id,
            task=task,
            project_row=proj,
        )
        src_total = _money4(amt)
        unit_src = _money4(src_total / qty) if qty > 0 else Decimal(0)
    desc = (entry.description or "").strip() or f"Время {entry.work_date.isoformat()}"
    if month_hit:
        desc = f"{desc} (overage)"
    conv = convert_or_same(book, src_total, pc, inv_ccy, inv.issue_date)
    unit_conv = convert_or_same(book, unit_src, pc, inv_ccy, inv.issue_date).converted_amount
    repo.add_line(
        InvoiceLineItemModel(
            id=str(uuid.uuid4()),
            invoice_id=inv.id,
            sort_order=sort_order,
            line_kind="time",
            description=desc[:2000],
            quantity=qty,
            unit_amount=unit_conv,
            line_total=conv.converted_amount,
            time_entry_id=time_entry_id,
            expense_request_id=None,
            source_currency=conv.source_currency,
            source_amount=conv.source_amount,
            fx_rate=conv.fx_rate,
        )
    )
    return True, month_hit


async def _append_expense_line(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    row: dict[str, Any],
    sort_order: int,
    actor_id: int,
    *,
    fx_book: FxRateBook | None = None,
    allow_cross_project: bool = False,
) -> None:
    eid = str(row["id"])
    other = await repo.expense_on_active_invoice(eid, exclude_invoice_id=inv.id)
    if other:
        raise HTTPException(status_code=400, detail=f"Расход уже в счёте {other}")
    st = (row.get("status") or "").strip()
    if st not in _INVOICABLE_EXPENSE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="В счёт можно включать только расходы в статусе approved, paid или closed "
            f"(сейчас: {st or '—'})",
        )
    reimb = row.get("is_reimbursable")
    if not reimb:
        raise HTTPException(status_code=400, detail="В счёт можно включать только reimbursable-расходы")
    pid = row.get("project_id")
    if not allow_cross_project:
        if pid and not inv.project_id:
            inv.project_id = str(pid)
            await session.flush()
        if inv.project_id and pid and str(pid) != str(inv.project_id):
            raise HTTPException(status_code=400, detail="Расход привязан к другому проекту")
    inv_ccy = (inv.currency or "USD").strip().upper()[:10] or "USD"
    book = fx_book or await load_fx_rate_book(session)
    conv = convert_expense_amount(book, row, inv_ccy, inv.issue_date)
    desc = str(row.get("description") or "Расход")[:2000]
    repo.add_line(
        InvoiceLineItemModel(
            id=str(uuid.uuid4()),
            invoice_id=inv.id,
            sort_order=sort_order,
            line_kind="expense",
            description=desc,
            quantity=Decimal(1),
            unit_amount=conv.converted_amount,
            line_total=conv.converted_amount,
            time_entry_id=None,
            expense_request_id=eid,
            source_currency=conv.source_currency,
            source_amount=conv.source_amount,
            fx_rate=conv.fx_rate,
        )
    )


async def _append_manual_line(
    session: AsyncSession,
    repo: InvoiceRepository,
    inv: InvoiceModel,
    spec: dict[str, Any],
    sort_order: int,
    actor_id: int,
) -> None:
    desc = str(spec.get("description") or "").strip()
    if not desc:
        raise HTTPException(status_code=400, detail="У строки нужно описание")
    qty = _money4(Decimal(str(spec.get("quantity", 1))))
    unit = _money4(Decimal(str(spec.get("unitAmount", spec.get("unit_amount", 0)))))
    lt = spec.get("lineTotal", spec.get("line_total"))
    if lt is not None:
        line_total = _money4(Decimal(str(lt)))
    else:
        line_total = _money4(qty * unit)
    repo.add_line(
        InvoiceLineItemModel(
            id=str(uuid.uuid4()),
            invoice_id=inv.id,
            sort_order=sort_order,
            line_kind="manual",
            description=desc[:2000],
            quantity=qty,
            unit_amount=unit,
            line_total=line_total,
            time_entry_id=None,
            expense_request_id=None,
        )
    )


async def _load_expense_rows_for_project(
    session: AsyncSession,
    project_id: str | None,
    expense_ids: list[str],
    *,
    any_project: bool = False,
) -> dict[str, dict]:
    if not expense_ids or (not project_id and not any_project):
        return {}
    df = date(2000, 1, 1)
    dt = date(2099, 12, 31)
    project_ids = [project_id] if project_id else None
    rows = await _fetch_expense_report_data(df, dt, None, project_ids)
    by_id = {str(r["id"]): r for r in rows if r.get("id")}
    return {eid: by_id[eid] for eid in expense_ids if eid in by_id}


# Whole edited document (cover, invoice, every time-report sheet, combined report) — large matters go past 512 KB.
MAX_DOCUMENT_OVERRIDES_JSON_BYTES = 4 * 1024 * 1024


def _serialize_document_overrides(raw: dict[str, Any] | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="documentOverrides должен быть объектом")
    try:
        payload = json.dumps(raw, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Некорректный documentOverrides") from exc
    if len(payload.encode("utf-8")) > MAX_DOCUMENT_OVERRIDES_JSON_BYTES:
        raise HTTPException(status_code=400, detail="documentOverrides слишком большой")
    return payload


def _parse_document_overrides_json(raw: str | None) -> dict[str, Any] | None:
    if not raw or not str(raw).strip():
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def patch_invoice_draft(
    session: AsyncSession,
    inv: InvoiceModel,
    *,
    actor_auth_user_id: int,
    issue_date: date | None = None,
    due_date: date | None = None,
    invoice_number: str | None = None,
    client_note: str | None = None,
    client_note_provided: bool = False,
    internal_note: str | None = None,
    internal_note_provided: bool = False,
    tax_percent: Decimal | None = None,
    tax2_percent: Decimal | None = None,
    discount_percent: Decimal | None = None,
    project_id: str | None = None,
    replace_lines: list[dict[str, Any]] | None = None,
    document_overrides: dict[str, Any] | None = None,
    document_overrides_provided: bool = False,
    extra_fixed_fee_amount: Decimal | None = None,
    extra_fixed_fee_description: str | None = None,
    extra_fixed_fee_specified: bool = False,
) -> InvoiceModel:
    repo = InvoiceRepository(session)
    # Older callers pass internal_note without the flag: a non-None value still means "set it".
    internal_note_provided = internal_note_provided or internal_note is not None
    # Notes (for the partner and internal) are bookkeeping, not invoice content: editable in any status,
    # e.g. from the invoice registry for issued / paid invoices.
    only_partner_note = (
        (client_note_provided or internal_note_provided)
        and issue_date is None
        and due_date is None
        and invoice_number is None
        and tax_percent is None
        and tax2_percent is None
        and discount_percent is None
        and project_id is None
        and replace_lines is None
        and not extra_fixed_fee_specified
        and not document_overrides_provided
    )
    if not only_partner_note:
        _require_not_canceled(inv)

    draft_only_touch = any(
        x is not None
        for x in (
            issue_date,
            due_date,
            invoice_number,
            tax_percent,
            tax2_percent,
            discount_percent,
            project_id,
            replace_lines,
        )
    )
    if not only_partner_note and (draft_only_touch or extra_fixed_fee_specified):
        _require_draft(inv)

    if invoice_number is not None:
        number = invoice_number.strip()
        if not number:
            raise HTTPException(status_code=400, detail="Номер счёта не может быть пустым")
        if number != inv.invoice_number and await repo.exists_invoice_number(number, exclude_id=inv.id):
            raise HTTPException(status_code=409, detail="Счёт с таким номером уже существует")
        inv.invoice_number = number

    # Editing what the total is made of brings back the calculated total; dates and notes do not.
    if getattr(inv, "manual_total_amount", None) is not None and (
        replace_lines is not None
        or extra_fixed_fee_specified
        or any(
            new is not None and to_decimal(new) != to_decimal(old)
            for new, old in (
                (tax_percent, inv.tax_percent),
                (tax2_percent, inv.tax2_percent),
                (discount_percent, inv.discount_percent),
            )
        )
    ):
        inv.manual_total_amount = None

    if issue_date:
        inv.issue_date = issue_date
    if due_date:
        inv.due_date = due_date
    if client_note_provided:
        inv.client_note = (client_note or "").strip() or None
    if internal_note_provided:
        inv.internal_note = (internal_note or "").strip() or None
    if tax_percent is not None:
        inv.tax_percent = tax_percent
    if tax2_percent is not None:
        inv.tax2_percent = tax2_percent
    if discount_percent is not None:
        inv.discount_percent = discount_percent
    if project_id is not None:
        if project_id:
            proj = await session.get(TimeManagerClientProjectModel, project_id)
            if not proj or proj.client_id != inv.client_id:
                raise HTTPException(status_code=400, detail="Проект не принадлежит клиенту счёта")
        inv.project_id = project_id or None

    if document_overrides_provided:
        inv.document_overrides_json = _serialize_document_overrides(document_overrides)

    if replace_lines is not None:
        await repo.delete_lines(inv.id)
        await session.flush()
        package_months: set[tuple[str, int, int]] = set()
        sort_idx = 0
        for spec in replace_lines:
            kind = (spec.get("lineKind") or spec.get("line_kind") or "manual").lower()
            if kind == "time":
                tid = spec.get("timeEntryId") or spec.get("time_entry_id")
                if not tid:
                    raise HTTPException(status_code=400, detail="timeEntryId обязателен для строки time")
                added, month_hit = await _append_time_line(
                    session, repo, inv, str(tid), sort_idx, actor_auth_user_id
                )
                if added:
                    sort_idx += 1
                if month_hit:
                    package_months.add(month_hit)
            elif kind == "expense":
                eid = spec.get("expenseRequestId") or spec.get("expense_request_id")
                if not eid or not inv.project_id:
                    raise HTTPException(status_code=400, detail="expenseRequestId и projectId обязательны")
                rows = await _load_expense_rows_for_project(session, inv.project_id, [str(eid)])
                row = rows.get(str(eid))
                if not row:
                    raise HTTPException(status_code=400, detail="Расход не найден")
                await _append_expense_line(session, repo, inv, row, sort_idx, actor_auth_user_id)
                sort_idx += 1
            elif kind == "package_fee":
                await _append_manual_line(session, repo, inv, {**spec, "lineKind": "manual"}, sort_idx, actor_auth_user_id)
                sort_idx += 1
            else:
                await _append_manual_line(session, repo, inv, spec, sort_idx, actor_auth_user_id)
                sort_idx += 1
        await _ensure_package_fee_lines(session, repo, inv, package_months, sort_idx)
        await session.flush()

    if extra_fixed_fee_specified:
        await _apply_extra_fixed_fee(
            session,
            repo,
            inv,
            None,
            None,
            specified=True,
            amount=extra_fixed_fee_amount,
            description=extra_fixed_fee_description,
        )

    if draft_only_touch or replace_lines is not None or extra_fixed_fee_specified:
        await _recalc_invoice_from_lines(session, inv)
    inv.updated_at = _now_utc()
    await _audit(session, repo, inv.id, "updated", actor_auth_user_id, {})
    return inv


async def send_invoice(session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int) -> InvoiceModel:
    if inv.status == "canceled":
        raise HTTPException(status_code=400, detail="Нельзя отправить отменённый счёт")
    if inv.status == "draft":
        inv.status = "sent"
    now = _now_utc()
    if inv.sent_at is None:
        inv.sent_at = now
    inv.last_sent_at = now
    inv.updated_at = now
    repo = InvoiceRepository(session)
    await _audit(session, repo, inv.id, "sent", actor_auth_user_id, {})
    return inv


async def unsend_invoice(session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int) -> InvoiceModel:
    """Clear «sent to client» mark: return invoice to draft (no payments allowed)."""
    status = (inv.status or "").strip()
    if status == "draft":
        return inv
    if status == "canceled":
        raise HTTPException(status_code=400, detail="Нельзя вернуть в черновик отменённый счёт")
    if status in ("partial_paid", "paid"):
        raise HTTPException(
            status_code=400,
            detail="Нельзя снять отметку отправки: по счёту уже есть оплаты",
        )
    if status not in ("sent", "viewed", "overdue"):
        raise HTTPException(
            status_code=400,
            detail=f"Нельзя снять отметку отправки из статуса «{status}»",
        )
    paid = _money4(inv.amount_paid or 0)
    if paid > 0:
        raise HTTPException(
            status_code=400,
            detail="Нельзя снять отметку отправки: по счёту уже есть оплаты",
        )
    prev = status
    inv.status = "draft"
    inv.sent_at = None
    inv.last_sent_at = None
    inv.viewed_at = None
    inv.updated_at = _now_utc()
    flag_modified(inv, "status")
    repo = InvoiceRepository(session)
    await _audit(
        session,
        repo,
        inv.id,
        "unsent",
        actor_auth_user_id,
        {"fromStatus": prev, "toStatus": "draft"},
    )
    return inv


async def mark_viewed(session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int) -> InvoiceModel:
    _require_not_canceled(inv)
    if inv.status == "draft":
        raise HTTPException(status_code=400, detail="Сначала отправьте счёт")
    now = _now_utc()
    inv.viewed_at = now
    if inv.status == "sent":
        inv.status = "viewed"
    inv.updated_at = now
    repo = InvoiceRepository(session)
    await _audit(session, repo, inv.id, "viewed", actor_auth_user_id, {})
    return inv


async def register_payment(
    session: AsyncSession,
    inv: InvoiceModel,
    *,
    actor_auth_user_id: int,
    amount: Decimal | None,
    paid_at: datetime | None,
    payment_method: str | None,
    note: str | None,
) -> InvoiceModel:
    if inv.status == "canceled":
        raise HTTPException(status_code=400, detail="Нельзя принять оплату по отменённому счёту")
    if inv.status == "draft":
        raise HTTPException(status_code=400, detail="Сначала отправьте счёт")
    repo = InvoiceRepository(session)
    inv.amount_paid = _money4(await repo.sum_payments(inv.id))
    remaining = invoice_balance(inv)
    if amount is None:
        amt = remaining
    else:
        amt = _money4(amount)
    if amt <= 0:
        if remaining <= 0:
            raise HTTPException(status_code=400, detail="Счёт уже полностью оплачен")
        raise HTTPException(status_code=400, detail="Сумма оплаты должна быть больше нуля")
    when = paid_at if paid_at is not None else _now_utc()
    pid = str(uuid.uuid4())
    repo.add_payment(
        InvoicePaymentModel(
            id=pid,
            invoice_id=inv.id,
            amount=amt,
            payment_method=(payment_method or "")[:64] or None,
            note=note,
            recorded_by_auth_user_id=actor_auth_user_id,
            paid_at=when if when.tzinfo else when.replace(tzinfo=timezone.utc),
            created_at=_now_utc(),
        )
    )
    await session.flush()
    inv.amount_paid = _money4(await repo.sum_payments(inv.id))
    _sync_payment_status(inv)
    flag_modified(inv, "amount_paid")
    flag_modified(inv, "status")
    inv.updated_at = _now_utc()
    detail: dict[str, Any] = {"amount": str(amt), "paymentId": pid}
    bal_after = invoice_balance(inv)
    doc_url = getattr(inv, "payment_confirmation_document_url", None) or ""
    if inv.total_amount > 0 and bal_after <= 0 and not str(doc_url).strip():
        detail["requiresPaymentConfirmationDocument"] = True
    await _audit(
        session,
        repo,
        inv.id,
        "payment_registered",
        actor_auth_user_id,
        detail,
    )
    return inv


async def record_payment_confirmation_document(
    session: AsyncSession,
    inv: InvoiceModel,
    *,
    actor_auth_user_id: int,
    document_url: str,
) -> InvoiceModel:
    if inv.status in ("canceled", "draft"):
        raise HTTPException(status_code=400, detail="Недопустимый статус счёта")
    repo = InvoiceRepository(session)
    paid_sum = _money4(await repo.sum_payments(inv.id))
    eff = effective_invoice_status(inv, amount_paid_override=paid_sum)
    if eff != "paid":
        raise HTTPException(
            status_code=400,
            detail="Документ оплаты можно прикрепить только к полностью оплаченному счёту",
        )
    url = document_url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Укажите ссылку или путь к документу")
    inv.payment_confirmation_document_url = url[:4096]
    inv.payment_confirmation_recorded_at = _now_utc()
    inv.updated_at = _now_utc()
    await _audit(
        session,
        repo,
        inv.id,
        "payment_confirmation_recorded",
        actor_auth_user_id,
        {"documentUrl": url[:500]},
    )
    return inv


_REGISTRY_NOTE_STATUSES = frozenset({
    "issued",
    "send_to_olga",
    "client_review",
    "awaiting_client",
})

_REGISTRY_STATUS_KEYS = {
    "Черновик": "draft",
    "На согласовании с Клиентом": "client_review",
    "Жду подтверждения от клиента": "awaiting_client",
    "Отправлен": "sent",
    "Выставлен": "issued",
    "Оплата в пути": "viewed",
    "Просмотрен": "viewed",
    "Частично оплачен": "partial_paid",
    "Оплачен": "paid",
    "Оплачен клиентом": "paid",
    "Ольге направить": "send_to_olga",
    "Ольге направила": "send_to_olga",
    "Просрочен": "overdue",
    "Отменён": "canceled",
    "Отменен": "canceled",
    "Аннулирован": "canceled",
}


def _registry_status_code(label: str) -> str | None:
    text = " ".join((label or "").split()).strip().rstrip(".")
    if not text:
        return None
    direct = _REGISTRY_STATUS_KEYS.get(text)
    if direct:
        return direct
    folded = text.casefold().replace("ё", "е")
    for known, code in _REGISTRY_STATUS_KEYS.items():
        if known.casefold().replace("ё", "е") == folded:
            return code
    return None


async def apply_registry_status(
    session: AsyncSession,
    inv: InvoiceModel,
    *,
    actor_auth_user_id: int,
    label: str,
) -> InvoiceModel:
    """Persist a status chosen on the system invoice registry."""
    key = _registry_status_code(label)
    if not key:
        raise HTTPException(status_code=400, detail="Неизвестный статус")
    if effective_invoice_status(inv) == key:
        return inv
    if inv.status == "canceled" and key != "canceled":
        inv = await restore_invoice(session, inv, actor_auth_user_id=actor_auth_user_id)
        if effective_invoice_status(inv) == key:
            return inv
    if key in _REGISTRY_NOTE_STATUSES:
        if inv.status == "canceled":
            raise HTTPException(status_code=400, detail="Счёт отменён")
        inv.status = key
        inv.updated_at = _now_utc()
        flag_modified(inv, "status")
        await _audit(
            session,
            InvoiceRepository(session),
            inv.id,
            "registry_status",
            actor_auth_user_id,
            {"toStatus": key},
        )
        return inv
    if key == "draft" and inv.status in _REGISTRY_NOTE_STATUSES:
        inv.status = "draft"
        inv.updated_at = _now_utc()
        flag_modified(inv, "status")
        await _audit(
            session,
            InvoiceRepository(session),
            inv.id,
            "registry_status",
            actor_auth_user_id,
            {"toStatus": "draft"},
        )
        return inv
    if key == "draft":
        return await unsend_invoice(session, inv, actor_auth_user_id=actor_auth_user_id)
    if key == "canceled":
        return await cancel_invoice(session, inv, actor_auth_user_id=actor_auth_user_id)
    if inv.status == "canceled":
        raise HTTPException(status_code=400, detail="Счёт отменён")
    if inv.status == "draft":
        inv = await send_invoice(session, inv, actor_auth_user_id=actor_auth_user_id)

    paid = _money4(inv.amount_paid or 0)
    remaining = invoice_balance(inv, paid)
    today = date.today()
    repo = InvoiceRepository(session)

    if key == "paid":
        if remaining <= 0:
            return inv
        return await register_payment(
            session,
            inv,
            actor_auth_user_id=actor_auth_user_id,
            amount=None,
            paid_at=None,
            payment_method=None,
            note="Оплата из реестра счетов",
        )

    if key == "partial_paid":
        if remaining <= 0:
            raise HTTPException(status_code=400, detail="Счёт уже оплачен полностью")
        if paid <= 0:
            raise HTTPException(
                status_code=400,
                detail="Чтобы поставить «Частично оплачен», сначала запишите сумму оплаты в карточке счёта",
            )
        inv.status = "partial_paid"
        if inv.due_date and inv.due_date < today:
            inv.due_date = today
        inv.updated_at = _now_utc()
        flag_modified(inv, "status")
        await _audit(session, repo, inv.id, "registry_status", actor_auth_user_id, {"toStatus": key})
        return inv

    if key == "overdue":
        if remaining <= 0:
            raise HTTPException(status_code=400, detail="Оплаченный счёт нельзя отметить просроченным")
        if inv.due_date is None or inv.due_date >= today:
            inv.due_date = today - timedelta(days=1)
        if inv.status not in ("sent", "viewed", "partial_paid"):
            inv.status = "sent"
        inv.updated_at = _now_utc()
        flag_modified(inv, "status")
        await _audit(session, repo, inv.id, "registry_status", actor_auth_user_id, {"toStatus": key})
        return inv

    if key in ("sent", "viewed") and remaining > 0 and inv.due_date and inv.due_date < today:
        inv.due_date = today
    if key == "sent":
        if paid > 0:
            raise HTTPException(status_code=400, detail="Нельзя вернуть статус «Отправлен»: по счёту уже есть оплаты")
        inv.status = "sent"
        inv.viewed_at = None
        now = _now_utc()
        if inv.sent_at is None:
            inv.sent_at = now
        inv.last_sent_at = now
        inv.updated_at = now
        flag_modified(inv, "status")
        await _audit(session, repo, inv.id, "registry_status", actor_auth_user_id, {"toStatus": key})
        return inv

    inv.updated_at = _now_utc()
    return await mark_viewed(session, inv, actor_auth_user_id=actor_auth_user_id)


def _status_before_cancel(inv: InvoiceModel) -> str:
    """Best status to return to: payments first, then send/view marks, otherwise draft."""
    paid = _money4(inv.amount_paid or 0)
    remaining = invoice_balance(inv, paid)
    if inv.total_amount > 0 and remaining <= 0:
        return "paid"
    if paid > 0 or bank_commission_of(inv) > 0:
        return "partial_paid"
    if inv.viewed_at is not None:
        return "viewed"
    if inv.sent_at is not None:
        return "sent"
    return "draft"


async def restore_invoice(session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int) -> InvoiceModel:
    if inv.status != "canceled":
        raise HTTPException(status_code=400, detail="Восстановить можно только отменённый счёт")
    restored = _status_before_cancel(inv)
    inv.status = restored
    inv.canceled_at = None
    inv.updated_at = _now_utc()
    flag_modified(inv, "status")
    repo = InvoiceRepository(session)
    await _audit(
        session,
        repo,
        inv.id,
        "restored",
        actor_auth_user_id,
        {"toStatus": restored},
    )
    return inv


async def cancel_invoice(session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int) -> InvoiceModel:
    if inv.status == "canceled":
        return inv
    inv.status = "canceled"
    inv.canceled_at = _now_utc()
    inv.updated_at = _now_utc()
    repo = InvoiceRepository(session)
    await _audit(session, repo, inv.id, "canceled", actor_auth_user_id, {})
    return inv


async def delete_draft_invoice(
    session: AsyncSession, inv: InvoiceModel, *, actor_auth_user_id: int,
) -> None:
    """Hard-delete draft or canceled invoice (payments cascade). Releases time/expense lines for re-billing."""
    status = (inv.status or "").strip()
    if status not in ("draft", "canceled"):
        raise HTTPException(
            status_code=400,
            detail="Удалить можно только черновик или отменённый счёт. Сначала отмените счёт.",
        )
    _ = actor_auth_user_id
    await session.delete(inv)


async def load_time_entry_hints_for_invoice_lines(
    session: AsyncSession,
    line_items: Iterable[InvoiceLineItemModel],
) -> dict[str, tuple[date, int, str | None]]:
    """Дата работы и автор записи времени для строк счёта (§3 BACKEND_SPEC_INVOICE_DOCUMENTS)."""
    ids = [
        str(li.time_entry_id)
        for li in line_items
        if li.line_kind == "time" and li.time_entry_id
    ]
    uniq = list(dict.fromkeys(ids))
    if not uniq:
        return {}
    q = select(
        TimeEntryModel.id,
        TimeEntryModel.work_date,
        TimeEntryModel.auth_user_id,
        TimeEntryModel.task_id,
    ).where(TimeEntryModel.id.in_(uniq))
    rows = (await session.execute(q)).all()
    task_ids = list(dict.fromkeys(
        str(task_id) for _entry_id, _work_date, _auth_user_id, task_id in rows if task_id
    ))
    task_names: dict[str, str] = {}
    if task_ids:
        task_rows = (
            await session.execute(
                select(TimeManagerClientTaskModel.id, TimeManagerClientTaskModel.name).where(
                    TimeManagerClientTaskModel.id.in_(task_ids)
                )
            )
        ).all()
        task_names = {
            str(task_id): name.strip()
            for task_id, name in task_rows
            if (name or "").strip()
        }
    return {
        str(entry_id): (
            work_date,
            int(auth_user_id),
            task_names.get(str(task_id)) if task_id else None,
        )
        for entry_id, work_date, auth_user_id, task_id in rows
    }


async def invoice_to_dict_async(
    session: AsyncSession,
    inv: InvoiceModel,
    *,
    include_lines: bool = True,
    include_payments: bool = False,
) -> dict[str, Any]:
    hints: dict[str, tuple[date, int, str | None]] = {}
    to_load: list[str] = []
    insp = orm_inspect(inv)
    if include_lines and "line_items" in insp.unloaded:
        to_load.append("line_items")
    if include_payments and "payments" in insp.unloaded:
        to_load.append("payments")
    if to_load:
        await session.refresh(inv, to_load)
    if include_lines and inv.line_items:
        hints = await load_time_entry_hints_for_invoice_lines(session, inv.line_items)
    return invoice_to_dict(
        inv,
        include_lines=include_lines,
        include_payments=include_payments,
        time_entry_hints=hints,
    )


def invoice_to_dict(
    inv: InvoiceModel,
    *,
    include_lines: bool = True,
    include_payments: bool = False,
    time_entry_hints: dict[str, tuple[date, int, str | None]] | None = None,
) -> dict[str, Any]:
    amount_paid_override: Decimal | None = None
    if include_payments:
        try:
            if "payments" not in orm_inspect(inv).unloaded:
                plist = list(inv.payments or [])
                amount_paid_override = _money4(sum((_money4(p.amount) for p in plist), Decimal(0)))
        except Exception:
            amount_paid_override = None
    paid_display = (
        _money4(amount_paid_override)
        if amount_paid_override is not None
        else _money4(inv.amount_paid)
    )
    eff = effective_invoice_status(inv, amount_paid_override=amount_paid_override)
    balance_due_val = invoice_balance(inv, paid_display)
    out: dict[str, Any] = {
        "id": inv.id,
        "clientId": inv.client_id,
        "projectId": inv.project_id,
        "invoiceNumber": inv.invoice_number,
        "issueDate": inv.issue_date.isoformat(),
        "dueDate": inv.due_date.isoformat(),
        "currency": inv.currency,
        "status": eff,
        "storedStatus": inv.status,
        "subtotal": float(inv.subtotal),
        "discountPercent": float(inv.discount_percent) if inv.discount_percent is not None else None,
        "taxPercent": float(inv.tax_percent) if inv.tax_percent is not None else None,
        "tax2Percent": float(inv.tax2_percent) if inv.tax2_percent is not None else None,
        "discountAmount": float(inv.discount_amount),
        "taxAmount": float(inv.tax_amount),
        "totalAmount": float(inv.total_amount),
        "amountPaid": float(paid_display),
        "balanceDue": float(balance_due_val),
        "pdfTotalAmount": None if (printed := outdated_pdf_total(inv)) is None else float(printed),
        "bankCommission": float(bank_commission_of(inv)) if getattr(inv, "bank_commission", None) is not None else None,
                                                                                                 
        "total_amount": float(inv.total_amount),
        "amount_paid": float(paid_display),
        "balance_due": float(balance_due_val),
        "effective_status": eff,
        "stored_status": inv.status,
        "clientNote": inv.client_note,
        "internalNote": inv.internal_note,
        "documentOverrides": _parse_document_overrides_json(
            getattr(inv, "document_overrides_json", None)
        ),
        "sentAt": inv.sent_at.isoformat() if inv.sent_at else None,
        "lastSentAt": inv.last_sent_at.isoformat() if inv.last_sent_at else None,
        "viewedAt": inv.viewed_at.isoformat() if inv.viewed_at else None,
        "canceledAt": inv.canceled_at.isoformat() if inv.canceled_at else None,
        "createdByAuthUserId": inv.created_by_auth_user_id,
        "createdAt": inv.created_at.isoformat(),
        "updatedAt": inv.updated_at.isoformat() if inv.updated_at else None,
    }
    pf = getattr(inv, "partner_billing_period_from", None)
    pt = getattr(inv, "partner_billing_period_to", None)
    pcr = getattr(inv, "partner_confirmation_request_id", None)
    out["partnerBillingPeriodFrom"] = pf.isoformat() if pf else None
    out["partnerBillingPeriodTo"] = pt.isoformat() if pt else None
    out["partnerConfirmationRequestId"] = (str(pcr).strip() or None) if pcr else None
    out["partner_billing_period_from"] = out["partnerBillingPeriodFrom"]
    out["partner_billing_period_to"] = out["partnerBillingPeriodTo"]
    out["partner_confirmation_request_id"] = out["partnerConfirmationRequestId"]
    doc_url_raw = getattr(inv, "payment_confirmation_document_url", None) or ""
    doc_url = doc_url_raw.strip() or None
    doc_at = getattr(inv, "payment_confirmation_recorded_at", None)
    out["paymentConfirmationDocumentUrl"] = doc_url
    out["payment_confirmation_document_url"] = doc_url
    out["paymentConfirmationRecordedAt"] = doc_at.isoformat() if doc_at else None
    out["payment_confirmation_recorded_at"] = out["paymentConfirmationRecordedAt"]
    out["requiresPaymentConfirmationDocument"] = bool(
        eff == "paid"
        and inv.status not in ("canceled", "draft")
        and not doc_url
    )
    out["requires_payment_confirmation_document"] = out["requiresPaymentConfirmationDocument"]
    if include_lines:
        hints = time_entry_hints or {}
        lines = sorted(inv.line_items, key=lambda x: (x.sort_order, x.id))
        built: list[dict[str, Any]] = []
        for li in lines:
            row: dict[str, Any] = {
                "id": li.id,
                "sortOrder": li.sort_order,
                "lineKind": li.line_kind,
                "description": li.description,
                "quantity": float(li.quantity),
                "unitAmount": float(li.unit_amount),
                "lineTotal": float(li.line_total),
                "timeEntryId": li.time_entry_id,
                "expenseRequestId": li.expense_request_id,
            }
            sc = getattr(li, "source_currency", None)
            sa = getattr(li, "source_amount", None)
            fr = getattr(li, "fx_rate", None)
            if sc:
                row["sourceCurrency"] = sc
                row["source_currency"] = sc
            if sa is not None:
                row["sourceAmount"] = float(sa)
                row["source_amount"] = float(sa)
            if fr is not None:
                row["fxRate"] = float(fr)
                row["fx_rate"] = float(fr)
            row["sort_order"] = row["sortOrder"]
            row["line_kind"] = row["lineKind"]
            row["unit_amount"] = row["unitAmount"]
            row["line_total"] = row["lineTotal"]
            row["time_entry_id"] = row["timeEntryId"]
            row["expense_request_id"] = row["expenseRequestId"]
            if li.line_kind == "time" and li.time_entry_id:
                hint = hints.get(str(li.time_entry_id))
                if hint:
                    wd, auth_uid, task_name = hint
                    row["timeEntryWorkDate"] = wd.isoformat()
                    row["timeAuthorAuthUserId"] = auth_uid
                    row["time_entry_work_date"] = row["timeEntryWorkDate"]
                    row["time_author_auth_user_id"] = auth_uid
                    if task_name:
                        row["timeEntryTaskName"] = task_name
                        row["time_entry_task_name"] = task_name
            built.append(row)
        out["lines"] = built
        out["line_items"] = built
    if include_payments:
        pays = sorted(inv.payments, key=lambda x: x.paid_at)
        built_pays: list[dict[str, Any]] = []
        for p in pays:
            paid_iso = p.paid_at.isoformat()
            created_iso = p.created_at.isoformat()
            built_pays.append(
                {
                    "id": p.id,
                    "amount": float(p.amount),
                    "paymentMethod": p.payment_method,
                    "payment_method": p.payment_method,
                    "note": p.note,
                    "recordedByAuthUserId": p.recorded_by_auth_user_id,
                    "recorded_by_auth_user_id": p.recorded_by_auth_user_id,
                    "paidAt": paid_iso,
                    "paid_at": paid_iso,
                    "createdAt": created_iso,
                    "created_at": created_iso,
                }
            )
        out["payments"] = built_pays
    return out


async def get_invoices_aggregated_stats(
    session: AsyncSession,
    *,
    client_id: str | None = None,
    project_id: str | None = None,
    status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:

    repo = InvoiceRepository(session)
    rows = await repo.list_invoices_for_aggregation(
        client_id=client_id,
        project_id=project_id,
        status=status,
        date_from=date_from,
        date_to=date_to,
    )
    by_eff: dict[str, int] = {}
    by_cur: dict[str, dict[str, Decimal]] = {}
    total_amount_all = Decimal(0)
    amount_paid_all = Decimal(0)
    commission_all = Decimal(0)
    for inv in rows:
        eff = effective_invoice_status(inv)
        by_eff[eff] = by_eff.get(eff, 0) + 1
        cur = (inv.currency or "USD").strip().upper()[:10] or "USD"
        b = by_cur.setdefault(
            cur,
            {"count": 0, "totalAmount": Decimal(0), "amountPaid": Decimal(0), "bankCommission": Decimal(0)},
        )
        b["count"] += 1
        b["totalAmount"] += _money4(inv.total_amount)
        b["amountPaid"] += _money4(inv.amount_paid)
        b["bankCommission"] += bank_commission_of(inv)
        total_amount_all += _money4(inv.total_amount)
        amount_paid_all += _money4(inv.amount_paid)
        commission_all += bank_commission_of(inv)
    unpaid_count = 0
    open_balance = Decimal(0)
    for inv in rows:
        bal = invoice_balance(inv)
        if inv.status in ("canceled", "draft"):
            continue
        if bal > 0:
            unpaid_count += 1
            open_balance += bal
    by_currency_out: dict[str, Any] = {}
    for c, v in sorted(by_cur.items()):
        t = v["totalAmount"]
        p = v["amountPaid"]
        by_currency_out[c] = {
            "count": v["count"],
            "totalAmount": float(_money4(t)),
            "amountPaid": float(_money4(p)),
            "balanceDue": float(_money4(t - p - v["bankCommission"])),
        }
    return {
        "totalInvoices": len(rows),
        "byEffectiveStatus": by_eff,
        "byCurrency": by_currency_out,
        "totals": {
            "totalAmount": float(_money4(total_amount_all)),
            "amountPaid": float(_money4(amount_paid_all)),
            "balanceDue": float(_money4(total_amount_all - amount_paid_all - commission_all)),
        },
        "unpaidInvoicesCount": unpaid_count,
        "openBalanceDue": float(_money4(open_balance)),
        "cappedAt": 50_000,
        "isCapped": len(rows) >= 50_000,
    }


async def list_unbilled_time_entries(
    session: AsyncSession,
    *,
    project_id: str,
    date_from: date,
    date_to: date,
) -> list[dict[str, Any]]:
    repo = InvoiceRepository(session)
    q = (
        select(TimeEntryModel)
        .where(
            TimeEntryModel.project_id == project_id,
            TimeEntryModel.work_date >= date_from,
            TimeEntryModel.work_date <= date_to,
            TimeEntryModel.is_billable.is_(True),
            TimeEntryModel.voided_at.is_(None),
        )
        .order_by(TimeEntryModel.work_date, TimeEntryModel.id)
    )
    entries = list((await session.execute(q)).scalars().all())
    rates = await _load_user_rates(session, None)
    cpr = ClientProjectRepository(session)
    proj = await cpr.get_by_id_global(project_id)
    pc = (getattr(proj, "currency", None) or "USD") if proj else "USD"
    all_project_entries = await _load_project_billable_entries(session, project_id)
    all_task_ids = {str(e.task_id) for e in all_project_entries if e.task_id}
    task_ids = {str(e.task_id) for e in entries if e.task_id} | all_task_ids
    tasks_map: dict[str, Any] = {}
    if task_ids:
        rows = (
            await session.execute(
                select(TimeManagerClientTaskModel).where(TimeManagerClientTaskModel.id.in_(list(task_ids)))
            )
        ).scalars().all()
        tasks_map = {str(r.id): r for r in rows}

    projects_map = {project_id: proj} if proj else {}
    package_splits: dict[str, Any] = {}
    if proj and is_hour_package_project(proj):
        _, package_splits = compute_entry_splits_for_project_entries(
            proj,
            all_project_entries,
            date_from=date_from,
            date_to=date_to,
            tasks_map=tasks_map,
        )
    entries, _dropped = deduplicate_entries_for_report(
        entries,
        projects_map=projects_map,
        rates_map=rates,
        tasks_map=tasks_map,
        package_splits=package_splits or None,
    )
    entries, _ = deduplicate_entries_for_report(
        entries,
        projects_map=projects_map,
        rates_map=rates,
        tasks_map=tasks_map,
        ignore_amount=True,
    )
    ids = [e.id for e in entries]
    invoiced = await repo.invoiced_time_entry_ids(ids)

    out: list[dict[str, Any]] = []
    for e in entries:
        if e.id in invoiced:
            continue
        h = dec(e.hours)
        qty = invoice_hours_for_billing(h)
        task = tasks_map.get(str(e.task_id)) if e.task_id else None
        split = package_splits.get(str(e.id)) if package_splits else None
        amt, cur = billable_amount_respecting_package(
            h,
            bool(e.is_billable),
            e.work_date,
            rates.get(e.auth_user_id),
            project_currency=pc,
            time_entry_project_id=e.project_id,
            task=task,
            package_split=split,
            project_row=proj,
        )
        cur = cur or pc
        package_covered = False
        billable_hours = qty
        if proj and is_hour_package_project(proj) and not is_flat_fee_task(task):
            if not split or split.overage_hours <= 0:
                package_covered = True
                billable_hours = Decimal(0)
            else:
                billable_hours = invoice_hours_for_billing(split.overage_hours)
        out.append(
            {
                "id": e.id,
                "authUserId": e.auth_user_id,
                "workDate": e.work_date.isoformat(),
                "hours": float(qty),
                "billableHours": float(billable_hours),
                "roundedHours": float(qty),
                "durationSeconds": int(e.duration_seconds),
                "description": e.description,
                "taskId": str(e.task_id) if e.task_id else None,
                "taskName": ((task.name or "").strip() or None) if task else None,
                "billableAmount": float(_money4(amt)),
                "currency": cur,
                "sourceCurrency": (cur or pc),
                "packageCovered": package_covered,
                "flatFee": is_flat_fee_task(task),
                "coveredHours": float(split.covered_hours) if split else None,
                "overageHours": float(split.overage_hours) if split else None,
            }
        )
    return out


async def list_unbilled_expenses(
    session: AsyncSession,
    *,
    project_id: str,
    date_from: date,
    date_to: date,
) -> list[dict[str, Any]]:
    repo = InvoiceRepository(session)
    rows = await _fetch_expense_report_data(date_from, date_to, None, [project_id])
    candidates = [r for r in rows if r.get("is_reimbursable") and r.get("id")]
    eids = [str(r["id"]) for r in candidates]
    invoiced = await repo.invoiced_expense_ids(eids)
    out: list[dict[str, Any]] = []
    for r in candidates:
        eid = str(r["id"])
        if eid in invoiced:
            continue
        out.append(
            {
                "id": eid,
                "expenseDate": r.get("expense_date"),
                "description": r.get("description"),
                "equivalentAmount": float(r.get("equivalent_amount", 0)),
                "amountUzs": float(r.get("amount_uzs", 0) or 0),
                "exchangeRate": float(r.get("exchange_rate", 0) or 0),
                "status": r.get("status"),
            }
        )
    return out
