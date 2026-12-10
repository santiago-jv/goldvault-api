from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")
ISO_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
ISO_DATETIME_RE = re.compile(
    r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?$"
)
YEAR_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")

MovementType = Literal["expense", "income", "saving"]
MovementStatus = Literal["paid", "pending", "cancelled"]
PaymentMethod = Literal["account", "credit_card"]
CurrencyCode = Literal["COP", "USD"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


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


class CreateMovementInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    type: MovementType
    amount: float = Field(gt=0, le=100_000_000_000)
    currency: CurrencyCode = "COP"
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=160)
    account: str | None = Field(default=None, max_length=160)
    payment_method: PaymentMethod = "account"
    credit_card: str | None = Field(default=None, max_length=160)
    source: str | None = Field(default=None, max_length=160)
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus = "paid"
    orig_currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    orig_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    fx_rate: float | None = Field(default=None, gt=0, le=1_000_000)


class UpdateMovementInput(StrictModel):
    date: str | None = Field(default=None, pattern=ISO_DATE_RE.pattern)
    type: MovementType | None = None
    amount: int | None = Field(default=None, gt=0, le=100_000_000_000)
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    payment_method: PaymentMethod | None = None
    source: str | None = Field(default=None, max_length=80)
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus | None = None

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> UpdateMovementInput:
        if not self.model_fields_set:
            raise ValueError("At least one updatable field is required")
        return self


class ListMovementsQuery(StrictModel):
    ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    type: MovementType | None = None
    status: MovementStatus | None = None
    payment_method: PaymentMethod | None = None
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    updated_since: str | None = Field(default=None, pattern=ISO_DATETIME_RE.pattern)
    q: str | None = Field(default=None, max_length=100)
    limit: int = Field(default=50, ge=1, le=200)


class SummaryQuery(StrictModel):
    ym: str | None = Field(default=None, pattern=YEAR_MONTH_RE.pattern)
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)


class CreateGoalInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=160)
    target: int = Field(gt=0, le=100_000_000_000)


class UpsertProfileInput(StrictModel):
    display_name: str | None = Field(default=None, max_length=120)
    avatar: str | None = Field(default=None, max_length=500)


class CategoryInput(StrictModel):
    name: str = Field(max_length=80)
    icon: str = Field(max_length=16)


class UpsertSpaceInput(StrictModel):
    name: str = Field(min_length=1, max_length=160)
    emoji: str = Field(default="💰", max_length=16)
    categories: list[CategoryInput] = Field(max_length=100)
    accounts: list[str] = Field(max_length=50)
    credit_cards: list[str] = Field(default_factory=list, max_length=50)
    sources: list[str] = Field(max_length=50)
    frequents: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    budgets: dict[str, int] = Field(default_factory=dict)
    rec_skipped: list[str] = Field(default_factory=list, max_length=200)


class UpsertMovementInput(StrictModel):
    space_id: str = Field(pattern=SAFE_ID_RE.pattern)
    date: str = Field(pattern=ISO_DATE_RE.pattern)
    type: MovementType
    amount: int = Field(ge=0, le=100_000_000_000)
    desc: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    account: str | None = Field(default=None, max_length=80)
    payment_method: PaymentMethod = "account"
    source: str | None = Field(default=None, max_length=80)
    goal_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    status: MovementStatus = "paid"
    orig_currency: str | None = Field(default=None, pattern=CURRENCY_CODE_RE.pattern)
    orig_amount: float | None = Field(default=None, gt=0, le=100_000_000)
    fx_rate: float | None = Field(default=None, gt=0, le=1_000_000)
    auto_bank: str | None = Field(default=None, max_length=60)
    auto_raw: str | None = Field(default=None, max_length=500)
    auto_reviewed: bool = True


class UpsertGoalInput(StrictModel):
    space_id: str = Field(pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=160)
    target: int = Field(ge=0, le=100_000_000_000)
    achieved_at: str | None = Field(default=None, max_length=40)


def _default_scopes() -> list[Literal["read", "write"]]:
    return ["read", "write"]


class CreateApiKeyInput(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    scopes: list[Literal["read", "write"]] = Field(
        default_factory=_default_scopes, min_length=1, max_length=2
    )


class CreateCreditCardInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    name: str = Field(min_length=1, max_length=80)


class UpsertBudgetInput(StrictModel):
    space_id: str | None = Field(default=None, pattern=SAFE_ID_RE.pattern)
    category: str = Field(min_length=1, max_length=80)
    amount: int = Field(ge=0, le=100_000_000_000)
