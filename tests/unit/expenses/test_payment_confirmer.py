from types import SimpleNamespace

import pytest


@pytest.fixture
def can_confirm(monkeypatch):
    from presentation import deps

    monkeypatch.setattr(
        deps,
        "get_settings",
        lambda: SimpleNamespace(expense_payment_confirmer_email="extra@kostalegal.com"),
    )
    return deps.is_reimbursement_payment_confirmer


@pytest.mark.parametrize(
    "email",
    [
        "aakhmadjonov@kostalegal.com",
        "tester@kostalegal.com",
        " Tester@KostaLegal.com ",
        "extra@kostalegal.com",
    ],
)
def test_listed_emails_confirm_payment(can_confirm, email):
    assert can_confirm({"email": email}) is True


@pytest.mark.parametrize(
    "user",
    [
        {"email": "testeracc@kostalegal.com"},
        {"email": "tester@example.com"},
        {"email": "aakhmadjonov.extra@kostalegal.com"},
        {"email": "oidrisova@kostalegal.com", "display_name": "tester"},
        {"email": None, "display_name": "tester@kostalegal.com"},
        {"email": ""},
        {},
    ],
)
def test_only_the_exact_email_counts(can_confirm, user):
    assert can_confirm(user) is False
