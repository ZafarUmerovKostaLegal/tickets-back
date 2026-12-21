from __future__ import annotations

import asyncio
import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from application.invoice_service import outdated_pdf_total
from infrastructure.database import get_session
from presentation import deps
from presentation.routes import invoice_pdf_files, invoices as routes


@pytest.fixture()
def client(monkeypatch):
    invoice = SimpleNamespace(
        id="inv-1", invoice_number="KL-1", bank_commission=None, amount_paid=Decimal("0"),
        total_amount=Decimal("1468.9000"), manual_total_amount=None, pdf_total_amount=None,
        status="sent", viewed_at=None, updated_at=None,
    )
    added: list = []

    class FakeInvoices:
        def __init__(self, _session):
            pass

        async def get_with_children(self, invoice_id: str):
            return invoice if invoice_id == "inv-1" else None

        get = get_with_children

        def add_audit(self, log):
            added.append(log)

    class FakePdfFiles:
        def __init__(self, _session):
            pass

        async def replace(self, **kw):
            return SimpleNamespace(
                id="f1", file_name=kw["file_name"], size_bytes=1, sha256="x", uploaded_at=None, uploaded_by_auth_user_id=42,
            ), None

    class FakeSession:
        def add(self, obj):
            added.append(obj)

        async def commit(self):
            pass

    async def fake_dict(_session, inv, **_kwargs):
        printed = outdated_pdf_total(inv)
        return {"total": str(inv.total_amount), "status": inv.status, "pdf": None if printed is None else str(printed)}

    monkeypatch.setattr(routes, "InvoiceRepository", FakeInvoices)
    monkeypatch.setattr(routes, "invoice_to_dict_async", fake_dict)
    monkeypatch.setattr(invoice_pdf_files, "InvoiceRepository", FakeInvoices)
    monkeypatch.setattr(invoice_pdf_files, "InvoicePdfFileRepository", FakePdfFiles)
    app = FastAPI()
    app.include_router(invoice_pdf_files.router)
    app.include_router(routes.router)

    async def override_session():
        yield FakeSession()

    async def override_user():
        return {"id": 42, "role": "Администратор"}

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[deps.require_bearer_user] = override_user
    with TestClient(app) as http:
        yield http, invoice, added


def put(http, amount, invoice_id="inv-1"):
    return http.put(f"/invoices/{invoice_id}/amount", json={"amount": amount})


def test_pdf_is_outdated_until_a_new_one_is_uploaded(client):
    http, _, added = client
    assert put(http, "1500").json() == {"total": "1500.00", "status": "sent", "pdf": "1468.9000"}
    assert added[-1].action == "amount_changed" and added[-1].actor_auth_user_id == 42
    assert json.loads(added[-1].detail) == {"from": "1468.9000", "to": "1500.00", "status": None}
    # A second change still compares with what the PDF shows, not with the previous amount.
    assert put(http, "1600.505").json() == {"total": "1600.51", "status": "sent", "pdf": "1468.9000"}

    assert http.put("/invoices/inv-1/pdf-file", content=b"%PDF-1.4\n%%EOF").status_code == 200
    assert put(http, "1600.51").json()["pdf"] is None
    assert put(http, "1700").json()["pdf"] == "1600.5100"


def test_typing_the_old_amount_back_clears_the_mark(client):
    http, _, added = client
    put(http, "1500")
    assert put(http, "1468.90").json()["pdf"] is None
    count = len(added)
    assert put(http, "1468.9").status_code == 200 and len(added) == count


def test_paid_status_follows_the_new_amount(client):
    http, invoice, _ = client
    invoice.amount_paid, invoice.status = Decimal("1468.90"), "paid"
    assert put(http, "2000").json()["status"] == "partial_paid"
    assert put(http, "1468.90").json()["status"] == "paid"
    assert invoice.amount_paid == Decimal("1468.90")


@pytest.mark.parametrize("amount", ["0", "-1", "0.001", "abc", "NaN", "1e20", None])
def test_bad_amounts_are_rejected(client, amount):
    http, invoice, added = client
    assert put(http, amount).status_code in (400, 422)
    assert invoice.total_amount == Decimal("1468.9000") and not added


def test_canceled_and_unknown_invoices(client):
    http, invoice, _ = client
    assert put(http, "5", "nope").status_code == 404
    invoice.status = "canceled"
    assert put(http, "5").status_code == 400


def _draft():
    return SimpleNamespace(
        id="d", status="draft", client_id="c", project_id=None, invoice_number="N", issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31), client_note=None, internal_note=None, tax_percent=Decimal("0"), tax2_percent=None,
        discount_percent=None, subtotal=Decimal("100"), discount_amount=Decimal(0), tax_amount=Decimal(0),
        total_amount=Decimal("150"), manual_total_amount=Decimal("150"), pdf_total_amount=Decimal("100"),
        amount_paid=Decimal(0), bank_commission=None, updated_at=None, viewed_at=None,
    )


def test_draft_edits_keep_the_typed_total_until_the_sum_itself_is_edited(monkeypatch):
    import application.invoice_service as service

    class Repo:
        def __init__(self, _session):
            pass

        async def sum_payments(self, _id):
            return Decimal(0)

        def add_audit(self, _log):
            pass

    async def lines(_session, _inv):
        return [SimpleNamespace(line_total=Decimal("100"))]

    monkeypatch.setattr(service, "InvoiceRepository", Repo)
    monkeypatch.setattr(service, "_invoice_lines_for_totals", lines)
    inv = _draft()
    asyncio.run(service.patch_invoice_draft(None, inv, actor_auth_user_id=1, due_date=date(2027, 1, 5), tax_percent=Decimal("0")))
    assert inv.total_amount == Decimal("150")
    asyncio.run(service.patch_invoice_draft(None, inv, actor_auth_user_id=1, tax_percent=Decimal("10")))
    assert inv.manual_total_amount is None and inv.total_amount == Decimal("110")
    asyncio.run(service._recalc_invoice_from_lines(None, inv))
    assert inv.total_amount == Decimal("110")


def test_registry_row_shows_the_amount_printed_in_the_pdf(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from application.invoice_service import _now_utc, set_invoice_total
    from infrastructure.models import TimeManagerClientModel
    from infrastructure.models_invoices import InvoiceModel
    from infrastructure.repository_invoice_registry import InvoiceRegistryRepository

    async def scenario():
        engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'reg.db').as_posix()}")
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: InvoiceModel.metadata.create_all(c))
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            s.add(TimeManagerClientModel(id="c1", name="ADB", created_at=_now_utc()))
            await s.flush()
            inv = InvoiceModel(
                id="i1", client_id="c1", invoice_number="KL-1", issue_date=date(2026, 12, 3), due_date=date(2099, 2, 1),
                currency="USD", status="sent", total_amount=Decimal("1468.90"), amount_paid=Decimal(0), created_at=_now_utc(),
            )
            s.add(inv)
            await s.commit()
            repo = InvoiceRegistryRepository(s)
            assert (await repo.list_system_invoice_rows_2026())[0]["pdfAmount"] == ""
            set_invoice_total(inv, Decimal("1500"))
            await s.commit()
            row = (await repo.list_system_invoice_rows_2026())[0]
            assert (row["amount"], row["pdfAmount"], row["balance"]) == ("1,500.00", "1,468.90", "1,500.00")
        await engine.dispose()

    asyncio.run(scenario())
