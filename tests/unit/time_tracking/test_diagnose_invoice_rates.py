from datetime import date
from decimal import Decimal

from sqlalchemy import select

from support.tt_invoice import TT_NOW, make_invoice


async def test_diagnosis_flags_a_line_whose_rate_differs_from_the_rate_card(tt_db, capsys):
    from infrastructure.models import TimeEntryModel, UserHourlyRateModel
    from infrastructure.models_invoices import InvoiceLineItemModel
    from scripts.diagnose_invoice_rates import check

    tt_db.add(UserHourlyRateModel(id="r1", auth_user_id=7, rate_kind="billable", amount=Decimal("100"), currency="USD", created_at=TT_NOW))
    tt_db.add(TimeEntryModel(
        id="e1", auth_user_id=7, work_date=date(2026, 11, 10), duration_seconds=7200,
        hours=Decimal("2"), rounded_hours=Decimal("2"), project_id="p1", is_billable=True, created_at=TT_NOW,
    ))
    await tt_db.commit()
    inv = await make_invoice(tt_db, lines=None, time_entry_ids=["e1"])

    assert await check(tt_db, inv, verbose=False) == 0
    assert capsys.readouterr().out == ""

    line = (await tt_db.execute(select(InvoiceLineItemModel).where(InvoiceLineItemModel.invoice_id == inv.id))).scalar_one()
    assert (line.quantity, line.unit_amount, line.line_total) == (Decimal("2"), Decimal("100"), Decimal("200"))
    line.unit_amount = Decimal("90")
    await tt_db.flush()

    assert await check(tt_db, inv, verbose=False) == 1
    out = capsys.readouterr().out
    assert "сумма≠часы×ставка (180.00 vs 200.00)" in out
    assert "ставка по справочнику сейчас 100.00" in out
    assert "нет связи с подтверждённым отчётом" in out


async def test_rate_history_lists_the_rates_of_people_on_the_invoice(tt_db, capsys):
    from infrastructure.models import TimeEntryModel, TimeTrackingUserModel, UserHourlyRateModel
    from scripts.diagnose_invoice_rates import print_rates

    tt_db.add(TimeTrackingUserModel(auth_user_id=7, email="a@x", display_name="Anna", role="", created_at=TT_NOW))
    tt_db.add(UserHourlyRateModel(id="r1", auth_user_id=7, rate_kind="billable", amount=Decimal("100"), currency="USD",
                                  valid_to=date(2026, 10, 31), created_at=TT_NOW))
    tt_db.add(UserHourlyRateModel(id="r2", auth_user_id=7, rate_kind="billable", amount=Decimal("120"), currency="USD",
                                  valid_from=date(2026, 11, 1), applies_to_project_id="p1", created_at=TT_NOW, updated_at=TT_NOW))
    tt_db.add(TimeEntryModel(
        id="e1", auth_user_id=7, work_date=date(2026, 11, 10), duration_seconds=3600,
        hours=Decimal("1"), rounded_hours=Decimal("1"), project_id="p1", is_billable=True, created_at=TT_NOW,
    ))
    await tt_db.commit()
    inv = await make_invoice(tt_db, lines=None, time_entry_ids=["e1"])

    await print_rates(tt_db, inv)
    out = capsys.readouterr().out
    assert "Anna (id 7)" in out
    assert "действует … — 2026-10-31 | общая" in out and "не менялась" in out
    assert "действует 2026-11-01 — … | Falcon" in out and "изменена 2026-11-26 09:00  <-- проект счёта" in out
