"""Payments are shared by whole-project hours and currencies are kept apart."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from support.service_path import ensure_service_in_path


def _row(**values):
    return {
        "project_id": "p1",
        "client_id": "c1",
        "client_name": "C1",
        "team_id": "t1",
        "team_name": "Alpha",
        "hours": 10.0,
        "billable_hours": 10.0,
        "billable_amount": 0.0,
        "payment": 0.0,
        "currency": "USD",
        **values,
    }


@pytest.fixture
def service():
    ensure_service_in_path("time_tracking")
    from application import labor_statistics_service

    return labor_statistics_service


@pytest.mark.unit
def test_person_gets_only_a_share_of_the_project_payment(service):
    rows = [_row(billable_hours=2.0)]
    service._apply_project_payments(rows, {"p1": (Decimal("1000"), "USD")}, {"p1": 10.0})
    assert rows[0]["payment"] == 200.0


@pytest.mark.unit
def test_all_shares_add_up_to_the_payment(service):
    rows = [_row(billable_hours=h) for h in (2.0, 3.0, 5.0)]
    service._apply_project_payments(rows, {"p1": (Decimal("1000"), "USD")}, {"p1": 10.0})
    assert sum(r["payment"] for r in rows) == 1000.0


@pytest.mark.unit
def test_payment_currency_does_not_relabel_the_accrued_amount(service):
    rows = [_row(billable_amount=1500.0), _row(project_id="p2", billable_hours=0.0)]
    service._apply_project_payments(
        rows, {"p1": (Decimal("12000000"), "UZS"), "p2": (Decimal("5"), "USD")}, {"p1": 10.0}
    )
    assert (rows[0]["currency"], rows[0]["payment_currency"]) == ("USD", "UZS")
    assert rows[1]["payment"] == 0.0


@pytest.mark.unit
def test_kpi_keeps_currencies_apart(service):
    kpi = service._build_kpi(
        [
            _row(billable_amount=1500.0, payment=800.0),
            _row(billable_hours=2.0, billable_amount=3000000.0, currency="UZS"),
        ],
        {"UZS": 500000.0},
    )
    assert kpi["by_currency"] == [
        {"currency": "USD", "billable_amount": 1500.0, "paid_amount": 800.0},
        {"currency": "UZS", "billable_amount": 3500000.0, "paid_amount": 0.0},
    ]
    assert (kpi["billable_amount"], kpi["billable_currency"]) == (1500.0, "USD")
    assert kpi["accrued_rate_per_hour"] == 150.0
    assert (kpi["paid_amount"], kpi["rate_per_hour"]) == (800.0, 80.0)
    assert kpi["billable_hours"] == 12.0


@pytest.mark.unit
def test_kpi_adds_package_fees_in_one_currency(service):
    kpi = service._build_kpi([_row(billable_amount=100.0)], {"USD": 900.0})
    assert kpi["billable_amount"] == 1000.0
    assert kpi["package_fees"] == 900.0
    assert kpi["accrued_rate_per_hour"] == 100.0
    empty = service._build_kpi([])
    assert empty["by_currency"] == []
    assert empty["billable_currency"] == "USD"


@pytest.mark.unit
def test_charts_split_teams_and_clients_by_currency(service):
    charts = service._build_charts(
        [
            _row(billable_amount=100.0, payment=1000.0, payment_currency="UZS"),
            _row(billable_amount=200.0),
        ],
        [],
    )
    finance = {r["currency"]: r for r in charts["by_teams_finance"]}
    assert (finance["USD"]["billable_amount"], finance["USD"]["paid_amount"]) == (300.0, 0.0)
    assert (finance["UZS"]["billable_amount"], finance["UZS"]["paid_amount"]) == (0.0, 1000.0)
    assert {r["currency"] for r in charts["hours_vs_payment"]} == {"USD", "UZS"}


@pytest.mark.unit
async def test_project_hours_ignore_the_viewer_filters(service):
    class Result:
        def all(self):
            return [("p1", Decimal("12.5"))]

    class Session:
        statement = None

        async def execute(self, statement):
            self.statement = statement
            return Result()

    session = Session()
    hours = await service._load_project_billable_hours(
        session, date(2026, 12, 1), date(2026, 12, 31), {"p1"}
    )
    sql = str(session.statement)
    assert hours == {"p1": 12.5}
    assert "is_billable IS true" in sql
    assert "auth_user_id" not in sql
    assert await service._load_project_billable_hours(None, date.today(), date.today(), set()) == {}
