from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal, Optional, Self

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class HealthResponse(BaseModel):
    status: str
    service: str
    timestamp: datetime


class UserResponse(BaseModel):


    model_config = ConfigDict(ser_json_exclude_none=False)

    id: int
    email: str
    display_name: Optional[str] = None
    picture: Optional[str] = None
    position: Optional[str] = Field(
        None,
        description="Должность (для подписи в UI каталога TT). Подставляется из auth, если в БД TT пусто.",
    )
    role: str = Field(
        default="",
        description="Роль в модуле TT (user/manager) в ответах справочника не заполняется; для UI используйте position. Права текущего пользователя — из JWT (timeTrackingRole).",
    )
    is_blocked: bool = False
    is_archived: bool = False
    weekly_capacity_hours: Decimal = Field(
        default=Decimal("35"),
        description="Норма часов в неделю (для ёмкости за период)",
    )
    created_at: datetime
    updated_at: Optional[datetime] = None
    is_manual: bool = Field(
        False,
        alias="isManual",
        description="Создан в учёте времени без регистрации в auth",
    )
    can_transfer_time_without_project_access: bool = Field(
        False,
        alias="canTransferTimeWithoutProjectAccess",
        description="Может переносить записи времени на проекты без доступа у владельца записи",
    )


class ManualTimeTrackingUserCreateBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    display_name: str = Field(..., min_length=1, max_length=255, alias="displayName")
    email: Optional[str] = Field(
        None,
        max_length=255,
        description="Необязательно; иначе служебный email manual.*@manual.kostalegal.local",
    )
    position: Optional[str] = Field(None, max_length=256)
    is_archived: bool = Field(False, alias="isArchived")
    weekly_capacity_hours: Optional[Decimal] = Field(
        None,
        gt=0,
        le=168,
        alias="weeklyCapacityHours",
    )


class WeeklyCapacityPatchBody(BaseModel):


    weekly_capacity_hours: Decimal = Field(..., gt=0, le=168, description="Часов в неделю (ёмкость)")


class TransferWithoutProjectAccessPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    enabled: bool = Field(..., description="Разрешить перенос записей без доступа владельца к целевому проекту")


class LifecycleFlagsPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    is_blocked: bool = Field(..., alias="isBlocked")
    is_archived: bool = Field(..., alias="isArchived")


class AuthProfileSyncBody(BaseModel):
    """Sync auth catalog fields into TT without wiping position unless requested."""

    model_config = ConfigDict(populate_by_name=True)

    email: str
    display_name: Optional[str] = Field(None, alias="displayName")
    picture: Optional[str] = None
    role: str = ""
    is_blocked: bool = Field(False, alias="isBlocked")
    is_archived: bool = Field(False, alias="isArchived")
    position: Optional[str] = None
    update_position: bool = Field(False, alias="updatePosition")


class UserUpsertBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    email: str
    display_name: Optional[str] = Field(None, alias="displayName")
    picture: Optional[str] = None
    position: Optional[str] = None
    role: str = ""
    is_blocked: bool = Field(False, alias="isBlocked")
    is_archived: bool = Field(False, alias="isArchived")
    weekly_capacity_hours: Optional[Decimal] = Field(
        None,
        alias="weeklyCapacityHours",
        description="Норма часов в неделю; по умолчанию 35 при создании",
    )


class RateKind(str, Enum):
    billable = "billable"
    cost = "cost"


class HourlyRateOut(BaseModel):


    model_config = ConfigDict(from_attributes=True)

    id: str
    auth_user_id: int
    rate_kind: str
    amount: Decimal
    currency: str
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    applies_to_project_id: Optional[str] = Field(
        None,
        description="Если задан — ставка действует только в этом проекте (имеет приоритет над общей).",
    )
    created_at: datetime
    updated_at: Optional[datetime] = None


class HourlyRateCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rate_kind: RateKind = Field(..., alias="rateKind")
    amount: Decimal
    currency: str = "USD"
    valid_from: Optional[date] = Field(None, alias="validFrom")
    valid_to: Optional[date] = Field(None, alias="validTo")
    applies_to_project_id: Optional[str] = Field(
        None,
        alias="appliesToProjectId",
        description="Привязать ставку к проекту; внутри проекта допускается несколько непересекающихся периодов.",
    )


class HourlyRatePatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    valid_from: Optional[date] = Field(None, alias="validFrom")
    valid_to: Optional[date] = Field(None, alias="validTo")


class HourlyRateChangeFromBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rate_kind: RateKind = Field(..., alias="rateKind")
    amount: Decimal = Field(..., description="Новая ставка, действует с effectiveFrom")
    currency: str = "USD"
    applies_to_project_id: Optional[str] = Field(
        None,
        alias="appliesToProjectId",
        description="Проект для проектной ставки; пусто — общая ставка пользователя.",
    )
    effective_from: date = Field(
        ...,
        alias="effectiveFrom",
        description="С этого дня действует новая ставка; до него — прежняя.",
    )
    source_rate_id: Optional[str] = Field(
        None,
        alias="sourceRateId",
        description="Ставка, с которой выполняется смена; при дубликатах сохраняется как «старая» до даты.",
    )


class HourlyRateChangeFromResult(BaseModel):
    new_rate: HourlyRateOut = Field(..., description="Новый период с новой ставкой")
    closed_rate: Optional[HourlyRateOut] = Field(
        None, description="Прежний период, закрытый днём раньше effectiveFrom"
    )
    before_rate: Optional[HourlyRateOut] = Field(
        None, description="Сохранённый период «до даты» при первом переопределении в проекте"
    )
    updated_rate: Optional[HourlyRateOut] = Field(
        None, description="Период обновлён на месте (начинался ровно с effectiveFrom)"
    )


class TeamWorkloadSummaryOut(BaseModel):
    total_hours: Decimal
    team_capacity_hours: Decimal = Field(
        ...,
        description="Ёмкость за период (Σ weekly×дней/7), для team_workload_percent",
    )
    team_weekly_capacity_hours: Decimal = Field(
        ...,
        description="Сумма недельных норм участников (ч/нед), карточка «Ёмкость команды»",
    )
    billable_hours: Decimal
    non_billable_hours: Decimal
    team_workload_percent: int


class TeamWorkloadMemberOut(BaseModel):
    auth_user_id: int
    display_name: Optional[str] = None
    email: str
    picture: Optional[str] = None
    initials: Optional[str] = None
    capacity_hours: Decimal
    total_hours: Decimal
    billable_hours: Decimal
    non_billable_hours: Decimal
    workload_percent: int
    active_entry_count: int = Field(
        0,
        description="Число активных (не void) записей за период",
    )
    reporting_week_submitted: bool = Field(
        False,
        description="Сдана ли текущая рабочая неделя (сб–пт), пересекающаяся с периодом",
    )


class TeamWorkloadOut(BaseModel):
    date_from: date
    date_to: date
    period_days: int
    summary: TeamWorkloadSummaryOut
    members: list[TeamWorkloadMemberOut]
    project_id: Optional[str] = None
    client_id: Optional[str] = None
    project_name: Optional[str] = None


class TimeEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: str
    auth_user_id: int
    work_date: date

    duration_seconds: int = Field(..., alias="durationSeconds")

    hours: Decimal

    rounded_hours: Decimal = Field(..., alias="roundedHours")
    is_billable: bool
    project_id: Optional[str] = None
    project_name: Optional[str] = Field(None, alias="projectName")
    client_id: Optional[str] = Field(None, alias="clientId")
    client_name: Optional[str] = Field(None, alias="clientName")
    task_id: Optional[str] = None
    task_name: Optional[str] = Field(None, alias="taskName")
    description: Optional[str] = None
    external_reference_url: Optional[str] = Field(None, alias="externalReferenceUrl")
    scope_color: Optional[str] = Field(
        None,
        alias="scopeColor",
        description="Подсветка строки в отчёте (#RRGGBB).",
        max_length=7,
    )
    voided_at: Optional[datetime] = Field(
        None,
        alias="voidedAt",
        description="Снята с учёта менеджером/офисом; в суммах и отчётах не учитывается, но отображается в списке сотруднику.",
    )
    voided_by_auth_user_id: Optional[int] = Field(
        None,
        alias="voidedByAuthUserId",
    )
    void_kind: Optional[str] = Field(
        None,
        alias="voidKind",
        description="rejected | reallocated (ярлык причины для UI).",
    )
    created_at: datetime
    updated_at: Optional[datetime] = None

    @computed_field(alias="isVoided")
    @property
    def is_voided(self) -> bool:
        return self.voided_at is not None


class TimeEntryCreateBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    work_date: date = Field(..., alias="workDate")
    duration_seconds: Optional[int] = Field(
        None,
        alias="durationSeconds",
        ge=1,
        description="Длительность в секундах (канон). Приоритетнее hours.",
    )
    hours: Optional[Decimal] = Field(
        None,
        description="Длительность в часах (обратная совместимость). Если передано, seconds = round(hours*3600).",
    )
    is_billable: bool = Field(True, alias="isBillable")
    project_id: Optional[str] = Field(None, alias="projectId")
    task_id: Optional[str] = Field(None, alias="taskId")
    description: Optional[str] = None
    external_reference_url: Optional[str] = Field(
        None,
        alias="externalReferenceUrl",
        max_length=4000,
        description="Внешняя ссылка (тикет, URL) — в отчётах и сверках.",
    )


class TimeEntryPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    work_date: Optional[date] = Field(None, alias="workDate")
    duration_seconds: Optional[int] = Field(None, alias="durationSeconds", ge=1)
    hours: Optional[Decimal] = None
    is_billable: Optional[bool] = Field(None, alias="isBillable")
    project_id: Optional[str] = Field(None, alias="projectId")
    task_id: Optional[str] = Field(None, alias="taskId")
    description: Optional[str] = None
    external_reference_url: Optional[str] = Field(
        None,
        alias="externalReferenceUrl",
        max_length=4000,
    )
    scope_color: Optional[str] = Field(
        None,
        alias="scopeColor",
        max_length=7,
        description="Подсветка Scope в отчёте (#RRGGBB); null/пусто — снять цвет.",
    )


class TimeEntryDeleteBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    void_kind: Literal["rejected", "reallocated"] = Field(
        "rejected",
        alias="voidKind",
    )


class TimeEntryEditUnlockBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    work_date: date = Field(..., alias="workDate")


class TimeEntryEditUnlockOut(BaseModel):


    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    work_date: date = Field(..., alias="workDate")
    granted_by_auth_user_id: int = Field(..., alias="grantedByAuthUserId")
    expires_at: datetime = Field(..., alias="expiresAt")
    created_at: datetime = Field(..., alias="createdAt")


class ProjectTimeTrackingAssigneeOut(BaseModel):


    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    display_name: Optional[str] = Field(None, alias="displayName")
    email: str
    position: Optional[str] = None
    is_archived: bool = Field(False, alias="isArchived")
    is_blocked: bool = Field(False, alias="isBlocked")


class ProjectTimeTrackingAssigneesListOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    assignees: list[ProjectTimeTrackingAssigneeOut]


class ProjectParticipantOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    display_name: Optional[str] = Field(None, alias="displayName")
    email: Optional[str] = None
    position: Optional[str] = None
    is_archived: bool = Field(False, alias="isArchived")
    is_blocked: bool = Field(False, alias="isBlocked")
    has_project_access: bool = Field(..., alias="hasProjectAccess")
    has_time_entries: bool = Field(..., alias="hasTimeEntries")
    has_billable_rate: bool = Field(..., alias="hasBillableRate")
    billable_hourly_amount: Optional[float] = Field(None, alias="billableHourlyAmount")
    billable_rate_currency: Optional[str] = Field(None, alias="billableRateCurrency")


class ProjectParticipantsListOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    project_id: str = Field(..., alias="projectId")
    client_id: str = Field(..., alias="clientId")
    currency: str
    uses_shared_billable_rate: bool = Field(..., alias="usesSharedBillableRate")
    shared_billable_hourly_amount: Optional[float] = Field(None, alias="sharedBillableHourlyAmount")
    participants: list[ProjectParticipantOut]


class ProjectAccessOut(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    project_ids: list[str] = Field(..., alias="projectIds")


class ProjectAccessPutBody(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    project_ids: list[str] = Field(default_factory=list, alias="projectIds")
    project_billable_hourly_amounts_by_project_id: dict[str, Decimal] = Field(
        default_factory=dict,
        alias="projectBillableHourlyAmountsByProjectId",
        description=(
            "Опционально: для проектов без режима «ставка по проекту» — billable-ставка за час, "
            "привязанная к проекту (как при назначении). Ключ — id проекта."
        ),
    )
    granted_by_auth_user_id: Optional[int] = Field(
        None,
        alias="grantedByAuthUserId",
        description="Кто выдал доступ (прокси gateway подставляет текущего пользователя).",
    )


class TimeManagerClientContactOut(BaseModel):


    model_config = ConfigDict(from_attributes=True)

    id: str
    client_id: str
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    sort_order: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class TimeManagerClientOut(BaseModel):


    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    address: Optional[str] = None
    currency: str
    invoice_due_mode: str
    invoice_due_days_after_issue: Optional[int] = None
    tax_percent: Optional[Decimal] = None
    tax2_percent: Optional[Decimal] = None
    discount_percent: Optional[Decimal] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    contact_name: Optional[str] = None
    contact_phone: Optional[str] = None
    contact_email: Optional[str] = None
    extra_contacts: list[TimeManagerClientContactOut] = Field(default_factory=list)
    is_archived: bool = Field(False, alias="isArchived")
    integration: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class TimeManagerClientCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=500)
    address: Optional[str] = None
    currency: str = Field("USD", max_length=10)
    invoice_due_mode: str = Field("custom", alias="invoiceDueMode", max_length=50)
    invoice_due_days_after_issue: Optional[int] = Field(
        None,
        alias="invoiceDueDaysAfterIssue",
        ge=0,
        le=3650,
    )
    tax_percent: Optional[Decimal] = Field(None, alias="taxPercent", ge=0, le=100)
    tax2_percent: Optional[Decimal] = Field(None, alias="tax2Percent", ge=0, le=100)
    discount_percent: Optional[Decimal] = Field(None, alias="discountPercent", ge=0, le=100)
    phone: Optional[str] = Field(None, max_length=64)
    email: Optional[str] = Field(None, max_length=320)
    contact_name: Optional[str] = Field(None, alias="contactName", max_length=500)
    contact_phone: Optional[str] = Field(None, alias="contactPhone", max_length=64)
    contact_email: Optional[str] = Field(None, alias="contactEmail", max_length=320)
    is_archived: bool = Field(False, alias="isArchived")
    integration: Optional[str] = Field(None, max_length=32)


class TimeManagerClientPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, max_length=500)
    address: Optional[str] = None
    currency: Optional[str] = Field(None, max_length=10)
    invoice_due_mode: Optional[str] = Field(None, alias="invoiceDueMode", max_length=50)
    invoice_due_days_after_issue: Optional[int] = Field(
        None,
        alias="invoiceDueDaysAfterIssue",
        ge=0,
        le=3650,
    )
    tax_percent: Optional[Decimal] = Field(None, alias="taxPercent", ge=0, le=100)
    tax2_percent: Optional[Decimal] = Field(None, alias="tax2Percent", ge=0, le=100)
    discount_percent: Optional[Decimal] = Field(None, alias="discountPercent", ge=0, le=100)
    phone: Optional[str] = Field(None, max_length=64)
    email: Optional[str] = Field(None, max_length=320)
    contact_name: Optional[str] = Field(None, alias="contactName", max_length=500)
    contact_phone: Optional[str] = Field(None, alias="contactPhone", max_length=64)
    contact_email: Optional[str] = Field(None, alias="contactEmail", max_length=320)
    is_archived: Optional[bool] = Field(None, alias="isArchived")
    integration: Optional[str] = Field(None, max_length=32)


class TimeManagerClientContactCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=500)
    phone: Optional[str] = Field(None, max_length=64)
    email: Optional[str] = Field(None, max_length=320)
    sort_order: Optional[int] = Field(None, alias="sortOrder")


class TimeManagerClientContactPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, max_length=500)
    phone: Optional[str] = Field(None, max_length=64)
    email: Optional[str] = Field(None, max_length=320)
    sort_order: Optional[int] = Field(None, alias="sortOrder")


class TimeManagerClientTaskOut(BaseModel):


    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: str
    project_id: str
    name: str
    default_billable_rate: Optional[Decimal] = None
    billable_by_default: bool
    billing_mode: str = Field("hourly", alias="billingMode")
    flat_fee_amount: Optional[Decimal] = Field(None, alias="flatFeeAmount")
    flat_fee_currency: Optional[str] = Field(None, alias="flatFeeCurrency")
    created_at: datetime
    updated_at: Optional[datetime] = None


class TimeManagerClientTaskCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=500)
    default_billable_rate: Optional[Decimal] = Field(None, alias="defaultBillableRate", ge=0)
    billable_by_default: bool = Field(True, alias="billableByDefault")
    billing_mode: str = Field("hourly", alias="billingMode")
    flat_fee_amount: Optional[Decimal] = Field(None, alias="flatFeeAmount", ge=0)
    flat_fee_currency: Optional[str] = Field(None, alias="flatFeeCurrency", max_length=10)


class TimeManagerClientTaskPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, max_length=500)
    default_billable_rate: Optional[Decimal] = Field(None, alias="defaultBillableRate", ge=0)
    billable_by_default: Optional[bool] = Field(None, alias="billableByDefault")
    billing_mode: Optional[str] = Field(None, alias="billingMode")
    flat_fee_amount: Optional[Decimal] = Field(None, alias="flatFeeAmount", ge=0)
    flat_fee_currency: Optional[str] = Field(None, alias="flatFeeCurrency", max_length=10)


class TimeManagerClientExpenseCategoryOut(BaseModel):


    model_config = ConfigDict(from_attributes=True)

    id: str
    client_id: str
    name: str
    has_unit_price: bool
    is_archived: bool
    sort_order: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    usage_count: int = 0
    deletable: bool = True


class TimeManagerClientExpenseCategoryCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=500)
    has_unit_price: bool = Field(False, alias="hasUnitPrice")
    sort_order: Optional[int] = Field(None, alias="sortOrder")


class TimeManagerClientExpenseCategoryPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, max_length=500)
    has_unit_price: Optional[bool] = Field(None, alias="hasUnitPrice")
    is_archived: Optional[bool] = Field(None, alias="isArchived")
    sort_order: Optional[int] = Field(None, alias="sortOrder")


class ProjectReportVisibility(str, Enum):
    managers_only = "managers_only"
    all_assigned = "all_assigned"


class ProjectType(str, Enum):


    time_and_materials = "time_and_materials"
    fixed_fee = "fixed_fee"
    non_billable = "non_billable"
    hour_package = "hour_package"
    # Billed hourly like T&M, but with no budget / limit tracking at all.
    no_budget = "no_budget"


class ProjectCurrency(str, Enum):


    USD = "USD"
    UZS = "UZS"
    EUR = "EUR"
    RUB = "RUB"
    GBP = "GBP"


class ProjectRecordsLanguage(str, Enum):
    RU = "RU"
    ENG = "ENG"


class TimeManagerClientProjectOut(BaseModel):


    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: str
    client_id: str
    name: str
    code: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    notes: Optional[str] = None
    report_visibility: str
    project_type: str
    currency: str = "USD"
    billable_rate_type: Optional[str] = None
    project_billable_rate_amount: Optional[Decimal] = Field(
        None,
        alias="projectBillableRateAmount",
        description="Фиксированная оплачиваемая ставка за час по проекту (режим «по проекту»).",
    )
    budget_type: Optional[str] = None
    budget_amount: Optional[Decimal] = None
    progress_budget_amount: Optional[Decimal] = Field(
        None,
        alias="progressBudgetAmount",
        description="Бюджет в валюте проекта для контроля прогресса (T&M, non_billable), если не задан budgetAmount.",
    )
    budget_hours: Optional[Decimal] = None
    budget_resets_every_month: bool = False
    budget_includes_expenses: bool = False
    send_budget_alerts: bool = False
    budget_alert_threshold_percent: Optional[Decimal] = None
    fixed_fee_amount: Optional[Decimal] = None
    package_hours_per_month: Optional[Decimal] = Field(
        None,
        alias="packageHoursPerMonth",
        description="Месячный пакет: N часов за packageFeeAmount.",
    )
    package_fee_amount: Optional[Decimal] = Field(
        None,
        alias="packageFeeAmount",
        description="Фиксированная плата за месячный пакет часов.",
    )
    extra_fixed_fee_amount: Optional[Decimal] = Field(
        None,
        alias="extraFixedFeeAmount",
        description="Сумма, которая добавляется к наработанным часам в каждом счёте по проекту.",
    )
    extra_fixed_fee_description: Optional[str] = Field(
        None,
        alias="extraFixedFeeDescription",
        description="Текст строки фиксированной суммы в счёте.",
    )
    is_archived: bool = Field(False, alias="isArchived")
    is_paused: bool = Field(False, alias="isPaused")
    skip_partner_invoice_confirmation: bool = Field(
        False,
        alias="skipPartnerInvoiceConfirmation",
        description="Проект-исключение: счёт без подтверждения партнёров.",
    )
    records_language: str = Field("ENG", alias="recordsLanguage")
    created_at: datetime
    updated_at: Optional[datetime] = None
    usage_count: int = 0
    deletable: bool = True
    budget_display_value: Optional[float] = Field(None, alias="budgetDisplayValue")
    budget_spent_value: Optional[float] = Field(None, alias="budgetSpentValue")
    budget_remaining_value: Optional[float] = Field(None, alias="budgetRemainingValue")
    budget_progress_percent: Optional[float] = Field(None, alias="budgetProgressPercent")
    logged_hours_value: Optional[float] = Field(None, alias="loggedHoursValue")
    has_budget_configured: Optional[bool] = Field(None, alias="hasBudgetConfigured")
    partner_auth_user_ids: list[int] = Field(
        default_factory=list,
        alias="partnerAuthUserIds",
        description="Партнёры с доступом к проекту (должность/роль org).",
    )
    participant_auth_user_ids: list[int] = Field(
        default_factory=list,
        alias="participantAuthUserIds",
        description="Все сотрудники с доступом к списанию времени на проекте.",
    )


class InitialProjectAccessMember(BaseModel):


    model_config = ConfigDict(populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    billable_hourly_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="billableHourlyAmount",
        description=(
            "Оплачиваемая ставка за час для этого участника на данном проекте; сохраняется с привязкой к проекту."
        ),
    )


class TimeManagerClientProjectCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=500)
    code: Optional[str] = Field(None, max_length=64)
    start_date: Optional[date] = Field(None, alias="startDate")
    end_date: Optional[date] = Field(None, alias="endDate")
    notes: Optional[str] = None
    report_visibility: ProjectReportVisibility = Field(
        ProjectReportVisibility.managers_only,
        alias="reportVisibility",
    )
    project_type: ProjectType = Field(ProjectType.time_and_materials, alias="projectType")
    currency: ProjectCurrency = Field(ProjectCurrency.USD, description="Валюта проекта")
    billable_rate_type: Optional[str] = Field(None, max_length=64, alias="billableRateType")
    project_billable_rate_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="projectBillableRateAmount",
        description="Ставка billable за час по проекту; при режиме «по проекту» копируется на сотрудников с доступом.",
    )
    budget_type: Optional[str] = Field(None, max_length=64, alias="budgetType")
    budget_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="budgetAmount",
        description="Лимит по деньгам в валюте проекта; для fixed_fee — сумма контракта. С budgetHours — пакет «сумма + часы».",
    )
    progress_budget_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="progressBudgetAmount",
        description=(
            "Для time_and_materials и non_billable: плановый бюджет для отслеживания хода проекта. "
            "Учитывается на дашборде, если не задано поле budgetAmount."
        ),
    )
    budget_hours: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="budgetHours",
        description="Лимит часов; вместе с budgetAmount — двойной лимит (часы и деньги одновременно).",
    )
    budget_resets_every_month: bool = Field(False, alias="budgetResetsEveryMonth")
    budget_includes_expenses: bool = Field(False, alias="budgetIncludesExpenses")
    send_budget_alerts: bool = Field(False, alias="sendBudgetAlerts")
    budget_alert_threshold_percent: Optional[Decimal] = Field(
        None,
        ge=0,
        le=100,
        alias="budgetAlertThresholdPercent",
    )
    fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="fixedFeeAmount",
        description="Устарело: сумма фикс-контракта задаётся в budgetAmount. Поле принимается для совместимости.",
    )
    package_hours_per_month: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="packageHoursPerMonth",
        description="Для hour_package: N часов в месяц, включённых в пакет.",
    )
    package_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="packageFeeAmount",
        description="Для hour_package: фиксированная плата $X за месячный пакет.",
    )
    extra_fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="extraFixedFeeAmount",
        description="Дополнительная сумма к часам. Пусто — только наработанные часы.",
    )
    extra_fixed_fee_description: Optional[str] = Field(
        None,
        max_length=500,
        alias="extraFixedFeeDescription",
    )
    records_language: ProjectRecordsLanguage = Field(
        ProjectRecordsLanguage.ENG,
        alias="recordsLanguage",
        description="Язык описаний в записях времени: RU или ENG.",
    )
    is_archived: bool = Field(False, alias="isArchived")
    is_paused: bool = Field(False, alias="isPaused")
    skip_partner_invoice_confirmation: bool = Field(
        False,
        alias="skipPartnerInvoiceConfirmation",
        description="Проект-исключение: счёт без подтверждения партнёров.",
    )
    initial_time_tracking_user_auth_ids: list[int] = Field(
        default_factory=list,
        alias="initialTimeTrackingUserAuthIds",
        description=(
            "Сразу выдать доступ к создаваемому проекту этим пользователям (auth_user_id). "
            "Если пользователя ещё нет в таблице time_tracking_users, он будет подтянут из auth по токену запроса. "
            "Дальше действуют проверки почасовых ставок в валюте проекта и правила партнёра по команде. "
            "Если задан initialProjectAccessMembers, состав команды берётся оттуда (поле ниже может быть пустым)."
        ),
    )
    initial_time_tracking_user_billable_hourly_amounts: list[Optional[Decimal]] = Field(
        default_factory=list,
        alias="initialTimeTrackingUserBillableHourlyAmounts",
        description=(
            "Опционально: billable за час по проекту для каждого id из initialTimeTrackingUserAuthIds "
            "в том же порядке и той же длине. Сохраняется с привязкой к проекту. Несовместимо с initialProjectAccessMembers."
        ),
    )
    initial_project_access_members: list[InitialProjectAccessMember] = Field(
        default_factory=list,
        alias="initialProjectAccessMembers",
        description=(
            "Участники при создании проекта с опциональной billable-ставкой по проекту на человека. "
            "Непустой список заменяет собой initialTimeTrackingUserAuthIds для состава команды."
        ),
    )
    access_granted_by_auth_user_id: int | None = Field(
        None,
        alias="accessGrantedByAuthUserId",
        description="Кто выдал доступ при создании (аудит); опционально.",
    )
    initial_task_names: list[str] | None = Field(
        None,
        alias="initialTaskNames",
        description=(
            "Имена задач из каталога по умолчанию, которые нужно создать вместе с проектом. "
            "None — полный набор по умолчанию; [] — без задач; иначе только указанные имена."
        ),
    )

    @model_validator(mode="after")
    def _initial_access_billable_lists(self) -> Self:
        ids = self.initial_time_tracking_user_auth_ids or []
        amts = self.initial_time_tracking_user_billable_hourly_amounts or []
        members = self.initial_project_access_members or []
        if members and amts:
            raise ValueError(
                "Задайте либо initialProjectAccessMembers, либо пару initialTimeTrackingUserAuthIds + "
                "initialTimeTrackingUserBillableHourlyAmounts, не оба варианта."
            )
        if amts and not ids:
            raise ValueError(
                "initialTimeTrackingUserBillableHourlyAmounts допустим только вместе с initialTimeTrackingUserAuthIds."
            )
        if amts and len(amts) != len(ids):
            raise ValueError(
                "Длина initialTimeTrackingUserBillableHourlyAmounts должна совпадать с initialTimeTrackingUserAuthIds."
            )
        return self


class TimeManagerClientProjectPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, max_length=500)
    code: Optional[str] = Field(None, max_length=64)
    start_date: Optional[date] = Field(None, alias="startDate")
    end_date: Optional[date] = Field(None, alias="endDate")
    notes: Optional[str] = None
    report_visibility: Optional[ProjectReportVisibility] = Field(None, alias="reportVisibility")
    project_type: Optional[ProjectType] = Field(None, alias="projectType")
    currency: Optional[ProjectCurrency] = Field(None, description="Валюта проекта")
    billable_rate_type: Optional[str] = Field(None, max_length=64, alias="billableRateType")
    project_billable_rate_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="projectBillableRateAmount",
    )
    budget_type: Optional[str] = Field(None, max_length=64, alias="budgetType")
    budget_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="budgetAmount",
        description="Лимит по деньгам; для fixed_fee — сумма контракта. С budgetHours — пакет «сумма + часы».",
    )
    progress_budget_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="progressBudgetAmount",
        description="Для T&M и non_billable: бюджет для контроля прогресса, если не задан budgetAmount.",
    )
    budget_hours: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="budgetHours",
        description="Лимит часов; вместе с budgetAmount — двойной лимит.",
    )
    budget_resets_every_month: Optional[bool] = Field(None, alias="budgetResetsEveryMonth")
    budget_includes_expenses: Optional[bool] = Field(None, alias="budgetIncludesExpenses")
    send_budget_alerts: Optional[bool] = Field(None, alias="sendBudgetAlerts")
    budget_alert_threshold_percent: Optional[Decimal] = Field(
        None,
        ge=0,
        le=100,
        alias="budgetAlertThresholdPercent",
    )
    fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="fixedFeeAmount",
        description="Устарело: используйте budgetAmount.",
    )
    package_hours_per_month: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="packageHoursPerMonth",
        description="Для hour_package: N часов в месяц.",
    )
    package_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="packageFeeAmount",
        description="Для hour_package: плата за месячный пакет.",
    )
    extra_fixed_fee_amount: Optional[Decimal] = Field(
        None,
        ge=0,
        alias="extraFixedFeeAmount",
        description="Дополнительная сумма к часам. null очищает исключение.",
    )
    extra_fixed_fee_description: Optional[str] = Field(
        None,
        max_length=500,
        alias="extraFixedFeeDescription",
    )
    records_language: Optional[ProjectRecordsLanguage] = Field(
        None,
        alias="recordsLanguage",
        description="Язык описаний в записях времени: RU или ENG.",
    )
    is_archived: Optional[bool] = Field(None, alias="isArchived")
    is_paused: Optional[bool] = Field(None, alias="isPaused")
    skip_partner_invoice_confirmation: Optional[bool] = Field(
        None,
        alias="skipPartnerInvoiceConfirmation",
        description="Проект-исключение: счёт без подтверждения партнёров.",
    )


class TimeManagerClientProjectCodeHintOut(BaseModel):


    last_code: Optional[str] = None
    suggested_next: Optional[str] = None


class TimeTrackingTeamMemberPreviewOut(BaseModel):
    auth_user_id: int
    display_name: Optional[str] = None
    email: str


class TimeTrackingTeamOut(BaseModel):
    id: str
    name: str
    partner_auth_user_id: int
    partner_display_name: Optional[str] = None
    member_auth_user_ids: list[int] = Field(default_factory=list)
    members: list[TimeTrackingTeamMemberPreviewOut] = Field(default_factory=list)
    is_archived: bool = False
    created_at: datetime
    updated_at: Optional[datetime] = None


class TimeTrackingTeamCreateBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., min_length=1, max_length=255)
    partner_auth_user_id: int = Field(..., alias="partnerAuthUserId")
    member_auth_user_ids: list[int] = Field(default_factory=list, alias="memberAuthUserIds")


class TimeTrackingTeamPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, min_length=1, max_length=255)
    partner_auth_user_id: Optional[int] = Field(None, alias="partnerAuthUserId")
    member_auth_user_ids: Optional[list[int]] = Field(None, alias="memberAuthUserIds")
    is_archived: Optional[bool] = Field(None, alias="isArchived")


class DuplicateArchiveEntryIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    auth_user_id: int = Field(..., alias="authUserId")
    entry_id: str = Field(..., alias="entryId")
    duplicate_group_id: Optional[str] = Field(None, alias="duplicateGroupId")
    user_name: Optional[str] = Field(None, alias="userName")
    task_name: Optional[str] = Field(None, alias="taskName")


class DuplicateArchiveBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    entries: list[DuplicateArchiveEntryIn] = Field(default_factory=list)
