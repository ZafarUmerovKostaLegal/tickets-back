"""Read-only check: invoice lines vs the partner-confirmed report and the current rate card.

Usage inside the time_tracking container (cwd /app):
    python -m scripts.diagnose_invoice_rates "S54082/34"
    python -m scripts.diagnose_invoice_rates --all            # every invoice, only mismatches
    python -m scripts.diagnose_invoice_rates --rates "S54082/34"   # rate card history of the people on it

Nothing is written: the session is rolled back at the end.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import or_, select

from application.entry_pricing import _billable_rate_for_entry
from application.report_builder import _load_user_rates
from application.report_snapshot_overrides import merge_frozen_and_overrides
from infrastructure.database import async_session_factory
from infrastructure.models import (
    TimeEntryModel,
    TimeManagerClientModel,
    TimeManagerClientProjectModel,
    TimeTrackingUserModel,
    UserHourlyRateModel,
)
from infrastructure.models_invoices import InvoiceLineItemModel, InvoiceModel
from infrastructure.models_reports import ReportPartnerConfirmationRequestModel, ReportSnapshotRowModel

CENT = Decimal("0.01")


def d(value) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else Decimal(0)
    except Exception:  # noqa: BLE001
        return Decimal(0)


def pick(row: dict, *keys):
    for key in keys:
        if row.get(key) not in (None, ""):
            return row[key]
    return None


def r2(value: Decimal) -> Decimal:
    return value.quantize(CENT)


async def snapshot_rows(session, request_id: str | None) -> tuple[dict[str, dict], str]:
    if not request_id:
        return {}, "нет связи с подтверждённым отчётом"
    req = await session.get(ReportPartnerConfirmationRequestModel, request_id)
    if req is None:
        return {}, f"запрос подтверждения {request_id} не найден"
    out: dict[str, dict] = {}
    rows = (await session.execute(
        select(ReportSnapshotRowModel).where(ReportSnapshotRowModel.snapshot_id == req.snapshot_id)
    )).scalars().all()
    for row in rows:
        frozen = json.loads(row.frozen_data_json or "{}")
        ovr = json.loads(row.overrides_json) if row.overrides_json else None
        data = merge_frozen_and_overrides(frozen if isinstance(frozen, dict) else {}, ovr if isinstance(ovr, dict) else None)
        te = str(pick(data, "timeEntryId", "time_entry_id") or (row.source_id if row.source_type == "time_entry" else "") or "")
        if te:
            out[te] = {**data, "_edited": bool(row.overrides_json)}
    return out, f"отчёт {req.title!r} {req.date_from}…{req.date_to}, статус {req.status}"


async def check(session, inv: InvoiceModel, *, verbose: bool) -> int:
    client = await session.get(TimeManagerClientModel, inv.client_id)
    proj = await session.get(TimeManagerClientProjectModel, inv.project_id) if inv.project_id else None
    lines = (await session.execute(
        select(InvoiceLineItemModel).where(InvoiceLineItemModel.invoice_id == inv.id).order_by(InvoiceLineItemModel.sort_order)
    )).scalars().all()
    snap, snap_note = await snapshot_rows(session, inv.partner_confirmation_request_id)
    entry_ids = [ln.time_entry_id for ln in lines if ln.time_entry_id]
    entries = {}
    if entry_ids:
        for e in (await session.execute(select(TimeEntryModel).where(TimeEntryModel.id.in_(entry_ids)))).scalars():
            entries[str(e.id)] = e
    rates = await _load_user_rates(session, None)
    overrides = json.loads(inv.document_overrides_json) if inv.document_overrides_json else {}

    problems: list[str] = []
    table: list[str] = []
    for ln in lines:
        if ln.line_kind != "time":
            table.append(f"  [{ln.line_kind}] {ln.description[:60]!r} qty={ln.quantity} unit={ln.unit_amount} total={ln.line_total}")
            continue
        e = entries.get(str(ln.time_entry_id or ""))
        s = snap.get(str(ln.time_entry_id or ""))
        qty, unit, total = d(ln.quantity), d(ln.unit_amount), d(ln.line_total)
        fx = d(ln.fx_rate) or Decimal(1)
        src_unit = r2(unit / fx) if fx and fx != 1 else unit
        notes = []
        if unit <= 0 or total <= 0:
            notes.append("в счёте ставка или сумма 0")
        if r2(qty * unit) != r2(total):
            notes.append(f"сумма≠часы×ставка ({r2(qty * unit)} vs {r2(total)})")
        user = "?"
        cur_rate = None
        if e is not None:
            user = str(e.auth_user_id)
            pc = (getattr(proj, "currency", None) or "USD") if proj else "USD"
            cur_rate, _ = _billable_rate_for_entry(
                e.work_date, rates.get(e.auth_user_id), project_currency=pc,
                time_entry_project_id=e.project_id, project_row=proj,
            )
        if s is not None:
            s_hours = d(pick(s, "billableHours", "billable_hours", "hours", "durationHours", "quantity"))
            s_rate = d(pick(s, "billableRate", "billable_rate"))
            s_amount = d(pick(s, "amountToPay", "amount_to_pay", "amount", "lineTotal"))
            user = str(pick(s, "employeeName", "userName") or user)
            if r2(s_hours) != r2(qty):
                notes.append(f"часы: отчёт {r2(s_hours)} / счёт {r2(qty)}")
            if s_rate and r2(s_rate) != r2(src_unit):
                notes.append(f"ставка: отчёт {r2(s_rate)} / счёт {r2(src_unit)}")
            if s_amount and fx == 1 and r2(s_amount) != r2(total):
                notes.append(f"сумма: отчёт {r2(s_amount)} / счёт {r2(total)}")
            if s.get("_edited"):
                notes.append("строка отчёта правилась партнёром")
        elif snap:
            notes.append("записи нет в подтверждённом отчёте")
        if cur_rate is not None and r2(d(cur_rate)) != r2(src_unit):
            notes.append(f"ставка по справочнику сейчас {r2(d(cur_rate))}")
        if e is not None and r2(d(e.hours)) != r2(qty) and r2(d(e.rounded_hours)) != r2(qty):
            notes.append(f"в записи времени {r2(d(e.hours))} ч")
        line = (f"  {e.work_date if e else '?'} {user[:28]:<28} ч={qty:<8} ставка={unit:<10} сумма={total:<10}"
                f"{' fx=' + str(ln.fx_rate) if ln.fx_rate else ''}")
        full = line + (("   <-- " + "; ".join(notes)) if notes else "")
        table.append(full)
        if any(not n.startswith("строка отчёта") for n in notes):
            problems.append(full)

    if verbose or problems:
        print("=" * 110)
        print(f"Счёт {inv.invoice_number} | клиент {client.name if client else inv.client_id} | проект {proj.name if proj else '-'}")
        print(f"  валюта {inv.currency}, статус {inv.status}, выставлен {inv.issue_date}, период {inv.partner_billing_period_from}…{inv.partner_billing_period_to}")
        print(f"  subtotal={inv.subtotal} discount={inv.discount_amount} tax={inv.tax_amount} total={inv.total_amount}")
        print(f"  {snap_note}")
        keys = sorted(k for k in overrides if "billed" in k.lower() or "amount" in k.lower() or "number" in k.lower())
        if keys:
            print("  document_overrides: " + ", ".join(f"{k}={overrides[k]!r}" for k in keys))
        print(f"  строк: {len(lines)}, из них время: {len(entry_ids)}, с расхождениями: {len(problems)}")
        for row in table if verbose else problems:
            print(row)
    return len(problems)


async def print_rates(session, inv: InvoiceModel) -> None:
    """Every billable rate row of the people on the invoice: amount, period, project scope, created/updated.

    Only the time of the last edit is stored: an amount edited in place keeps no previous value
    (that is in the nightly database backups)."""
    lines = (await session.execute(
        select(InvoiceLineItemModel.time_entry_id).where(InvoiceLineItemModel.invoice_id == inv.id)
    )).scalars().all()
    ids = [x for x in lines if x]
    users = sorted({int(u) for u in (await session.execute(
        select(TimeEntryModel.auth_user_id).where(TimeEntryModel.id.in_(ids))
    )).scalars()}) if ids else []
    names = {u.auth_user_id: (u.display_name or u.email) for u in (await session.execute(
        select(TimeTrackingUserModel).where(TimeTrackingUserModel.auth_user_id.in_(users))
    )).scalars()} if users else {}
    projects = {p.id: p.name for p in (await session.execute(select(TimeManagerClientProjectModel))).scalars()}
    print("=" * 110)
    print(f"Ставки сотрудников из счёта {inv.invoice_number} (проект счёта: {projects.get(inv.project_id or '', '-')})")
    for uid in users:
        rows = (await session.execute(
            select(UserHourlyRateModel).where(
                UserHourlyRateModel.auth_user_id == uid, UserHourlyRateModel.rate_kind == "billable"
            ).order_by(UserHourlyRateModel.applies_to_project_id, UserHourlyRateModel.valid_from)
        )).scalars().all()
        print()
        print(f"  {names.get(uid, uid)} (id {uid})")
        if not rows:
            print("    ставок нет")
        for r in rows:
            scope = projects.get(r.applies_to_project_id, r.applies_to_project_id) if r.applies_to_project_id else "общая"
            mark = "  <-- проект счёта" if r.applies_to_project_id and r.applies_to_project_id == inv.project_id else ""
            changed = f"изменена {r.updated_at:%Y-%m-%d %H:%M}" if r.updated_at else "не менялась"
            print(f"    {r.amount:>10} {r.currency:<4} действует {r.valid_from or '…'} — {r.valid_to or '…'} | {scope[:40]:<40}"
                  f" | создана {r.created_at:%Y-%m-%d %H:%M} | {changed}{mark}")


async def main() -> None:
    args = sys.argv[1:]
    async with async_session_factory() as session:
        try:
            if args and args[0] == "--all":
                invoices = (await session.execute(
                    select(InvoiceModel).where(InvoiceModel.status != "canceled").order_by(InvoiceModel.issue_date)
                )).scalars().all()
                bad = defaultdict(int)
                for inv in invoices:
                    n = await check(session, inv, verbose=False)
                    if n:
                        bad[inv.invoice_number] = n
                print("=" * 110)
                print(f"Проверено счетов: {len(invoices)}, с расхождениями: {len(bad)}")
                return
            rates_mode = bool(args) and args[0] == "--rates"
            if rates_mode:
                args = args[1:]
            needle = args[0] if args else ""
            if not needle:
                print("Укажите номер счёта (или часть) либо --all")
                return
            like = f"%{needle}%"
            invoices = (await session.execute(
                select(InvoiceModel).where(or_(
                    InvoiceModel.invoice_number.ilike(like),
                    InvoiceModel.document_overrides_json.ilike(like),
                ))
            )).scalars().all()
            if not invoices:
                print(f"Счёт с «{needle}» не найден")
            for inv in invoices:
                if rates_mode:
                    await print_rates(session, inv)
                else:
                    await check(session, inv, verbose=True)
        finally:
            await session.rollback()


if __name__ == "__main__":
    asyncio.run(main())
