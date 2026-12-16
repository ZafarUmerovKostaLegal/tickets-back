"""Automatic payment covers only the office corporate card of the listed authors."""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from infrastructure.database import Base
from infrastructure.models import ExpenseRequestModel
from infrastructure.repositories import ExpenseRepository
from presentation.routes import expenses

AUTHOR = 7
NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)
CASES = [
    ("card", "services", "paid"),
    ("cash", "services", "pending_approval"),
    ("transfer", "services", "pending_approval"),
    (None, "services", "pending_approval"),
    ("card", "client_expense", "pending_approval"),
]


@pytest.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


async def _add(session, status, method, expense_type):
    session.add(
        ExpenseRequestModel(
            id="KL1",
            description="Taxi",
            expense_date=date(2026, 12, 15),
            amount_uzs=Decimal("1000"),
            exchange_rate=Decimal("12000"),
            equivalent_amount=Decimal("0.08"),
            expense_type=expense_type,
            is_reimbursable=False,
            payment_method=method,
            status=status,
            created_by_user_id=AUTHOR,
            updated_by_user_id=AUTHOR,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    await session.commit()


async def _status(session):
    return (await session.get(ExpenseRequestModel, "KL1", populate_existing=True)).status


@pytest.mark.parametrize("method,expense_type,expected", CASES)
async def test_submit(session, monkeypatch, method, expense_type, expected):
    async def detail(row, _authorization):
        return row

    async def notify(*_args, **_kwargs):
        return None

    monkeypatch.setattr(expenses, "_detail_response", detail)
    monkeypatch.setattr(expenses, "enqueue_notification", notify)
    monkeypatch.setattr(expenses, "validate_submit_fields", lambda **_kwargs: None)
    monkeypatch.setattr(expenses, "check_view_role", lambda _user: None)
    await _add(session, "draft", method, expense_type)
    user = {"id": AUTHOR, "display_name": "Shirin Abdurahmonova", "role": "Сотрудник"}

    await expenses.submit_expense("KL1", user=user, authorization=None, session=session)

    assert await _status(session) == expected


@pytest.mark.parametrize("method,expense_type,expected", CASES)
async def test_open_requests(session, monkeypatch, method, expense_type, expected):
    async def profiles(*_args, **_kwargs):
        return {AUTHOR: {"display_name": "Shirin Abdurahmonova"}}

    monkeypatch.setattr(expenses, "_auto_paid_author_ids", {})
    monkeypatch.setattr(expenses, "fetch_users_by_ids_internal", profiles)
    monkeypatch.setattr(
        expenses, "get_settings", lambda: SimpleNamespace(auth_service_url="http://auth", ws_internal_secret="x")
    )
    await _add(session, "pending_approval", method, expense_type)

    await expenses._auto_pay_open_expenses(ExpenseRepository(session), session, None)

    assert await _status(session) == expected


async def test_already_paid_cash_request_is_left_alone(session):
    await _add(session, "paid", "cash", "services")

    assert await expenses._auto_pay_open_expenses(ExpenseRepository(session), session, None) == (0, 0)
    assert await _status(session) == "paid"
