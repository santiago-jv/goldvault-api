from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, TypedDict, runtime_checkable

from app.domain.enums import (
    AccountType,
    ApiScope,
    AuthMethod,
    BudgetPeriod,
    CurrencyCode,
    InterestBasis,
    MovementStatus,
    MovementType,
    PaymentMethod,
    WebhookEvent,
)

__all__ = [
    "AccountRecord",
    "AccountStore",
    "AccountType",
    "ApiKeyRecord",
    "ApiScope",
    "AuthContext",
    "AuthMethod",
    "AuthStore",
    "BudgetPeriod",
    "CategoryDict",
    "CreditCardRecord",
    "CreditCardStore",
    "CurrencyCode",
    "FxRateRecord",
    "FxStore",
    "GoalRecord",
    "GoalStore",
    "GoldVaultStore",
    "InterestBasis",
    "LoanRecord",
    "LoanStore",
    "MovementRecord",
    "MovementStatus",
    "MovementStore",
    "MovementType",
    "PaymentMethod",
    "ProfileRecord",
    "ProfileStore",
    "PublicApiKeyRecord",
    "RecurringRecord",
    "RecurringStore",
    "SpaceRecord",
    "SpaceStore",
    "WebhookEvent",
    "WebhookRecord",
    "WebhookStore",
]


class ApiKeyRecord(TypedDict):
    id: str
    user_id: str
    name: str
    key_prefix: str
    key_hash: str
    scopes: list[str]
    expires_at: str | None
    revoked_at: str | None
    last_used_at: str | None
    created_at: str


class PublicApiKeyRecord(TypedDict):
    id: str
    name: str
    key_prefix: str
    scopes: list[str]
    expires_at: str | None
    revoked_at: str | None
    last_used_at: str | None
    created_at: str


class ProfileRecord(TypedDict, total=False):
    user_id: str
    display_name: str | None
    avatar: str | None
    email: str | None
    email_digest_enabled: bool | None
    updated_at: str


class CategoryDict(TypedDict):
    name: str
    icon: str


class SpaceRecord(TypedDict, total=False):
    id: str
    user_id: str
    name: str
    emoji: str
    categories: list[CategoryDict]
    accounts: list[str]
    credit_cards: list[str]
    sources: list[str]
    frequents: list[dict[str, Any]]
    budgets: dict[str, int]
    rec_skipped: list[str]
    cycle_start_day: int | None
    updated_at: str


class MovementRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    date: str
    due_date: str | None
    type: MovementType | str
    desc: str | None
    amount: int
    category: str | None
    account: str | None
    payment_method: PaymentMethod | str
    status: MovementStatus | str
    goal_id: str | None
    source: str | None
    external_ref: str | None
    idempotency_key: str | None
    installments: dict[str, Any] | None
    orig_currency: str | None
    orig_amount: float | None
    fx_rate: float | None
    auto_bank: str | None
    auto_raw: str | None
    auto_reviewed: bool
    deleted_at: str | None
    created_at: str
    updated_at: str


class GoalRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    name: str
    target: int
    saved: float | None
    linked_account_id: str | None
    achieved_at: str | None
    updated_at: str


class AccountRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    name: str
    type: AccountType | str
    currency: str
    balance: float
    annual_rate: float | None
    excluded: bool
    notes: str | None
    earmarked_loan_id: str | None
    balance_as_of: str | None
    created_at: str
    updated_at: str


class CreditCardRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    name: str
    credit_limit: float
    statement_balance: float
    current_balance: float
    cut_day: int | None
    due_day: int | None
    minimum_payment: float
    annual_rate: float | None
    currency: str
    created_at: str
    updated_at: str


class LoanRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    name: str
    principal: float
    balance: float
    currency: str
    annual_rate: float | None
    term_months: int | None
    cuota: float | None
    first_due_date: str | None
    disbursement_date: str | None
    interest_basis: InterestBasis | str
    payment_day: int | None
    account: str | None
    paid_count: int
    notes: str | None
    created_at: str
    updated_at: str


class RecurringRecord(TypedDict, total=False):
    id: str
    user_id: str
    space_id: str
    desc: str
    amount: float
    category: str
    account: str | None
    credit_card: str | None
    day: int
    active: bool
    last_paid_date: str | None
    created_at: str
    updated_at: str


class FxRateRecord(TypedDict, total=False):
    user_id: str
    rate_date: str
    base: str
    quote: str
    rate: float
    source: str
    updated_at: str


class WebhookRecord(TypedDict, total=False):
    id: str
    user_id: str
    url: str
    events: list[str]
    active: bool
    created_at: str


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    auth_method: AuthMethod | str
    scopes: list[str]
    raw_token: str
    key_id: str | None = None
    key_name: str | None = None


# ── Interface-Segregated Store Protocols (ISP) ───────────────────────────────


@runtime_checkable
class AuthStore(Protocol):
    async def verify_supabase_jwt(self, access_token: str) -> dict[str, str] | None: ...
    async def find_api_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None: ...
    async def touch_api_key_last_used(self, key_id: str) -> None: ...
    async def list_api_keys(self, user_id: str) -> list[PublicApiKeyRecord]: ...
    async def insert_api_key(self, record: dict[str, Any]) -> PublicApiKeyRecord: ...
    async def rotate_api_key(
        self, user_id: str, key_id: str, new_prefix: str, new_hash: str
    ) -> PublicApiKeyRecord | None: ...
    async def revoke_api_key(self, user_id: str, key_id: str) -> bool: ...
    async def delete_api_key(self, user_id: str, key_id: str) -> bool: ...


@runtime_checkable
class ProfileStore(Protocol):
    async def get_profile(self, user_id: str) -> ProfileRecord | None: ...
    async def upsert_profile(self, profile: ProfileRecord) -> ProfileRecord: ...


@runtime_checkable
class SpaceStore(Protocol):
    async def list_spaces(self, user_id: str) -> list[SpaceRecord]: ...
    async def upsert_space(self, space: SpaceRecord) -> SpaceRecord: ...
    async def delete_space(self, user_id: str, space_id: str) -> bool: ...


@runtime_checkable
class MovementStore(Protocol):
    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        before_date: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        external_ref: str | None = None,
        updated_since: str | None = None,
        include_deleted: bool = False,
        limit: int | None = 200,
    ) -> list[MovementRecord]: ...
    async def get_movement(self, user_id: str, movement_id: str) -> MovementRecord | None: ...
    async def find_movement_by_idempotency(
        self,
        user_id: str,
        *,
        idempotency_key: str | None = None,
        external_ref: str | None = None,
    ) -> MovementRecord | None: ...
    async def create_movement(self, movement: MovementRecord) -> MovementRecord: ...
    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord: ...
    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None: ...
    async def delete_movement(self, user_id: str, movement_id: str) -> bool: ...
    async def hard_delete_movement(self, user_id: str, movement_id: str) -> bool: ...


@runtime_checkable
class GoalStore(Protocol):
    async def list_goals(self, user_id: str, space_id: str | None = None) -> list[GoalRecord]: ...
    async def create_goal(self, goal: GoalRecord) -> GoalRecord: ...
    async def upsert_goal(self, goal: GoalRecord) -> GoalRecord: ...
    async def delete_goal(self, user_id: str, goal_id: str) -> bool: ...


@runtime_checkable
class AccountStore(Protocol):
    async def list_accounts(
        self, user_id: str, space_id: str | None = None
    ) -> list[AccountRecord]: ...
    async def upsert_account(self, account: AccountRecord) -> AccountRecord: ...
    async def delete_account_record(self, user_id: str, account_id: str) -> bool: ...


@runtime_checkable
class CreditCardStore(Protocol):
    async def list_credit_cards(
        self, user_id: str, space_id: str | None = None
    ) -> list[CreditCardRecord]: ...
    async def upsert_credit_card(self, card: CreditCardRecord) -> CreditCardRecord: ...
    async def delete_credit_card_record(self, user_id: str, card_id_or_name: str) -> bool: ...


@runtime_checkable
class LoanStore(Protocol):
    async def list_loans(self, user_id: str, space_id: str | None = None) -> list[LoanRecord]: ...
    async def get_loan(self, user_id: str, loan_id: str) -> LoanRecord | None: ...
    async def upsert_loan(self, loan: LoanRecord) -> LoanRecord: ...
    async def delete_loan(self, user_id: str, loan_id: str) -> bool: ...


@runtime_checkable
class RecurringStore(Protocol):
    async def list_recurring(
        self, user_id: str, space_id: str | None = None
    ) -> list[RecurringRecord]: ...
    async def get_recurring(self, user_id: str, rec_id: str) -> RecurringRecord | None: ...
    async def upsert_recurring(self, item: RecurringRecord) -> RecurringRecord: ...
    async def delete_recurring(self, user_id: str, rec_id: str) -> bool: ...


@runtime_checkable
class FxStore(Protocol):
    async def get_fx_rate(
        self, user_id: str, rate_date: str, base: str, quote: str
    ) -> FxRateRecord | None: ...
    async def upsert_fx_rate(self, fx: FxRateRecord) -> FxRateRecord: ...


@runtime_checkable
class WebhookStore(Protocol):
    async def list_webhooks(self, user_id: str) -> list[WebhookRecord]: ...
    async def insert_webhook(self, webhook: WebhookRecord) -> WebhookRecord: ...
    async def delete_webhook(self, user_id: str, webhook_id: str) -> bool: ...


@runtime_checkable
class GrowthStore(Protocol):
    async def create_feedback(self, feedback: dict[str, Any]) -> dict[str, Any]: ...
    async def list_retention_candidates(self) -> list[ProfileRecord]: ...
    async def was_retention_email_sent(
        self, user_id: str, email_kind: str, period_key: str
    ) -> bool: ...
    async def log_retention_email(self, user_id: str, email_kind: str, period_key: str) -> None: ...
    async def list_push_subscriptions(self, user_id: str) -> list[dict[str, Any]]: ...
    async def upsert_push_subscription(self, sub: dict[str, Any]) -> dict[str, Any]: ...
    async def delete_push_subscription(self, user_id: str, endpoint: str | None = None) -> int: ...


@runtime_checkable
class GoldVaultStore(
    AuthStore,
    ProfileStore,
    SpaceStore,
    MovementStore,
    GoalStore,
    AccountStore,
    CreditCardStore,
    LoanStore,
    RecurringStore,
    FxStore,
    WebhookStore,
    GrowthStore,
    Protocol,
):
    """Aggregate persistence protocol composed of domain-specific store interfaces."""
