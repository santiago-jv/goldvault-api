from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.domain.enums import (
    AccountType,
    ApiScope,
    BudgetPeriod,
    CurrencyCode,
    InterestBasis,
    MovementStatus,
    MovementType,
    PaymentMethod,
    WebhookEvent,
)
from app.security.guardrails import validate_public_https_url

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
ISO_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
ISO_DATETIME_RE = re.compile(
    r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?$"
)
YEAR_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


def is_safe_id(value: str) -> bool:
    return bool(SAFE_ID_RE.match(value.strip()))


def is_year_month(value: str) -> bool:
    return bool(YEAR_MONTH_RE.match(value.strip()))


def current_year_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def current_iso_date() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def format_validation_errors(exc: ValidationError) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "body"
        errors.setdefault(loc, []).append(str(err.get("msg", "Invalid value")))
    return errors


class InstallmentsInput(StrictModel):
    count: int = Field(ge=2, le=60)
    first_due_ym: str = Field(pattern=YEAR_MONTH_RE.pattern)


class CreateMovementInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    type: MovementType
    amount: float = Field(gt=0, le=100_000_000_000)
    currency: CurrencyCode = CurrencyCode.COP
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=160)
    account: str | None = Field(default=None, max_length=160)
    payment_method: PaymentMethod = PaymentMethod.ACCOUNT
    credit_card: str | None = Field(default=None, max_length=160)
    destination: str | None = Field(default=None, max_length=160)
    pocket_id: str | None = Field(default=None, max_length=160)
    source: str | None = Field(default=None, max_length=160)
    external_ref: str | None = Field(default=None, max_length=160)
    idempotency_key: str | None = Field(default=None, max_length=160)
    installments: InstallmentsInput | None = None
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus = MovementStatus.PAID
    orig_currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    orig_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    fx_rate: float | None = Field(default=None, gt=0, le=1_000_000)

    @model_validator(mode="after")
    def require_expense_origin(self) -> CreateMovementInput:
        if self.type == MovementType.EXPENSE:
            has_account = bool((self.account or "").strip())
            has_card = bool((self.credit_card or "").strip())
            if not (has_account or has_card):
                raise ValueError(
                    "Origin is required for expenses: specify account (bank, savings, pocket, "
                    "wallet, or cash) or credit_card."
                )
        return self


class BatchMovementsInput(StrictModel):
    items: list[CreateMovementInput] = Field(min_length=1, max_length=100)


class UpdateMovementInput(StrictModel):
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    type: MovementType | None = None
    amount: int | None = Field(default=None, gt=0, le=100_000_000_000)
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    payment_method: PaymentMethod | None = None
    destination: str | None = Field(default=None, max_length=160)
    pocket_id: str | None = Field(default=None, max_length=160)
    source: str | None = Field(default=None, max_length=80)
    external_ref: str | None = Field(default=None, max_length=160)
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus | None = None

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> UpdateMovementInput:
        if not self.model_fields_set:
            raise ValueError("At least one updatable field is required")
        for field in ("type", "status", "amount", "payment_method", "date"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ListMovementsQuery(StrictModel):
    ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    cycle: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    cycle_ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    from_date: str | None = Field(default=None, alias="from", pattern=ISO_DATE_RE.pattern)
    to_date: str | None = Field(default=None, alias="to", pattern=ISO_DATE_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    type: MovementType | None = None
    status: MovementStatus | None = None
    payment_method: PaymentMethod | None = None
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    external_ref: str | None = Field(default=None, max_length=160)
    updated_since: str | None = Field(default=None, pattern=ISO_DATETIME_RE.pattern)
    q: str | None = Field(default=None, max_length=100)
    limit: int = Field(default=50, ge=1, le=200)


class SummaryQuery(StrictModel):
    ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    cycle: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    cycle_ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    from_date: str | None = Field(default=None, alias="from", pattern=ISO_DATE_RE.pattern)
    to_date: str | None = Field(default=None, alias="to", pattern=ISO_DATE_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)


class CreateGoalInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=160)
    target: int = Field(gt=0, le=100_000_000_000)
    saved: float | None = Field(default=None, ge=0, le=100_000_000_000)
    linked_account_id: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)


class SyncInput(StrictModel):
    """Legacy client metadata is accepted but never used for identity or timestamps."""

    id: str | None = Field(default=None, max_length=80)
    user_id: str | None = Field(default=None, max_length=80)
    updated_at: str | None = Field(default=None, max_length=60)
    created_at: str | None = Field(default=None, max_length=60)
    deleted_at: str | None = Field(default=None, max_length=60)


class UpsertProfileInput(SyncInput):
    webhook_token: str | None = Field(default=None, max_length=120)
    default_space_id: str | None = Field(default=None, max_length=80)
    display_name: str | None = Field(default=None, max_length=120)
    avatar: str | None = Field(default=None, max_length=500)
    email: str | None = Field(default=None, max_length=254)
    email_digest_enabled: bool | None = None


class CategoryInput(StrictModel):
    name: str = Field(max_length=80)
    icon: str = Field(max_length=16)


class UpsertSpaceInput(SyncInput):
    # Read-only fields returned by GET /spaces are accepted and ignored for round-trip convenience
    name: str = Field(min_length=1, max_length=160)
    emoji: str = Field(default="💰", max_length=16)
    categories: list[CategoryInput] = Field(max_length=100)
    accounts: list[str] = Field(max_length=50)
    credit_cards: list[str] = Field(default_factory=list, max_length=50)
    sources: list[str] = Field(max_length=50)
    frequents: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    budgets: dict[str, int] = Field(default_factory=dict)
    rec_skipped: list[str] = Field(default_factory=list, max_length=200)
    cycle_start_day: int | None = Field(default=None, ge=1, le=28)


class PatchSpaceInput(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    emoji: str | None = Field(default=None, max_length=16)
    categories: list[CategoryInput] | None = Field(default=None, max_length=100)
    accounts: list[str] | None = Field(default=None, max_length=50)
    credit_cards: list[str] | None = Field(default=None, max_length=50)
    sources: list[str] | None = Field(default=None, max_length=50)
    budgets: dict[str, int] | None = None
    cycle_start_day: int | None = Field(default=None, ge=1, le=28)

    @model_validator(mode="after")
    def require_any_field(self) -> PatchSpaceInput:
        if not self.model_fields_set:
            raise ValueError("At least one updatable space field is required")
        return self


class UpsertMovementInput(SyncInput):
    # Read-only metadata fields from mobile/web client sync queues are accepted and ignored
    space_id: str = Field(pattern=SAFE_ID_RE.pattern)
    date: str = Field(pattern=ISO_DATE_RE.pattern)
    due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    type: MovementType
    amount: int = Field(ge=0, le=100_000_000_000)
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    payment_method: PaymentMethod = PaymentMethod.ACCOUNT
    destination: str | None = Field(default=None, max_length=160)
    pocket_id: str | None = Field(default=None, max_length=160)
    source: str | None = Field(default=None, max_length=80)
    external_ref: str | None = Field(default=None, max_length=160)
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus = MovementStatus.PAID
    orig_currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    orig_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    fx_rate: float | None = Field(default=None, gt=0, le=1_000_000)
    auto_bank: str | None = Field(default=None, max_length=60)
    auto_raw: str | None = Field(default=None, max_length=500)
    auto_reviewed: bool = True

    @model_validator(mode="after")
    def require_expense_origin(self) -> UpsertMovementInput:
        if self.type == MovementType.EXPENSE and not (self.account or "").strip():
            raise ValueError(
                "Origin is required for expenses: specify account (or credit card name "
                "with payment_method='credit_card')."
            )
        return self


class UpsertGoalInput(SyncInput):
    space_id: str = Field(pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=160)
    target: int = Field(ge=0, le=100_000_000_000)
    saved: float | None = Field(default=None, ge=0, le=100_000_000_000)
    linked_account_id: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    achieved_at: str | None = Field(default=None, max_length=40)


class PatchGoalInput(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    target: int | None = Field(default=None, ge=0, le=100_000_000_000)
    saved: float | None = Field(default=None, ge=0, le=100_000_000_000)
    linked_account_id: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    achieved_at: str | None = Field(default=None, max_length=40)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)

    @model_validator(mode="after")
    def require_any_field(self) -> PatchGoalInput:
        if not self.model_fields_set - {"space_id"}:
            raise ValueError("At least one updatable goal field is required")
        return self


def _default_scopes() -> list[ApiScope]:
    return [ApiScope.READ, ApiScope.WRITE]


class CreateApiKeyInput(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    scopes: list[ApiScope] = Field(default_factory=_default_scopes, min_length=1, max_length=2)


# ── P1: Accounts & Balances ──────────────────────────────────────────────────


class CreateAccountInput(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    type: AccountType = AccountType.BANK
    currency: str = Field(default=CurrencyCode.COP, pattern=CURRENCY_CODE_RE.pattern)
    balance: float = Field(default=0.0, ge=-100_000_000_000, le=100_000_000_000)
    annual_rate: float | None = Field(default=None, ge=0, le=100)
    yield_rate: float | None = Field(default=None, ge=0, le=100)
    excluded: bool = False
    notes: str | None = Field(default=None, max_length=500)
    earmarked_loan_id: str | None = Field(default=None, max_length=80)
    balance_as_of: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)


class UpdateAccountInput(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    balance: float | None = Field(default=None, ge=-100_000_000_000, le=100_000_000_000)
    balance_as_of: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    type: AccountType | None = None
    annual_rate: float | None = Field(default=None, ge=0, le=100)
    yield_rate: float | None = Field(default=None, ge=0, le=100)
    excluded: bool | None = None
    notes: str | None = Field(default=None, max_length=500)
    earmarked_loan_id: str | None = Field(default=None, max_length=80)
    reason: str | None = Field(default=None, max_length=160)
    record_adjustment: bool = True
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)

    @model_validator(mode="after")
    def require_any_field(self) -> UpdateAccountInput:
        if not self.model_fields_set - {"space_id", "reason", "record_adjustment"}:
            raise ValueError("At least one updatable account field is required")
        return self


class AccountAdjustmentInput(StrictModel):
    amount: float = Field(ge=-100_000_000_000, le=100_000_000_000)
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    reason: str = Field(min_length=1, max_length=160)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)

    @model_validator(mode="after")
    def require_nonzero(self) -> AccountAdjustmentInput:
        if self.amount == 0:
            raise ValueError("Adjustment amount must be non-zero")
        return self


# ── P1: Credit Cards ─────────────────────────────────────────────────────────


class CreateCreditCardInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=80)
    limit: float | None = Field(default=None, ge=0, le=100_000_000_000)
    cut_day: int | None = Field(default=None, ge=1, le=31)
    due_day: int | None = Field(default=None, ge=1, le=31)
    minimum_payment: float | None = Field(default=None, ge=0, le=100_000_000_000)
    annual_rate: float | None = Field(default=None, ge=0, le=200)
    interest_rate: float | None = Field(default=None, ge=0, le=200)
    rate: float | None = Field(default=None, ge=0, le=200)
    currency: str = Field(default=CurrencyCode.COP, pattern=CURRENCY_CODE_RE.pattern)


class UpdateCreditCardInput(StrictModel):
    limit: float | None = Field(default=None, ge=0, le=100_000_000_000)
    statement_balance: float | None = Field(default=None, ge=0, le=100_000_000_000)
    current_balance: float | None = Field(default=None, ge=0, le=100_000_000_000)
    minimum_payment: float | None = Field(default=None, ge=0, le=100_000_000_000)
    cut_day: int | None = Field(default=None, ge=1, le=31)
    due_day: int | None = Field(default=None, ge=1, le=31)
    annual_rate: float | None = Field(default=None, ge=0, le=200)
    interest_rate: float | None = Field(default=None, ge=0, le=200)
    rate: float | None = Field(default=None, ge=0, le=200)
    currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)

    @model_validator(mode="after")
    def require_any_field(self) -> UpdateCreditCardInput:
        if not self.model_fields_set - {"space_id"}:
            raise ValueError("At least one credit card field is required")
        return self


class PayCreditCardInput(StrictModel):
    amount: float = Field(gt=0, le=100_000_000_000)
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    account: str = Field(min_length=1, max_length=80)
    currency: CurrencyCode = CurrencyCode.COP
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)


# ── P2: Loans & Transfers ────────────────────────────────────────────────────


class CreateLoanInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=120)
    principal: float = Field(gt=0, le=100_000_000_000)
    balance: float | None = Field(default=None, ge=0, le=100_000_000_000)
    currency: str = Field(default="COP", pattern=CURRENCY_CODE_RE.pattern)
    annual_rate: float | None = Field(default=None, ge=0, le=200)
    interest_rate: float | None = Field(default=None, ge=0, le=200)
    rate: float | None = Field(default=None, ge=0, le=200)
    term_months: int | None = Field(default=None, ge=1, le=480)
    cuota: float | None = Field(default=None, gt=0, le=100_000_000_000)
    first_due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    disbursement_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    interest_basis: InterestBasis = InterestBasis.EQUAL_MONTHS
    payment_day: int | None = Field(default=None, ge=1, le=31)
    account: str | None = Field(default=None, min_length=1, max_length=80)
    paid_count: int = Field(default=0, ge=0, le=480)
    notes: str | None = Field(default=None, max_length=300)


class UpdateLoanInput(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    principal: float | None = Field(default=None, gt=0, le=100_000_000_000)
    balance: float | None = Field(default=None, ge=0, le=100_000_000_000)
    annual_rate: float | None = Field(default=None, ge=0, le=200)
    interest_rate: float | None = Field(default=None, ge=0, le=200)
    rate: float | None = Field(default=None, ge=0, le=200)
    term_months: int | None = Field(default=None, ge=1, le=480)
    cuota: float | None = Field(default=None, gt=0, le=100_000_000_000)
    first_due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    disbursement_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    interest_basis: InterestBasis | None = None
    payment_day: int | None = Field(default=None, ge=1, le=31)
    account: str | None = Field(default=None, min_length=1, max_length=80)
    paid_count: int | None = Field(default=None, ge=0, le=480)
    notes: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def require_any_field(self) -> UpdateLoanInput:
        if not self.model_fields_set:
            raise ValueError("At least one updatable loan field is required")
        return self


class PayLoanInput(StrictModel):
    amount: float = Field(gt=0, le=100_000_000_000)
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    account: str = Field(min_length=1, max_length=80)
    extra: bool = False


class CreateTransferInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    from_account: str = Field(min_length=1, max_length=80)
    to_account: str = Field(min_length=1, max_length=80)
    amount: float = Field(gt=0, le=100_000_000_000)
    currency: CurrencyCode = CurrencyCode.COP
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    note: str | None = Field(default=None, max_length=160)
    idempotency_key: str | None = Field(default=None, max_length=160)
    external_ref: str | None = Field(default=None, max_length=160)


# ── P3: Budgets, Recurring, FX & Webhooks ────────────────────────────────────


class UpsertBudgetInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    category: str = Field(min_length=1, max_length=80)
    amount: int = Field(ge=0, le=100_000_000_000)
    currency: str = Field(default=CurrencyCode.COP, pattern=CURRENCY_CODE_RE.pattern)
    period: BudgetPeriod = BudgetPeriod.MONTH
    ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    create_category: bool = False


class PatchBudgetInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    amount: int = Field(ge=0, le=100_000_000_000)


class CreateRecurringInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    desc: str = Field(min_length=1, max_length=160)
    amount: float = Field(gt=0, le=100_000_000_000)
    category: str = Field(min_length=1, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    credit_card: str | None = Field(default=None, max_length=80)
    day: int | None = Field(default=None, ge=1, le=31)
    due_date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    active: bool = True

    @model_validator(mode="after")
    def require_day_or_due_date(self) -> CreateRecurringInput:
        if self.day is None and self.due_date is None:
            raise ValueError("Either day or due_date is required")
        if not ((self.account or "").strip() or (self.credit_card or "").strip()):
            raise ValueError(
                "Origin is required for recurring items: specify account or credit_card."
            )
        return self


class SkipRecurringInput(StrictModel):
    ym: str = Field(pattern=YEAR_MONTH_RE.pattern)


class PayRecurringInput(StrictModel):
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    amount: float | None = Field(default=None, gt=0, le=100_000_000_000)


class CreateFxRateInput(StrictModel):
    date: str = Field(pattern=ISO_DATE_RE.pattern)
    base: str = Field(default=CurrencyCode.USD, pattern=CURRENCY_CODE_RE.pattern)
    quote: str = Field(default=CurrencyCode.COP, pattern=CURRENCY_CODE_RE.pattern)
    rate: float = Field(gt=0, le=1_000_000)
    source: str = Field(default="manual", min_length=1, max_length=60)


class ListTransfersQuery(StrictModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    from_date: str | None = Field(default=None, alias="from", pattern=ISO_DATE_RE.pattern)
    to_date: str | None = Field(default=None, alias="to", pattern=ISO_DATE_RE.pattern)
    limit: int = Field(default=100, ge=1, le=500)


class CreateWebhookInput(StrictModel):
    url: str = Field(min_length=8, max_length=500, pattern=r"^https://.+")
    events: list[WebhookEvent] = Field(min_length=1, max_length=10)

    @field_validator("url")
    @classmethod
    def check_public_https_url(cls, value: str) -> str:
        return validate_public_https_url(value)
