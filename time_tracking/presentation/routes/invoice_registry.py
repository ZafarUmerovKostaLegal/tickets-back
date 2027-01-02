from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from application.weekly_period import now_in_submit_tz
from infrastructure.database import get_session
from infrastructure.repository_invoice_pdf_files import InvoicePdfFileRepository
from infrastructure.repository_invoice_registry import InvoiceRegistryRepository
from presentation.deps import require_bearer_user

router = APIRouter(prefix="/invoice-registry", tags=["invoice_registry"])


ARCHIVE_YEARS: tuple[str, ...] = ("2025", "2024", "2023", "2022", "2021", "2020", "checklist")
_USD_AMOUNT = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d{2}$")
_USD_BASIS = re.compile(
    r"^[0-9]+(?:\.[0-9]+)?\|[A-Z]{3}\|(?:-|\d{4}-\d{2}-\d{2})(?:\|[0-9]+(?:\.[0-9]+)?)?$"
)
_USD_ROW_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
# The first year kept in the hub; every later one gets its sheets by itself on January 1 (Tashkent time).
FIRST_ACTIVE_YEAR = 2026
SYSTEM_SUFFIX = "-system"
MANUAL_2026_SEED = "manual-excel-2026-v1"
SEED_META_ID = "__seed2026"
SHEET_NAMES: dict[str, str] = {
    "2025": "Инвойс 2025",
    "2024": "Инвойс 2024",
    "2023": "Инвойс 2023",
    "2022": "Инвойс 2022",
    "2021": "Инвойс 2021",
    "2020": "Инвойс 2020",
    "checklist": "check list",
}
COL_ACTIVE: list[dict[str, str]] = [
    {"key": "seqNo", "label": "№"},
    {"key": "billedTo", "label": "Кому выставлено"},
    {"key": "currency", "label": "Валюта"},
    {"key": "amount", "label": "Выставленная сумма"},
    {"key": "details", "label": "Детали (краткое описание за какую работу этот инвойс)"},
    {"key": "partner", "label": "Партнёр"},
    {"key": "issueDate", "label": "Дата выставления"},
    {"key": "dueOrPayment", "label": "Предполагаемая дата оплаты"},
    {"key": "clientNumber", "label": "Номер инвойса для Клиента"},
    {"key": "statusNote", "label": "Статус", "editor": "status"},
    {"key": "advanceFee", "label": "Пред.вознаграждение"},
    {"key": "balance", "label": "Остаток"},
]


def active_registry_years() -> list[int]:
    """Years with a manual and a system sheet, newest first."""
    return list(range(max(now_in_submit_tz().year, FIRST_ACTIVE_YEAR), FIRST_ACTIVE_YEAR - 1, -1))


def manual_year(year_id: str) -> int | None:
    return next((y for y in active_registry_years() if str(y) == year_id), None)


def system_year(year_id: str) -> int | None:
    return manual_year(year_id.removesuffix(SYSTEM_SUFFIX)) if year_id.endswith(SYSTEM_SUFFIX) else None


def _require_manual_year(year_id: str) -> int:
    year = manual_year(year_id)
    if year is None:
        raise HTTPException(status_code=404, detail="Unknown sheet")
    return year


def _has_usd(year_id: str) -> bool:
    return (
        manual_year(year_id) is not None
        or system_year(year_id) is not None
        or (year_id in ARCHIVE_YEARS and year_id != "checklist")
    )


def sheet_name(year_id: str) -> str:
    if (year := system_year(year_id)) is not None:
        return f"{year} (система)"
    if (year := manual_year(year_id)) is not None:
        return f"Инвойс {year}"
    return SHEET_NAMES.get(year_id, year_id)


CANON_STATUSES: set[str] = {
    "Черновик",
    "На согласовании с Клиентом",
    "Выставлен",
    "Оплачен",
}
_CURRENCY_MAP: dict[str, str] = {"USZ": "UZS", "UZD": "UZS", "GBH": "GBP"}
_PARTNER_MAP: dict[str, str] = {
    "AA": "AAA",
    "VG": "VGB",
    "VBG": "VGB",
    "NH": "NFH",
    "NF": "NFH",
    "MD": "MAD",
    "SHYU": "SHMYU",
    "SHMYU": "SHMYU",
    "SHY": "SHMYU",
}


def _parse_amount(raw: str) -> float | None:
    s = (raw or "").strip().replace("\u00a0", "").replace(" ", "")
    if not s or re.fullmatch(r"[-—–]+", s):
        return None
    last_comma = s.rfind(",")
    last_dot = s.rfind(".")
    if last_comma >= 0 and last_dot >= 0:
        if last_comma > last_dot:
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif last_comma >= 0:
        frac = len(s) - last_comma - 1
        s = s.replace(",", ".") if frac in (1, 2) else s.replace(",", "")
    elif last_dot >= 0:
        if s.count(".") > 1:
            s = s.replace(".", "")
        elif s.endswith("."):
            s = s[:-1]
    try:
        n = float(s)
    except ValueError:
        return None
    return n if n > 0 else None


def _normalize_currency(raw: str) -> str:
    t = (raw or "").strip().upper()
    if not t:
        return ""
    return _CURRENCY_MAP.get(t, t)


def _normalize_partner(raw: str) -> str:
    t = (raw or "").strip()
    if not t:
        return ""
    return _PARTNER_MAP.get(t, _PARTNER_MAP.get(t.upper(), t))


def _row_to_payload(row: Any) -> dict[str, str]:
    return {
        "id": str(row.id),
        "seqNo": row.seq_no or "",
        "billedTo": row.billed_to or "",
        "currency": row.currency or "",
        "amount": row.amount or "",
        "details": row.details or "",
        "partner": row.partner or "",
        "issueDate": row.issue_date or "",
        "dueOrPayment": row.due_or_payment or "",
        "clientNumber": row.client_number or "",
        "statusNote": row.status_note or "",
        "advanceFee": row.advance_fee or "",
        "balance": row.balance or "",
    }


class RegistryRowBody(BaseModel):
    id: str | None = None
    seqNo: str = ""
    billedTo: str = ""
    currency: str = ""
    amount: str = ""
    details: str = ""
    partner: str = ""
    issueDate: str = ""
    dueOrPayment: str = ""
    clientNumber: str = ""
    statusNote: str = ""
    advanceFee: str = ""
    balance: str = ""
    uzbSia: str = ""


class RegistryRowsReplaceBody(BaseModel):
    rows: list[RegistryRowBody] = Field(default_factory=list)


class RegistryClientNameBody(BaseModel):
    invoiceIds: list[str] = Field(min_length=1, max_length=5000)
    name: str = Field(default="", max_length=300)


class RegistryUsdItem(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    amountUsd: str = Field(min_length=1, max_length=40)
    basis: str = Field(min_length=1, max_length=160)


class RegistryUsdBody(BaseModel):
    items: list[RegistryUsdItem] = Field(min_length=1, max_length=100)


def clean_registry_usd_item(item: RegistryUsdItem) -> dict[str, str]:
    row_id = item.id.strip()
    amount = item.amountUsd.strip()
    basis = item.basis.strip()
    if not _USD_ROW_ID.fullmatch(row_id) or not _USD_AMOUNT.fullmatch(amount) or not _USD_BASIS.fullmatch(basis):
        raise HTTPException(status_code=400, detail="Некорректная сумма в долларах")
    return {"row_id": row_id, "amount_usd": amount, "basis": basis}


def apply_registry_client_names(rows: list[dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
    """Show the registry name and keep the original next to it, so it can be restored."""
    for row in rows:
        name = names.get(str(row.get("invoiceId") or ""), "")
        if name and name != row["billedTo"]:
            row["billedToOriginal"] = row["billedTo"]
            row["billedTo"] = name
    return rows


async def _attach_usd(repo: InvoiceRegistryRepository, year_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    saved = await repo.usd_snapshots(year_id, [str(row.get("id") or "") for row in rows])
    for row in rows:
        snap = saved.get(str(row.get("id") or ""))
        if snap is None:
            continue
        row["amountUsd"] = snap.amount_usd
        row["amountUsdBasis"] = snap.basis
    return rows


@router.get("/years")
async def list_invoice_registry_years(
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    repo = InvoiceRegistryRepository(session)
    active: list[dict[str, Any]] = []
    for year in active_registry_years():
        manual_id, system_id = str(year), f"{year}{SYSTEM_SUFFIX}"
        active.append({
            "id": manual_id,
            "sheetName": sheet_name(manual_id),
            "mode": "active",
            "rowCount": await repo.count_manual_rows(year),
        })
        active.append({
            "id": system_id,
            "sheetName": sheet_name(system_id),
            "mode": "system",
            "rowCount": await repo.count_system_invoices(year),
        })
    archive_rows = await repo.list_archive_sheets()
    seed_meta = next((r for r in archive_rows if r.year_id == SEED_META_ID), None)
    archive_count_by_id = {
        r.year_id: len(_safe_rows_json(r.rows_json))
        for r in archive_rows
        if r.year_id != SEED_META_ID
    }
    years = [
        *active,
        *[
            {
                "id": y,
                "sheetName": SHEET_NAMES[y],
                "mode": "archive",
                "rowCount": int(archive_count_by_id.get(y, 0)),
            }
            for y in ARCHIVE_YEARS
        ],
    ]
    return {
        "years": years,
        "seedRevision2026": (seed_meta.sheet_name if seed_meta else ""),
    }


def _safe_rows_json(raw: str) -> list[dict[str, Any]]:
    import json

    try:
        parsed = json.loads(raw or "[]")
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [x for x in parsed if isinstance(x, dict)]


@router.get("/statistics")
async def invoice_registry_statistics(
    year: str = Query("2026", description="A year kept in the hub (2026 and later) or «all» for all of them"),
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    one_year = manual_year(year)
    if year != "all" and one_year is None:
        raise HTTPException(status_code=400, detail="Statistics supports only years from 2026 on")
    repo = InvoiceRegistryRepository(session)
    rows = []
    for y in active_registry_years() if one_year is None else [one_year]:
        rows.extend(await repo.list_manual_rows(y))
    by_currency: dict[str, float] = {}
    partner_currency: dict[str, dict[str, float]] = {}
    for row in rows:
        amount = _parse_amount(row.amount or "")
        if amount is None:
            continue
        cur = _normalize_currency(row.currency or "")
        if not cur:
            continue
        by_currency[cur] = by_currency.get(cur, 0.0) + amount
        partner = _normalize_partner(row.partner or "")
        if not partner:
            continue
        if partner not in partner_currency:
            partner_currency[partner] = {}
        partner_currency[partner][cur] = partner_currency[partner].get(cur, 0.0) + amount
    invoiced_by_currency = [
        {"currency": c, "invoiced": round(v, 2)}
        for c, v in sorted(by_currency.items(), key=lambda item: (-item[1], item[0]))
    ]
    currencies = [item["currency"] for item in invoiced_by_currency]
    partners = []
    for partner, amounts in sorted(
        partner_currency.items(),
        key=lambda item: (-max(item[1].values()) if item[1] else 0.0, item[0]),
    ):
        partners.append(
            {
                "partner": partner,
                "amounts": {cur: round(float(amounts.get(cur, 0.0)), 2) for cur in currencies},
            }
        )
    return {
        "year": year,
        "invoicedByCurrency": invoiced_by_currency,
        "partnerMatrix": {"currencies": currencies, "partners": partners},
    }


@router.get("/{year_id}")
async def get_invoice_registry_sheet(
    year_id: str,
    q: str | None = Query(None),
    authorization: str | None = Header(None, alias="Authorization"),
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    repo = InvoiceRegistryRepository(session)
    if (year := manual_year(year_id)) is not None:
        rows = await repo.list_manual_rows(year, q=q)
        payloads = [_row_to_payload(r) for r in rows]
        return {
            "year": year_id,
            "sheetName": sheet_name(year_id),
            "mode": "active",
            "columns": COL_ACTIVE,
            "rows": await _attach_usd(repo, year_id, payloads),
            "statuses": sorted(CANON_STATUSES),
        }
    if (year := system_year(year_id)) is not None:
        rows = await repo.list_system_invoice_rows(year, q=q, authorization=authorization)
        uploaded = await InvoicePdfFileRepository(session).current_meta_by_invoice(
            [str(r.get("invoiceId") or "") for r in rows],
        )
        apply_registry_client_names(rows, await repo.client_names())
        for r in rows:
            pdf = uploaded.get(str(r.get("invoiceId") or ""))
            # Only the current upload is exposed; replaced versions stay hidden in the DB.
            r["pdfFileName"] = pdf.file_name if pdf else ""
            r["pdfUploadedAt"] = pdf.uploaded_at.isoformat() if pdf and pdf.uploaded_at else ""
        return {
            "year": year_id,
            "sheetName": sheet_name(year_id),
            "mode": "system",
            "columns": COL_ACTIVE,
            "rows": await _attach_usd(repo, year_id, rows),
            "statuses": sorted(CANON_STATUSES),
        }
    if year_id not in ARCHIVE_YEARS:
        raise HTTPException(status_code=404, detail="Unknown sheet")
    archive = await repo.get_archive_sheet(year_id)
    rows = _safe_rows_json(archive.rows_json if archive else "[]")
    if _has_usd(year_id):
        rows = await _attach_usd(repo, year_id, rows)
    return {
        "year": year_id,
        "sheetName": sheet_name(year_id),
        "mode": "archive",
        "columns": [],
        "rows": rows,
        "statuses": sorted(CANON_STATUSES),
    }


@router.post("/{year_id}/rows", status_code=201)
async def create_invoice_registry_row(
    year_id: str,
    body: RegistryRowBody,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_bearer_user),
):
    year = _require_manual_year(year_id)
    repo = InvoiceRegistryRepository(session)
    created = await repo.create_manual_row(year, body.model_dump(), updated_by=int(user.get("id") or 0))
    await session.commit()
    return _row_to_payload(created)


@router.patch("/{year_id}/rows/{row_id}")
async def patch_invoice_registry_row(
    year_id: str,
    row_id: str,
    body: dict[str, Any] = Body(...),
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_bearer_user),
):
    year = _require_manual_year(year_id)
    repo = InvoiceRegistryRepository(session)
    row = await repo.get_manual_row(year, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Row not found")
    patched = await repo.patch_manual_row(row, body, updated_by=int(user.get("id") or 0))
    await session.commit()
    return _row_to_payload(patched)


@router.put("/{year_id}/rows/{row_id}")
async def put_invoice_registry_row(
    year_id: str,
    row_id: str,
    body: RegistryRowBody,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_bearer_user),
):
    year = _require_manual_year(year_id)
    repo = InvoiceRegistryRepository(session)
    row = await repo.get_manual_row(year, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Row not found")
    data = body.model_dump()
    data["id"] = row_id
    patched = await repo.patch_manual_row(row, data, updated_by=int(user.get("id") or 0))
    await session.commit()
    return _row_to_payload(patched)


@router.delete("/{year_id}/rows/{row_id}", status_code=204)
async def delete_invoice_registry_row(
    year_id: str,
    row_id: str,
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    year = _require_manual_year(year_id)
    repo = InvoiceRegistryRepository(session)
    deleted = await repo.delete_manual_row(year, row_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Row not found")
    await session.commit()
    return None


@router.put("/{year_id}/rows")
async def replace_invoice_registry_rows(
    year_id: str,
    body: RegistryRowsReplaceBody,
    force: bool = Query(False, description="Allow replacing a non-empty sheet with an empty list"),
    seed_revision: str | None = Query(None, alias="seedRevision"),
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_bearer_user),
):
    year = _require_manual_year(year_id)
    repo = InvoiceRegistryRepository(session)
    existing = await repo.count_manual_rows(year)
    if existing > 0 and len(body.rows) == 0 and not force:
        raise HTTPException(
            status_code=400,
            detail=f"Отказ: пустая замена сотрёт реестр {year}. Передайте force=true для подтверждения.",
        )
    n = await repo.replace_manual_rows(
        year, [r.model_dump() for r in body.rows], updated_by=int(user.get("id") or 0)
    )
    revision = (seed_revision or "").strip()
    if revision and year == FIRST_ACTIVE_YEAR:
        await repo.upsert_archive_sheet(SEED_META_ID, sheet_name=revision, rows=[])
    await session.commit()
    return {"ok": True, "rows": n}


@router.put("/{year_id}/client-name")
async def save_invoice_registry_client_name(
    year_id: str,
    body: RegistryClientNameBody,
    session: AsyncSession = Depends(get_session),
    user: dict = Depends(require_bearer_user),
):
    """Rename the client in the registry only. An empty name brings the original back."""
    year = system_year(year_id)
    if year is None:
        raise HTTPException(status_code=404, detail="Unknown sheet")
    repo = InvoiceRegistryRepository(session)
    saved = await repo.save_client_names(
        year, body.invoiceIds, " ".join(body.name.split()), updated_by=int(user.get("id") or 0)
    )
    if not saved:
        raise HTTPException(status_code=404, detail="Счёт не найден")
    await session.commit()
    return {"ok": True, "saved": len(saved)}


@router.put("/{year_id}/usd")
async def save_invoice_registry_usd(
    year_id: str,
    body: RegistryUsdBody,
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    if not _has_usd(year_id):
        raise HTTPException(status_code=404, detail="Unknown sheet")
    repo = InvoiceRegistryRepository(session)
    saved = await repo.save_usd_snapshots(year_id, [clean_registry_usd_item(item) for item in body.items])
    await session.commit()
    return {"ok": True, "saved": saved}


@router.put("/archive/{year_id}")
async def replace_invoice_registry_archive_sheet(
    year_id: str,
    body: RegistryRowsReplaceBody,
    force: bool = Query(False, description="Allow replacing a non-empty archive sheet with an empty list"),
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_bearer_user),
):
    if year_id not in ARCHIVE_YEARS:
        raise HTTPException(status_code=404, detail="Unknown archive sheet")
    repo = InvoiceRegistryRepository(session)
    existing = await repo.get_archive_sheet(year_id)
    existing_count = len(_safe_rows_json(existing.rows_json if existing else "[]"))
    if existing_count > 0 and len(body.rows) == 0 and not force:
        raise HTTPException(
            status_code=400,
            detail=f"Отказ: пустая замена сотрёт архив {year_id}. Передайте force=true для подтверждения.",
        )
    rows_payload = [r.model_dump(exclude_none=True) for r in body.rows]
    for idx, row in enumerate(rows_payload, start=1):
        rid = str(row.get("id") or "").strip()
        if not rid:
            row["id"] = f"{year_id}-{idx}"
    await repo.upsert_archive_sheet(
        year_id,
        sheet_name=sheet_name(year_id),
        rows=rows_payload,
    )
    await session.commit()
    return {"ok": True, "year": year_id, "rows": len(rows_payload)}

