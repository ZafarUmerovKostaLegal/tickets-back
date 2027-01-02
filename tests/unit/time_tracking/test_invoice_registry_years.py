"""Every new year gets its manual and system sheets by itself; the sheets of other years are not touched."""

from datetime import date, datetime, timezone

import httpx
import pytest

from support.tt_invoice import TT_NOW


@pytest.fixture()
async def registry(tt_db, monkeypatch):
    from fastapi import FastAPI

    from infrastructure.database import Base, get_session
    from infrastructure.models_invoices import InvoiceModel
    from presentation.deps import require_bearer_user
    from presentation.routes import invoice_registry

    await (await tt_db.connection()).run_sync(Base.metadata.create_all)
    for number, day in ((1, date(2026, 12, 31)), (2, date(2027, 1, 1))):
        tt_db.add(InvoiceModel(
            id=f"i{number}", client_id="c1", invoice_number=f"INV-{number}", issue_date=day, due_date=day, created_at=TT_NOW,
        ))
    await tt_db.commit()
    app = FastAPI()
    app.include_router(invoice_registry.router)
    app.dependency_overrides[get_session] = lambda: tt_db
    app.dependency_overrides[require_bearer_user] = lambda: {"id": 7}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/invoice-registry") as client:
        client.set_year = lambda y: monkeypatch.setattr(
            invoice_registry, "now_in_submit_tz", lambda: datetime(y, 1, 2, tzinfo=timezone.utc)
        )
        client.set_year(2027)
        yield client


async def active_ids(client):
    years = (await client.get("/years")).json()["years"]
    return [y["id"] for y in years if y["mode"] != "archive"]


@pytest.mark.asyncio
async def test_sheets_follow_the_calendar(registry):
    registry.set_year(2026)
    assert await active_ids(registry) == ["2026", "2026-system"]
    assert (await registry.get("/2027")).status_code == 404
    registry.set_year(2027)
    assert await active_ids(registry) == ["2027", "2027-system", "2026", "2026-system"]
    registry.set_year(2028)
    assert (await active_ids(registry))[:2] == ["2028", "2028-system"]


@pytest.mark.asyncio
async def test_system_sheet_holds_invoices_of_its_year(registry):
    for year, invoice in (("2026", "i1"), ("2027", "i2")):
        sheet = (await registry.get(f"/{year}-system")).json()
        assert sheet["sheetName"] == f"{year} (система)"
        assert [r["invoiceId"] for r in sheet["rows"]] == [invoice]
    body = {"invoiceIds": ["i2"], "name": "X"}
    assert (await registry.put("/2026-system/client-name", json=body)).status_code == 404
    assert (await registry.put("/2027/client-name", json=body)).status_code == 404
    assert (await registry.put("/2027-system/client-name", json=body)).status_code == 200
    usd = {"items": [{"id": "sys-i2", "amountUsd": "1.00", "basis": "1|USD|-"}]}
    assert (await registry.put("/2027-system/usd", json=usd)).status_code == 200
    assert (await registry.put("/2030/usd", json=usd)).status_code == 404


@pytest.mark.asyncio
async def test_manual_rows_of_years_are_separate(registry):
    old = (await registry.post("/2026/rows", json={"id": "a", "currency": "USD", "amount": "100", "partner": "AAA"})).json()
    new = (await registry.post("/2027/rows", json={"currency": "USD", "amount": "5", "partner": "AAA"})).json()
    assert new["id"].startswith("2027-new-")
    assert (await registry.patch(f"/2027/rows/{old['id']}", json={"amount": "1"})).status_code == 404
    assert (await registry.delete(f"/2027/rows/{old['id']}")).status_code == 404
    assert (await registry.patch(f"/2027/rows/{new['id']}", json={"amount": "7"})).json()["amount"] == "7"
    assert (await registry.put("/2027/rows", json={"rows": []})).status_code == 400
    assert (await registry.put("/2027/rows?force=true", json={"rows": []})).status_code == 200
    assert [r["id"] for r in (await registry.get("/2026")).json()["rows"]] == ["a"]
    assert (await registry.post("/2025/rows", json={})).status_code == 404
    assert (await registry.post("/2027-system/rows", json={})).status_code == 404


@pytest.mark.asyncio
async def test_statistics_by_year_and_total(registry):
    await registry.post("/2026/rows", json={"currency": "USD", "amount": "100", "partner": "AAA"})
    await registry.post("/2027/rows", json={"currency": "USD", "amount": "5", "partner": "AAA"})
    for year, total in (("2026", 100), ("2027", 5), ("all", 105)):
        data = (await registry.get("/statistics", params={"year": year})).json()
        assert data["invoicedByCurrency"] == [{"currency": "USD", "invoiced": total}]
    assert (await registry.get("/statistics", params={"year": "2025"})).status_code == 400
