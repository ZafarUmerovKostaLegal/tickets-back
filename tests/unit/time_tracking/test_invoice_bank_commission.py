from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from infrastructure.database import get_session
from presentation import deps
from presentation.routes import invoices as routes


@pytest.fixture()
def client(monkeypatch):
    invoice = SimpleNamespace(
        id="inv-1", bank_commission=None, amount_paid=Decimal("980"), total_amount=Decimal("1000"),
        status="partial_paid", viewed_at=None, updated_at=None,
    )
    added: list = []

    class FakeRepository:
        def __init__(self, _session):
            pass

        async def get_with_children(self, invoice_id: str):
            return invoice if invoice_id == "inv-1" else None

    class FakeSession:
        def add(self, obj):
            added.append(obj)

        async def commit(self):
            pass

    monkeypatch.setattr(routes, "InvoiceRepository", FakeRepository)

    async def fake_dict(_session, inv, **_kwargs):
        return {"id": inv.id, "status": inv.status, "bankCommission": None if inv.bank_commission is None else float(inv.bank_commission)}

    monkeypatch.setattr(routes, "invoice_to_dict_async", fake_dict)
    app = FastAPI()
    app.include_router(routes.router)

    async def override_session():
        yield FakeSession()

    async def override_user():
        return {"id": 42, "role": "Администратор"}

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[deps.require_bearer_user] = override_user
    with TestClient(app) as http:
        yield http, invoice, added


def test_bank_commission_settles_the_balance_without_touching_payments(client):
    http, invoice, added = client
    r = http.put("/invoices/inv-1/bank-commission", json={"amount": "2 0,0"})
    assert r.status_code == 200, r.text
    assert r.json() == {"id": "inv-1", "status": "paid", "bankCommission": 20.0}
    assert invoice.bank_commission == Decimal("20") and invoice.amount_paid == Decimal("980")
    assert added[-1].action == "bank_commission_set" and added[-1].actor_auth_user_id == 42
    assert json.loads(added[-1].detail) == {"from": None, "to": "20.0000", "status": ["partial_paid", "paid"]}

    assert http.put("/invoices/inv-1/bank-commission", json={"amount": "5"}).json()["status"] == "partial_paid"
    r = http.put("/invoices/inv-1/bank-commission", json={"amount": ""}).json()
    assert r["bankCommission"] is None and r["status"] == "partial_paid"
    assert json.loads(added[-1].detail)["from"] == "5.0000"


def test_balance_and_status_count_the_bank_fee():
    from datetime import date

    from application.invoice_service import effective_invoice_status, invoice_balance, sync_payment_status

    inv = SimpleNamespace(
        total_amount=Decimal("1000"), amount_paid=Decimal("0"), bank_commission=Decimal("20"),
        status="sent", viewed_at=None, due_date=date(2099, 1, 1),
    )
    assert invoice_balance(inv) == Decimal("980")
    assert effective_invoice_status(inv) == "partial_paid"
    inv.amount_paid = Decimal("980")
    assert invoice_balance(inv) == Decimal("0") and effective_invoice_status(inv) == "paid"
    sync_payment_status(inv)
    assert inv.status == "paid"
    inv.amount_paid, inv.bank_commission = Decimal("0"), None
    sync_payment_status(inv)
    assert inv.status == "sent" and invoice_balance(inv) == Decimal("1000")
    inv.status = "draft"
    inv.bank_commission = Decimal("1000")
    sync_payment_status(inv)
    assert inv.status == "draft"


@pytest.mark.parametrize("amount", ["-1", "abc", "NaN", "1e20"])
def test_bank_commission_rejects_bad_amounts(client, amount):
    http, invoice, _ = client
    assert http.put("/invoices/inv-1/bank-commission", json={"amount": amount}).status_code == 400
    assert invoice.bank_commission is None


def test_bank_commission_unknown_invoice(client):
    http, _, _ = client
    assert http.put("/invoices/nope/bank-commission", json={"amount": "1"}).status_code == 404
