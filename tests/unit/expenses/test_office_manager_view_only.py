"""Office managers see every expense request and add their own, but do not act on requests already sent."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from presentation.deps import is_view_only_office_manager
from presentation.routes import expenses

OFFICE = {"id": 8, "role": "Офис-менеджер", "position": None}


def _row(status, author=8):
    return SimpleNamespace(id="KL1", status=status, created_by_user_id=author, expense_type="services")


def test_who_is_view_only():
    assert is_view_only_office_manager(OFFICE)
    assert not is_view_only_office_manager({**OFFICE, "position": "Partner"})
    assert not is_view_only_office_manager({"id": 1, "role": "Сотрудник"})


@pytest.mark.parametrize("status", ["revision_required", "pending_approval", "withdrawn", "rejected", "approved", "paid"])
def test_sent_request_is_not_deleted(status):
    with pytest.raises(HTTPException) as exc:
        expenses._ensure_can_delete(_row(status), OFFICE)
    assert exc.value.status_code == 403


def test_only_own_draft_is_deleted():
    expenses._ensure_can_delete(_row("draft"), OFFICE)
    with pytest.raises(HTTPException):
        expenses._ensure_can_delete(_row("draft", author=7), OFFICE)
    expenses._ensure_can_delete(_row("pending_approval", author=7), {"id": 7, "role": "Сотрудник"})


async def test_sent_request_is_not_withdrawn(monkeypatch):
    class Repo:
        def __init__(self, _session):
            pass

        async def get_by_id(self, *_args, **_kwargs):
            return _row("pending_approval")

    monkeypatch.setattr(expenses, "ExpenseRepository", Repo)
    with pytest.raises(HTTPException) as exc:
        await expenses.withdraw_expense("KL1", user=OFFICE, authorization=None, session=None)
    assert exc.value.status_code == 403


async def test_viewing_is_open_and_moderation_is_closed():
    await expenses._ensure_access(_row("pending_approval", author=7), OFFICE)
    with pytest.raises(HTTPException) as exc:
        expenses.check_moderate_role(OFFICE)
    assert exc.value.status_code == 403
