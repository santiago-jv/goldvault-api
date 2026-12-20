from __future__ import annotations

from enum import StrEnum

# Single source of truth for API runtime version and domain defaults.
APP_VERSION = "2.2.0"
DEFAULT_USD_COP_RATE = 4200.0
DEFAULT_SPACE_ID = "space_main"
DEFAULT_SPACE_NAME = "Personal"
DEFAULT_CATEGORY_NAME = "Otros"
DEFAULT_FALLBACK_ACCOUNT = "Efectivo"
DEFAULT_FALLBACK_CREDIT_CARD = "Tarjeta de crédito"
DEFAULT_INCOME_SOURCE = "Ingreso"


class MovementType(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"
    SAVING = "saving"
    ADJUSTMENT = "adjustment"
    TRANSFER = "transfer"
    CARD_PAYMENT = "card_payment"
    LOAN_PAYMENT = "loan_payment"


class MovementStatus(StrEnum):
    PAID = "paid"
    PENDING = "pending"
    PLANNED = "planned"
    CANCELLED = "cancelled"


class PaymentMethod(StrEnum):
    ACCOUNT = "account"
    CREDIT_CARD = "credit_card"


class AccountType(StrEnum):
    BANK = "bank"
    SAVINGS = "savings"
    POCKET = "pocket"
    WALLET = "wallet"
    CASH = "cash"


class CurrencyCode(StrEnum):
    COP = "COP"
    USD = "USD"


class BudgetPeriod(StrEnum):
    CYCLE = "cycle"
    MONTH = "month"


class InterestBasis(StrEnum):
    EQUAL_MONTHS = "equal_months"
    CALENDAR_DAYS = "calendar_days"


class WebhookEvent(StrEnum):
    MOVEMENT_CREATED = "movement.created"
    MOVEMENT_UPDATED = "movement.updated"
    MOVEMENT_DELETED = "movement.deleted"


class ApiScope(StrEnum):
    READ = "read"
    WRITE = "write"


class AuthMethod(StrEnum):
    API_KEY = "api-key"
    JWT = "jwt"


LEGACY_DB_TYPES: frozenset[MovementType] = frozenset(
    {MovementType.EXPENSE, MovementType.SAVING, MovementType.INCOME}
)
LEGACY_DB_STATUSES: frozenset[MovementStatus] = frozenset(
    {MovementStatus.PAID, MovementStatus.PENDING, MovementStatus.CANCELLED}
)
NON_EXPENSE_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.INCOME,
        MovementType.SAVING,
        MovementType.ADJUSTMENT,
        MovementType.TRANSFER,
        MovementType.CARD_PAYMENT,
        MovementType.LOAN_PAYMENT,
    }
)
SPECIALIZED_MOVEMENT_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.ADJUSTMENT,
        MovementType.TRANSFER,
        MovementType.CARD_PAYMENT,
        MovementType.LOAN_PAYMENT,
    }
)
SAVINGS_ACCOUNT_TYPES: frozenset[AccountType] = frozenset({AccountType.SAVINGS, AccountType.POCKET})
OPEN_PENDING_STATUSES: frozenset[MovementStatus] = frozenset(
    {MovementStatus.PENDING, MovementStatus.PLANNED}
)
