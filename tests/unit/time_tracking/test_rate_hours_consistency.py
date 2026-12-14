"""Rate x hours = amount, everywhere a time line is priced.

Amounts are priced on hours rounded to 0.01 (invoice_hours_for_billing). Any rate shown next to an
amount must be derived from the same hours; otherwise the report shows rates that are on no card
(930000 / 0.616667 = 1508107.29 instead of 1500000) and one person splits into several summary rows.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from support.service_path import ensure_service_in_path

ensure_service_in_path("time_tracking")

WORK_DATE = date(2026, 11, 17)
RATES = [Decimal("1500000"), Decimal("3500000"), Decimal("120"), Decimal("95.50"), Decimal("1513634.99")]
# hours as stored: duration in seconds / 3600 with 6 decimals (37 min = 0.616667)
MINUTES = list(range(1, 601))


def _raw_hours(minutes: int) -> Decimal:
    return (Decimal(minutes) / Decimal(60)).quantize(Decimal("0.000001"))


def _card(amount: Decimal, *, project_id: str | None = None):
    from application.entry_pricing import _FallbackRate

    rate = _FallbackRate(amount, "UZS", applies_to_project_id=project_id)
    rate.valid_from = None
    rate.valid_to = None
    return rate


@pytest.mark.parametrize("rate", RATES)
def test_entry_amount_is_rounded_hours_times_card_rate(rate):
    from application.entry_pricing import _billable_amount_for_entry
    from application.money_amounts import money_product_hours_rate
    from application.time_rounding import invoice_hours_for_billing

    for m in MINUTES:
        h = _raw_hours(m)
        amount, _cur = _billable_amount_for_entry(h, True, WORK_DATE, [_card(rate)], project_currency="UZS")
        shown = invoice_hours_for_billing(h)
        assert amount == money_product_hours_rate(shown, rate), (m, h, shown, amount)


@pytest.mark.parametrize("project_id", [None, "p1"])
def test_rate_shown_is_the_rate_the_amount_was_priced_with(project_id):
    """_billable_rate_for_entry (shown in reports/invoices) and _billable_amount_for_entry must pick the same card."""
    from application.entry_pricing import _billable_amount_for_entry, _billable_rate_for_entry
    from application.money_amounts import money_product_hours_rate
    from application.time_rounding import invoice_hours_for_billing

    cards = [_card(Decimal("1500000")), _card(Decimal("2000000"), project_id="p1")]
    for m in (8, 19, 22, 37, 89, 600):
        h = _raw_hours(m)
        amount, _ = _billable_amount_for_entry(
            h, True, WORK_DATE, cards, project_currency="UZS", time_entry_project_id=project_id,
        )
        rate, _ = _billable_rate_for_entry(
            WORK_DATE, cards, project_currency="UZS", time_entry_project_id=project_id,
        )
        assert rate is not None
        assert money_product_hours_rate(invoice_hours_for_billing(h), rate) == amount, (project_id, m)


def test_shared_project_rate_is_shown_and_priced_alike():
    from application.entry_pricing import _billable_amount_for_entry, _billable_rate_for_entry

    amount, _ = _billable_amount_for_entry(
        _raw_hours(37), True, WORK_DATE, [], project_currency="UZS", shared_fallback_amount=Decimal("1500000"),
    )
    rate, _ = _billable_rate_for_entry(
        WORK_DATE, [], project_currency="UZS", shared_fallback_amount=Decimal("1500000"),
    )
    assert (rate, amount) == (Decimal("1500000"), Decimal("930000.00"))


@pytest.mark.parametrize("rate", [r for r in RATES if r == r.to_integral_value()])
def test_preview_line_rate_without_card_uses_rounded_hours(rate):
    """No card rate (e.g. legacy data): rate derived from amount must still give the amount back."""
    from application.money_amounts import money_product_hours_rate
    from application.partner_confirmed_invoice_preview import time_line_unit_amount
    from application.time_rounding import invoice_hours_for_billing

    for m in MINUTES:
        h = _raw_hours(m)
        shown = invoice_hours_for_billing(h)
        total = money_product_hours_rate(shown, rate)
        unit = time_line_unit_amount(None, total, h)
        assert unit == rate, (m, h, unit)
        assert money_product_hours_rate(shown, unit) == total


def test_preview_line_rate_with_card_is_the_card():
    from application.partner_confirmed_invoice_preview import time_line_unit_amount

    assert time_line_unit_amount(Decimal("1500000"), Decimal("930000"), _raw_hours(37)) == Decimal("1500000")
    assert time_line_unit_amount(None, Decimal("0"), Decimal("0")) == Decimal(0)


def test_screenshot_case_is_fixed():
    """17.11.2026 ADA 37 min, 930 000 UZS: was shown as 1 508 107.29."""
    from application.partner_confirmed_invoice_preview import time_line_unit_amount

    assert time_line_unit_amount(None, Decimal("930000"), Decimal("0.616667")) == Decimal("1500000")
    assert time_line_unit_amount(None, Decimal("455000"), Decimal("0.133333")) == Decimal("3500000")
