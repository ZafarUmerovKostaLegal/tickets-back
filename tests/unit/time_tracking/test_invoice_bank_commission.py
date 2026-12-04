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
    invoice = SimpleNamespace(id="inv-1", bank_commission=None, amount_paid=Decimal("100"), status="partial_paid")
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


def test_bank_commission_is_stored_audited_and_does_not_touch_payments(client):
    http, invoice, added = client
    r = http.put("/invoices/inv-1/bank-commission", json={"amount": "1 234,5"})
    assert r.status_code == 200, r.text
    assert r.json() == {"invoiceId": "inv-1", "bankCommission": "1234.5000"}
    assert invoice.bank_commission == Decimal("1234.5")
    assert invoice.amount_paid == Decimal("100") and invoice.status == "partial_paid"
    assert added[-1].action == "bank_commission_set" and added[-1].actor_auth_user_id == 42
    assert json.loads(added[-1].detail) == {"from": None, "to": "1234.5000"}

    assert http.put("/invoices/inv-1/bank-commission", json={"amount": ""}).json()["bankCommission"] is None
    assert invoice.bank_commission is None and json.loads(added[-1].detail)["from"] == "1234.5000"


@pytest.mark.parametrize("amount", ["-1", "abc", "NaN", "1e20"])
def test_bank_commission_rejects_bad_amounts(client, amount):
    http, invoice, _ = client
    assert http.put("/invoices/inv-1/bank-commission", json={"amount": amount}).status_code == 400
    assert invoice.bank_commission is None


def test_bank_commission_unknown_invoice(client):
    http, _, _ = client
    assert http.put("/invoices/nope/bank-commission", json={"amount": "1"}).status_code == 404
