

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator


class InvoiceLineCreateSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    line_kind: Literal["manual", "time", "expense"] = Field("manual", alias="lineKind")
    description: Optional[str] = None
    quantity: Optional[Decimal] = None
    unit_amount: Optional[Decimal] = Field(None, alias="unitAmount")
    line_total: Optional[Decimal] = Field(None, alias="lineTotal")
    time_entry_id: Optional[str] = Field(None, alias="timeEntryId")
    expense_request_id: Optional[str] = Field(None, alias="expenseRequestId")


class BilledServiceLineSpec(BaseModel):
    """One client-facing legal-page row when billing a custom total."""

    model_config = ConfigDict(populate_by_name=True)

    description: str = Field(..., min_length=1, max_length=2000)
    amount: Decimal = Field(..., gt=0)

    @field_validator("description", mode="after")
    @classmethod
    def _strip_description(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("description is required")
        return s

    @field_validator("amount", mode="after")
    @classmethod
    def _validate_amount(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError("amount must be greater than 0")
        return v


class InvoiceCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    client_id: str = Field(..., alias="clientId")
    project_id: Optional[str] = Field(None, alias="projectId")
    issue_date: date = Field(..., alias="issueDate")
    due_date: date = Field(..., alias="dueDate")
    invoice_number: Optional[str] = Field(
        None,
        alias="invoiceNumber",
        max_length=64,
        description="Номер счёта; если не задан — автогенерация INV-{year}-{seq}",
    )
    currency: Optional[str] = None
    tax_percent: Optional[Decimal] = Field(None, alias="taxPercent")
    tax2_percent: Optional[Decimal] = Field(None, alias="tax2Percent")
    discount_percent: Optional[Decimal] = Field(None, alias="discountPercent")
    client_note: Optional[str] = Field(None, alias="clientNote")
    internal_note: Optional[str] = Field(None, alias="internalNote")
    lines: Optional[list[InvoiceLineCreateSpec]] = None
    time_entry_ids: Optional[list[str]] = Field(None, alias="timeEntryIds")
    expense_ids: Optional[list[str]] = Field(None, alias="expenseIds")
    partner_billing_period_from: Optional[date] = Field(
        None,
        alias="partnerBillingPeriodFrom",
        description="Начало периода биллинга; весь интервал [from, to] должен входить в подтверждённый период",
    )
    partner_billing_period_to: Optional[date] = Field(
        None,
        alias="partnerBillingPeriodTo",
        description="Конец периода биллинга; вместе с from — подмножество подтверждённых дат по проекту",
    )
    partner_confirmation_request_id: Optional[str] = Field(
        None,
        alias="partnerConfirmationRequestId",
        description="ID запроса подтверждения партнёров, из которого создан счёт",
    )
    defer_partner_confirmation: bool = Field(
        False,
        validation_alias=AliasChoices(
            "deferPartnerConfirmation",
            "skipPartnerInvoiceConfirmation",
        ),
        description=(
            "Выпустить счёт до подписей всех партнёров. "
            "Отчёт должен быть уже отправлен на проверку и остаётся на подписи."
        ),
    )
    billed_amount: Optional[Decimal] = Field(
        None,
        alias="billedAmount",
        description=(
            "Сумма к выставлению клиенту (валюта счёта). "
            "Можно без time/expense: тогда счёт = одна manual-строка. "
            "Если time/expense переданы — они закрываются, а total = эта сумма."
        ),
    )
    service_description: Optional[str] = Field(
        None,
        alias="serviceDescription",
        max_length=2000,
        description="Описание услуги на юридической странице счёта (при billedAmount, одна строка)",
    )
    billed_includes_expenses: bool = Field(
        False,
        alias="billedIncludesExpenses",
        description=(
            "billedAmount уже включает расходы из expenseIds: они закрываются, "
            "но не добавляются к сумме сверху (сводный счёт, доля плательщика)."
        ),
    )
    billed_service_lines: Optional[list[BilledServiceLineSpec]] = Field(
        None,
        alias="billedServiceLines",
        max_length=20,
        description=(
            "Несколько пунктов на юридической странице (описание + сумма). "
            "Сумма пунктов должна совпадать с billedAmount (±0.01). "
            "Если не передано — используется одна строка из serviceDescription."
        ),
    )
    extra_fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="extraFixedFeeAmount",
        description=(
            "Сумма сверх часов в валюте счёта. "
            "0 — не добавлять, даже если на проекте задано исключение. "
            "Если поле не передано — берётся сумма проекта."
        ),
    )
    extra_fixed_fee_description: Optional[str] = Field(
        None,
        alias="extraFixedFeeDescription",
        max_length=500,
        description="Текст строки фиксированной суммы. Пусто — описание с проекта или «Fixed amount».",
    )

    @field_validator("invoice_number", mode="after")
    @classmethod
    def _strip_invoice_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s or None

    @field_validator("partner_confirmation_request_id", mode="after")
    @classmethod
    def _strip_partner_confirmation_request_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s or None

    @field_validator("service_description", mode="after")
    @classmethod
    def _strip_service_description(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s or None

    @field_validator("billed_amount", mode="after")
    @classmethod
    def _validate_billed_amount(cls, v: Optional[Decimal]) -> Optional[Decimal]:
        if v is None:
            return None
        if v <= 0:
            raise ValueError("billedAmount must be greater than 0")
        return v

    @model_validator(mode="after")
    def _validate_billed_service_lines(self) -> "InvoiceCreateBody":
        lines = self.billed_service_lines
        if not lines:
            return self
        if self.billed_amount is None:
            raise ValueError("billedAmount is required when billedServiceLines is set")
        if len(lines) < 1:
            raise ValueError("billedServiceLines must contain at least one item")
        total = sum((ln.amount for ln in lines), Decimal(0))
        if abs(total - self.billed_amount) > Decimal("0.01"):
            raise ValueError("billedServiceLines amounts must sum to billedAmount")
        return self


class PartnerInvoicePreviewQuery(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    project_id: str = Field(..., alias="projectId")
    date_from: date = Field(..., alias="dateFrom")
    date_to: date = Field(..., alias="dateTo")
    currency: Optional[str] = None
    issue_date: Optional[date] = Field(None, alias="issueDate")
    client_id: Optional[str] = Field(None, alias="clientId")


class InvoicePatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    issue_date: Optional[date] = Field(None, alias="issueDate")
    due_date: Optional[date] = Field(None, alias="dueDate")
    invoice_number: Optional[str] = Field(
        None,
        alias="invoiceNumber",
        max_length=64,
        description="Новый номер счёта (только draft; уникальный)",
    )
    client_note: Optional[str] = Field(None, alias="clientNote")
    internal_note: Optional[str] = Field(None, alias="internalNote")
    tax_percent: Optional[Decimal] = Field(None, alias="taxPercent")
    tax2_percent: Optional[Decimal] = Field(None, alias="tax2Percent")
    discount_percent: Optional[Decimal] = Field(None, alias="discountPercent")
    project_id: Optional[str] = Field(None, alias="projectId")
    lines: Optional[list[dict[str, Any]]] = None
    document_overrides: Optional[dict[str, Any]] = Field(
        None,
        alias="documentOverrides",
        description="JSON правок предпросмотра (legal/cover/timeReport); null — очистить",
    )
    extra_fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="extraFixedFeeAmount",
        description="Строка сверх часов в валюте счёта. 0 или null удаляет её из черновика.",
    )
    extra_fixed_fee_description: Optional[str] = Field(
        None,
        alias="extraFixedFeeDescription",
        max_length=500,
    )

    @field_validator("invoice_number", mode="after")
    @classmethod
    def _strip_patch_invoice_number(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s or None


class InvoicePaymentConfirmationBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    document_url: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        validation_alias=AliasChoices("documentUrl", "document_url"),
        description="Ссылка или идентификатор документа, подтверждающего оплату",
    )

    @field_validator("document_url", mode="after")
    @classmethod
    def _strip_document_url(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("document_url")
        return s


class InvoiceAccountingLastPageNotifyBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    pdf_base64: str = Field(
        ...,
        min_length=1,
        alias="pdfBase64",
        description="PDF последней страницы счёта (base64, опционально data-URL)",
    )
    pdf_file_name: Optional[str] = Field(None, alias="pdfFileName")
    client_name: Optional[str] = Field(None, alias="clientName")

    @field_validator("pdf_base64", mode="after")
    @classmethod
    def _strip_pdf_base64(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("pdfBase64")
        return s

    @field_validator("pdf_file_name", "client_name", mode="after")
    @classmethod
    def _strip_optional_str(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        return s or None


class InvoicePaymentBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    amount: Optional[Decimal] = None
    paid_at: Optional[datetime] = Field(None, alias="paidAt")
    payment_method: Optional[str] = Field(None, alias="paymentMethod")
    note: Optional[str] = None

    @field_validator("paid_at", mode="before")
    @classmethod
    def _normalize_paid_at(cls, v: Any) -> Any:
        """Дата из UI часто приходит как DD.MM.YYYY HH:MM — без этого Pydantic отклоняет тело (422)."""
        if v is None or isinstance(v, datetime):
            return v
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            naive_formats = (
                "%d.%m.%Y %H:%M",
                "%d.%m.%Y %H:%M:%S",
                "%d.%m.%Y",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%Y-%m-%d",
            )
            for fmt in naive_formats:
                try:
                    dt = datetime.strptime(s, fmt)
                    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
                except ValueError:
                    continue
            try:
                raw = s.replace("Z", "+00:00")
                dt = datetime.fromisoformat(raw)
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
            except ValueError:
                pass
        return v

    @field_validator("payment_method", "note", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("amount", mode="before")
    @classmethod
    def _normalize_amount(cls, v: Any) -> Any:
        if v is None or isinstance(v, (int, float, Decimal)):
            return v
        if isinstance(v, str):
            s = v.strip().replace(" ", "").replace("\u00a0", "")
            if not s:
                return None
            if "," in s and "." not in s:
                s = s.replace(",", ".")
            elif "," in s and "." in s:
                if s.rfind(",") > s.rfind("."):
                    s = s.replace(".", "").replace(",", ".")
                else:
                    s = s.replace(",", "")
            return s
        return v
