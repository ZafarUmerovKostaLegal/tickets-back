

import re
from decimal import Decimal, ROUND_HALF_UP
from backend_common.org_access import is_partner_equivalent


ALLOWED_STATUSES = frozenset(
    {
        "draft",
        "pending_approval",
        "revision_required",
        "approved",
        "rejected",
        "paid",
        "closed",
        "not_reimbursable",
        "withdrawn",
    }
)


ALLOWED_EXPENSE_TYPES = frozenset(
    {
        "transport",
        "food",
        "accommodation",
        "purchase",
        "services",
        "entertainment",
        "client_expense",
        "partner_expense",
        "company_expense",
        "other",
    }
)


PARTNER_EXPENSE_SUBTYPES = frozenset(
    {
        "partner_fuel",
        "partner_air",
        "partner_meetings_food",
        "partner_shop",
        "partner_misc",
        "partner_general",
    }
)


_EXPENSE_TYPE_ALIASES = {"meals": "food", "office": "services"}


ALLOWED_PAYMENT_METHODS = frozenset({"cash", "transfer", "card"})


REGISTRY_STATUSES = frozenset({"approved", "paid", "closed"})


def calc_equivalent(amount_uzs: Decimal, exchange_rate: Decimal) -> Decimal:

    if exchange_rate <= 0:
        raise ValueError("exchange_rate must be positive")
    return (amount_uzs / exchange_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_expense_type(code: str) -> str:
    c = (code or "").strip()
    c = _EXPENSE_TYPE_ALIASES.get(c, c)
    if c not in ALLOWED_EXPENSE_TYPES:
        raise ValueError(
            f"Недопустимый expenseType: {code!r}. Допустимо: {', '.join(sorted(ALLOWED_EXPENSE_TYPES))}"
        )
    return c


def is_partner_expense(expense_type: str | None) -> bool:
    return (expense_type or "").strip() == "partner_expense"


def is_client_expense(expense_type: str | None) -> bool:
    return (expense_type or "").strip() == "client_expense"


_AUTO_PAID_AUTHOR_TOKENS = (
    frozenset({"shirin", "abdurahmonova"}),
    frozenset({"ширин", "абдурахмонова"}),
    frozenset({"ширин", "абдурахманова"}),
    frozenset({"begalieva", "nigina"}),
    frozenset({"бегалиева", "нигина"}),
)


def is_auto_paid_author(display_name: str | None) -> bool:
    """Authors whose requests may skip approval; which requests do is decided by is_auto_paid_expense."""
    raw = (display_name or "").strip().lower().replace("ё", "е")
    tokens = {part.strip(".,") for part in raw.split() if part.strip(".,")}
    return any(need <= tokens for need in _AUTO_PAID_AUTHOR_TOKENS)


def is_auto_paid_expense(expense_type: str | None, payment_method: str | None) -> bool:
    """Only the office corporate card is paid automatically, and never a client expense."""
    return (payment_method or "").strip().lower() == "card" and not is_client_expense(expense_type)


def is_partner_org_role(role: str | None, position: str | None = None) -> bool:
    """Партнёр по роли или должности (Partner / IT specialist)."""
    return is_partner_equivalent(role, position)


def validate_expense_subtype_rules(expense_type: str, expense_subtype: str | None) -> None:

    if (expense_type or "").strip() != "partner_expense":
        return
    s = (expense_subtype or "").strip()
    if not s or s not in PARTNER_EXPENSE_SUBTYPES:
        raise ValueError(
            f"Для partner_expense укажите expenseSubtype из: {', '.join(sorted(PARTNER_EXPENSE_SUBTYPES))}"
        )


def normalize_payment_method(v: str | None) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    k = s.lower()
    if k not in ALLOWED_PAYMENT_METHODS:
        raise ValueError(
            f"Недопустимый paymentMethod: {v!r}. Допустимо: {', '.join(sorted(ALLOWED_PAYMENT_METHODS))} или пусто"
        )
    return k


def normalize_reimbursement_card_number(v: str | None) -> str:
    s = str(v or "").strip()
    if not s:
        raise ValueError("reimbursementCardNumber is required for paymentMethod=cash")
    if re.search(r"[^0-9\s-]", s):
        raise ValueError("reimbursementCardNumber must contain digits only")
    digits = re.sub(r"[\s-]+", "", s)
    if len(digits) != 16:
        raise ValueError("reimbursementCardNumber must contain exactly 16 digits")
    return digits


def validate_payment_details(
    payment_method: str | None,
    reimbursement_card_number: str | None,
) -> tuple[str, str | None]:
    method = normalize_payment_method(payment_method)
    if method is None:
        raise ValueError("paymentMethod is required")
    if method == "cash":
        return method, normalize_reimbursement_card_number(reimbursement_card_number)
    return method, None


def is_employee_personal_funds_payout(
    payment_method: str | None,
    expense_type: str | None = None,
) -> bool:
    """Employee paid from cash / personal card — company must pay them back."""
    if (expense_type or "").strip() == "partner_expense":
        return False
    return (payment_method or "").strip().lower() == "cash"


def validate_submit_fields(
    *,
    description: str,
    expense_date,
    amount_uzs: Decimal,
    exchange_rate: Decimal,
    expense_type: str,
    expense_subtype: str | None = None,
    is_reimbursable: bool,
    payment_method: str | None,
    reimbursement_card_number: str | None,
    comment: str | None,
    project_id: str | None = None,
    attachment_count: int,
    expense_amount_limit_uzs: Decimal | None,
    payment_document_count: int = 0,
    payment_receipt_count: int = 0,
) -> None:
    if not (description or "").strip():
        raise ValueError("description is required")
    if expense_date is None:
        raise ValueError("expenseDate is required")
    if amount_uzs is None or amount_uzs <= 0:
        raise ValueError("amountUzs must be greater than 0")
    if exchange_rate is None or exchange_rate <= 0:
        raise ValueError("exchangeRate must be greater than 0")
    validate_expense_type(expense_type)
    validate_expense_subtype_rules(expense_type, expense_subtype)
    validate_payment_details(payment_method, reimbursement_card_number)
    if is_reimbursable is None:
        raise ValueError("isReimbursable is required")
    if expense_amount_limit_uzs is not None and amount_uzs > expense_amount_limit_uzs:
        raise ValueError("amountUzs exceeds allowed limit; additional approval may be required")

    if is_partner_expense(expense_type):
        return
    if is_reimbursable:


        if payment_document_count >= 1:
            pass
        elif attachment_count >= 1 and payment_document_count == 0 and payment_receipt_count == 0:

            pass
        else:
            raise ValueError("Для возмещаемого расхода приложите документ для оплаты")
    if (
        is_reimbursable
        and (expense_type or "").strip() == "other"
        and not (comment or "").strip()
    ):
        raise ValueError("comment is required when expenseType is other and the expense is reimbursable")
