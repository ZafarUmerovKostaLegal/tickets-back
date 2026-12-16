"""A client renamed in the registry: only the registry shows it, invoices and clients stay as they were."""

from datetime import date

import httpx
import pytest
from sqlalchemy import select

from support.tt_invoice import TT_NOW

URL = "/invoice-registry/2026-system"


@pytest.fixture()
async def registry(tt_db):
    from fastapi import FastAPI

    from infrastructure.database import Base, get_session
    from infrastructure.models_invoices import InvoiceModel
    from presentation.deps import require_bearer_user
    from presentation.routes.invoice_registry import router

    # The registry tables become known only with the import above, after tt_db has created its own.
    await (await tt_db.connection()).run_sync(Base.metadata.create_all)

    for number, day in ((1, date(2026, 3, 1)), (2, date(2026, 4, 1)), (3, date(2025, 4, 1))):
        tt_db.add(InvoiceModel(
            id=f"i{number}", client_id="c1", invoice_number=f"INV-{number}", issue_date=day, due_date=day, created_at=TT_NOW,
        ))
    await tt_db.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = lambda: tt_db
    app.dependency_overrides[require_bearer_user] = lambda: {"id": 7}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def names(client):
    rows = (await client.get(URL)).json()["rows"]
    return [(row["invoiceId"], row["billedTo"], row.get("billedToOriginal")) for row in rows]


async def rename(client, ids, name):
    return await client.put(f"{URL}/client-name", json={"invoiceIds": ids, "name": name})


@pytest.mark.asyncio
async def test_rename_is_kept_in_the_registry_only(registry, tt_db):
    from infrastructure.models import TimeManagerClientModel

    assert await names(registry) == [("i1", "Acme", None), ("i2", "Acme", None)]
    assert (await rename(registry, ["i1"], "  Acme \n Group ")).json() == {"ok": True, "saved": 1}
    assert await names(registry) == [("i1", "Acme Group", "Acme"), ("i2", "Acme", None)]
    assert (await rename(registry, ["i1", "i2"], "Holding")).json()["saved"] == 2
    assert await names(registry) == [("i1", "Holding", "Acme"), ("i2", "Holding", "Acme")]
    assert await tt_db.scalar(select(TimeManagerClientModel.name)) == "Acme"

    await rename(registry, ["i1"], "")
    assert await names(registry) == [("i1", "Acme", None), ("i2", "Holding", "Acme")]


@pytest.mark.asyncio
async def test_unknown_and_other_year_invoices_are_refused(registry):
    assert (await rename(registry, ["nope", "i3"], "X")).status_code == 404
    assert (await rename(registry, [], "X")).status_code == 422
    assert (await rename(registry, ["i1"], "x" * 301)).status_code == 422
