from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import Response

from app.api.dependencies import authenticate_request
from app.domain.enums import (
    AccountType,
    ApiScope,
    CurrencyCode,
    InterestBasis,
    MovementStatus,
    PaymentMethod,
)
from app.security.guardrails import (
    RateLimitDecision,
    json_response,
    read_bounded_json_body,
)
from app.types import GoldVaultStore
from app.validation.schemas import (
    CreateAccountInput,
    CreateCreditCardInput,
    CreateFxRateInput,
    CreateGoalInput,
    CreateLoanInput,
    CreateMovementInput,
    CreateRecurringInput,
    CreateTransferInput,
    ListMovementsQuery,
    SummaryQuery,
    UpsertBudgetInput,
)

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOL_NAMES: tuple[str, ...] = (
    "get_spaces",
    "update_space",
    "delete_space",
    "get_monthly_summary",
    "list_movements",
    "create_movement",
    "update_movement",
    "delete_movement",
    "create_credit_card",
    "list_goals",
    "create_goal",
    "update_goal",
    "delete_goal",
    # P1-P3 MCP tools
    "get_accounts",
    "create_account",
    "update_account_balance",
    "delete_account",
    "adjust_account",
    "list_credit_cards",
    "update_credit_card",
    "pay_credit_card",
    "list_loans",
    "create_loan",
    "update_loan",
    "pay_loan",
    "delete_loan",
    "list_transfers",
    "create_transfer",
    "get_budgets",
    "upsert_budget",
    "list_recurring",
    "create_recurring",
    "skip_recurring",
    "pay_recurring",
    "delete_recurring",
    "get_fx_rate",
    "set_fx_rate",
)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "get_spaces",
            "title": "List GoldVault Spaces",
            "description": (
                "Returns the user financial spaces, available categories, bank accounts/pockets, "
                "credit cards, income sources, billing cycle_start_day, and category budgets."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "update_space",
            "title": "Update Space Settings",
            "description": (
                "Partially updates a financial space (e.g. name, emoji, cycle_start_day, "
                "categories, accounts, credit_cards, sources, or budgets)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["space_id"],
                "properties": {
                    "space_id": {"type": "string", "description": "Space ID (e.g. space_main)"},
                    "name": {"type": "string"},
                    "emoji": {"type": "string"},
                    "cycle_start_day": {"type": ["integer", "null"], "minimum": 1, "maximum": 28},
                    "categories": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["name", "icon"],
                            "properties": {
                                "name": {"type": "string"},
                                "icon": {"type": "string"},
                            },
                        },
                    },
                    "accounts": {"type": "array", "items": {"type": "string"}},
                    "credit_cards": {"type": "array", "items": {"type": "string"}},
                    "sources": {"type": "array", "items": {"type": "string"}},
                    "budgets": {"type": "object"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_space",
            "title": "Delete Space",
            "description": (
                "Deletes a financial space (cannot delete the user's only remaining space; "
                "pass force: true if the space has active movements or non-zero balances)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["space_id"],
                "properties": {
                    "space_id": {"type": "string", "description": "Space ID to delete"},
                    "force": {
                        "type": "boolean",
                        "description": "Set true to force deletion even when the space has data.",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "get_monthly_summary",
            "title": "Get Cycle or Monthly Financial Summary",
            "description": (
                "Returns income, expenses, savings, debt_payments, opening/closing balance, "
                "projected_free_cash, savings_balance (includes savings & pockets), pockets_balance, "
                "total_liquid_balance, total_debt, and category/account/card breakdowns for a cycle or month."
            ),
            "inputSchema": SummaryQuery.model_json_schema(),
        },
        {
            "name": "list_movements",
            "title": "List Movements",
            "description": (
                "Lists movements filtered by month (ym), cycle, from/to dates, type, status, "
                "payment_method, category, account, external_ref, updated_since (incremental sync), or search text."
            ),
            "inputSchema": ListMovementsQuery.model_json_schema(),
        },
        {
            "name": "create_movement",
            "title": "Create Movement (Idempotent & Atomic)",
            "description": (
                "Records a movement in GoldVault. Expenses MUST specify an origin account (bank, "
                "savings, pocket, wallet, or cash) or credit_card. Supports COP/USD, installments, "
                "idempotency via external_ref / idempotency_key, atomic transfer, and card_payment."
            ),
            "inputSchema": CreateMovementInput.model_json_schema(),
        },
        {
            "name": "update_movement",
            "title": "Update Movement",
            "description": "Updates an existing movement owned by the authenticated user (including due_date and planned/paid status).",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Movement ID to update"},
                    "date": {"type": "string"},
                    "due_date": {"type": ["string", "null"]},
                    "type": {"type": "string"},
                    "amount": {"type": "integer"},
                    "desc": {"type": ["string", "null"]},
                    "category": {"type": ["string", "null"]},
                    "account": {"type": ["string", "null"]},
                    "payment_method": {
                        "type": "string",
                        "enum": [m.value for m in PaymentMethod],
                    },
                    "destination": {"type": ["string", "null"]},
                    "pocket_id": {"type": ["string", "null"]},
                    "source": {"type": ["string", "null"]},
                    "external_ref": {"type": ["string", "null"]},
                    "goal_id": {"type": ["string", "null"]},
                    "status": {
                        "type": "string",
                        "enum": [s.value for s in MovementStatus],
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_movement",
            "title": "Delete Movement",
            "description": "Soft-deletes a movement owned by the authenticated user (tracks deleted_at for incremental sync).",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string", "description": "Movement ID to delete"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_credit_card",
            "title": "Create Credit Card",
            "description": "Adds a new credit card with optional limit, cut_day, due_day, and currency.",
            "inputSchema": CreateCreditCardInput.model_json_schema(),
        },
        {
            "name": "list_goals",
            "title": "List Savings Goals",
            "description": "Lists savings goals along with current saved amount and completion percentage.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_goal",
            "title": "Create Savings Goal",
            "description": (
                "Creates a new savings goal with a target amount in COP, optional manual saved "
                "progress, or optional linked_account_id / account to sync progress automatically."
            ),
            "inputSchema": CreateGoalInput.model_json_schema(),
        },
        {
            "name": "update_goal",
            "title": "Update Savings Goal",
            "description": (
                "Updates a savings goal's name, target, manual saved progress (or null to revert "
                "to movement-based tracking), linked_account_id / account, or achieved_at."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Goal ID to update"},
                    "name": {"type": "string"},
                    "target": {"type": "integer"},
                    "saved": {"type": ["number", "null"]},
                    "linked_account_id": {"type": ["string", "null"]},
                    "account": {"type": ["string", "null"]},
                    "achieved_at": {"type": ["string", "null"]},
                    "space_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_goal",
            "title": "Delete Savings Goal",
            "description": "Deletes a savings goal owned by the authenticated user.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string", "description": "Goal ID to delete"}},
                "additionalProperties": False,
            },
        },
        # ── P1-P3 Tools ──────────────────────────────────────────────────────
        {
            "name": "get_accounts",
            "title": "List Accounts & Savings Pockets",
            "description": (
                "Returns all accounts and savings pockets with id, name, type "
                "(bank, savings, pocket, wallet, cash), currency, balance, annual_rate (% E.A.), "
                "estimated_monthly_yield, and balance_as_of."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_account",
            "title": "Create Account or Pocket",
            "description": (
                "Creates a bank, savings, pocket (bolsillo/vault with annual_rate % E.A.), "
                "wallet, or cash account with optional initial balance and currency."
            ),
            "inputSchema": CreateAccountInput.model_json_schema(),
        },
        {
            "name": "update_account_balance",
            "title": "Update Account or Pocket",
            "description": (
                "Updates an account or pocket by ID or name. Any subset of fields may be passed: "
                "name, balance, balance_as_of, currency, type (bank/savings/pocket/wallet/cash), "
                "and annual_rate / yield_rate (% E.A.)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Account ID or name"},
                    "name": {"type": "string"},
                    "balance": {"type": "number"},
                    "balance_as_of": {"type": "string"},
                    "currency": {"type": "string"},
                    "type": {
                        "type": "string",
                        "enum": [t.value for t in AccountType],
                    },
                    "annual_rate": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                    "yield_rate": {"type": ["number", "null"], "minimum": 0, "maximum": 100},
                    "excluded": {"type": "boolean"},
                    "notes": {"type": ["string", "null"]},
                    "earmarked_loan_id": {
                        "type": ["string", "null"],
                        "description": "Loan ID or name this savings pocket backs; its installment is not deducted twice from real_available.",
                    },
                    "space_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_account",
            "title": "Delete Account or Pocket",
            "description": "Deletes an account or pocket by ID or name from the user's space.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Account ID or name"},
                    "space_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "adjust_account",
            "title": "Record Account Balance Adjustment",
            "description": "Adjusts an account balance and records a non-expense movement of type 'adjustment'.",
            "inputSchema": {
                "type": "object",
                "required": ["id", "amount", "reason"],
                "properties": {
                    "id": {"type": "string", "description": "Account ID or name"},
                    "amount": {"type": "number"},
                    "date": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_credit_cards",
            "title": "List Credit Cards with Debt & Cutoff Dates",
            "description": "Returns all credit cards with limit, statement_balance, current_balance, cut_day, due_day, and minimum_payment.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "update_credit_card",
            "title": "Update Credit Card Metadata",
            "description": "Updates credit card metadata such as limit, cut_day, due_day, minimum_payment, statement_balance, current_balance, annual_rate, or currency.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Credit card ID or name"},
                    "limit": {"type": "number"},
                    "statement_balance": {"type": "number"},
                    "current_balance": {"type": "number"},
                    "minimum_payment": {"type": "number"},
                    "cut_day": {"type": ["integer", "null"], "minimum": 1, "maximum": 31},
                    "due_day": {"type": ["integer", "null"], "minimum": 1, "maximum": 31},
                    "annual_rate": {"type": ["number", "null"], "minimum": 0, "maximum": 200},
                    "currency": {"type": "string", "enum": [c.value for c in CurrencyCode]},
                    "space_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pay_credit_card",
            "title": "Pay Credit Card",
            "description": "Records a credit card payment that reduces card debt and paying account balance without inflating monthly expenses.",
            "inputSchema": {
                "type": "object",
                "required": ["id", "amount", "account"],
                "properties": {
                    "id": {"type": "string", "description": "Credit card ID or name"},
                    "amount": {"type": "number"},
                    "date": {"type": "string"},
                    "account": {"type": "string"},
                    "currency": {"type": "string", "enum": [c.value for c in CurrencyCode]},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "list_loans",
            "title": "List Loans",
            "description": "Lists active loans with principal, remaining balance, cuota, next_due_date, paid_count, and term_months.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_loan",
            "title": "Create Loan",
            "description": "Creates a loan (only name and principal are required; cuota, term_months, first_due_date, payment_day, and account are optional).",
            "inputSchema": CreateLoanInput.model_json_schema(),
        },
        {
            "name": "update_loan",
            "title": "Update Loan",
            "description": "Updates loan details (nullable payment_day, account, first_due_date, annual_rate, cuota, term_months, notes).",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Loan ID"},
                    "name": {"type": "string"},
                    "principal": {"type": "number"},
                    "balance": {"type": "number"},
                    "annual_rate": {"type": ["number", "null"], "minimum": 0, "maximum": 200},
                    "term_months": {"type": ["integer", "null"], "minimum": 1, "maximum": 480},
                    "cuota": {"type": ["number", "null"]},
                    "first_due_date": {"type": ["string", "null"]},
                    "disbursement_date": {"type": ["string", "null"]},
                    "interest_basis": {
                        "type": ["string", "null"],
                        "enum": [b.value for b in InterestBasis] + [None],
                    },
                    "payment_day": {"type": ["integer", "null"], "minimum": 1, "maximum": 31},
                    "account": {"type": ["string", "null"]},
                    "paid_count": {"type": "integer", "minimum": 0, "maximum": 480},
                    "notes": {"type": ["string", "null"]},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pay_loan",
            "title": "Pay Loan Installment or Extra Prepayment",
            "description": "Records a loan payment (or extra principal prepayment) that reduces loan balance without counting as a new expense.",
            "inputSchema": {
                "type": "object",
                "required": ["id", "amount", "account"],
                "properties": {
                    "id": {"type": "string", "description": "Loan ID"},
                    "amount": {"type": "number"},
                    "date": {"type": "string"},
                    "account": {"type": "string"},
                    "extra": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_loan",
            "title": "Delete Loan",
            "description": "Permanently deletes a loan owned by the authenticated user.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string", "description": "Loan ID to delete"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "list_transfers",
            "title": "List Account Transfers",
            "description": "Lists internal transfers between accounts with optional space_id, from, and to date filters.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "space_id": {"type": "string"},
                    "from": {"type": "string", "description": "Start ISO date YYYY-MM-DD"},
                    "to": {"type": "string", "description": "End ISO date YYYY-MM-DD"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "create_transfer",
            "title": "Transfer Between Own Accounts",
            "description": "Moves money between two own accounts without affecting monthly income or expenses.",
            "inputSchema": CreateTransferInput.model_json_schema(),
        },
        {
            "name": "get_budgets",
            "title": "Get Monthly Budgets",
            "description": "Returns category budgets with limit, spent, remaining, and percentage for a month (YYYY-MM).",
            "inputSchema": {
                "type": "object",
                "properties": {"ym": {"type": "string"}, "space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "upsert_budget",
            "title": "Create or Update Category Budget",
            "description": "Sets or updates a monthly/cycle spending cap for a category (amount 0 removes it).",
            "inputSchema": UpsertBudgetInput.model_json_schema(),
        },
        {
            "name": "list_recurring",
            "title": "List Recurring Payments",
            "description": "Lists recurring fixed expenses with next_due_date, last_paid_date, and skipped_yms.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_recurring",
            "title": "Create Recurring Expense",
            "description": "Creates a recurring fixed expense with required origin account or credit_card and day or due_date.",
            "inputSchema": CreateRecurringInput.model_json_schema(),
        },
        {
            "name": "skip_recurring",
            "title": "Skip Recurring Month",
            "description": "Skips a recurring expense for a specific month (YYYY-MM).",
            "inputSchema": {
                "type": "object",
                "required": ["id", "ym"],
                "properties": {
                    "id": {"type": "string", "description": "Recurring item ID"},
                    "ym": {"type": "string", "description": "Month to skip (YYYY-MM)"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "pay_recurring",
            "title": "Pay Recurring Expense",
            "description": "Generates the monthly expense movement for a recurring item and updates its last_paid_date.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Recurring item ID"},
                    "date": {"type": "string"},
                    "amount": {"type": "number"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_recurring",
            "title": "Delete Recurring Expense",
            "description": "Permanently deletes a recurring item owned by the authenticated user.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {"id": {"type": "string", "description": "Recurring ID to delete"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "get_fx_rate",
            "title": "Get Exchange Rate (TRM)",
            "description": "Returns the pinned, historical, or live FX rate for a currency pair (e.g. USD -> COP) on a given date.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "base": {"type": "string"},
                    "quote": {"type": "string"},
                    "date": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "set_fx_rate",
            "title": "Pin Exchange Rate (TRM)",
            "description": "Stores a manual or official FX rate for a specific date and currency pair.",
            "inputSchema": CreateFxRateInput.model_json_schema(),
        },
    ]


async def _dispatch_tool(
    app: FastAPI,
    raw_api_key: str,
    tool_name: str,
    args: dict[str, Any],
) -> tuple[int, Any]:
    """Executes every MCP tool through the internal FastAPI REST API v1 layer."""
    method = "GET"
    path = "/api/v1/spaces"
    body: dict[str, Any] | None = None

    if tool_name == "get_spaces":
        method, path = "GET", "/api/v1/spaces"
    elif tool_name == "update_space":
        target_space_id = str(args.get("space_id", ""))
        patch = {k: v for k, v in args.items() if k != "space_id"}
        method, path, body = "PATCH", f"/api/v1/spaces/{quote(target_space_id, safe='')}", patch
    elif tool_name == "delete_space":
        target_space_id = str(args.get("space_id", ""))
        force_q = "?force=true" if args.get("force") is True else ""
        method, path = "DELETE", f"/api/v1/spaces/{quote(target_space_id, safe='')}{force_q}"
    elif tool_name == "get_monthly_summary":
        q = urlencode(
            {
                k: v
                for k, v in args.items()
                if k in {"ym", "cycle", "cycle_ym", "from", "to", "space_id"} and v is not None
            }
        )
        method, path = "GET", f"/api/v1/summary{f'?{q}' if q else ''}"
    elif tool_name == "list_movements":
        allowed = {
            "ym",
            "cycle",
            "cycle_ym",
            "from",
            "to",
            "space_id",
            "type",
            "status",
            "payment_method",
            "category",
            "account",
            "external_ref",
            "updated_since",
            "q",
            "limit",
        }
        q = urlencode({k: v for k, v in args.items() if k in allowed and v is not None})
        method, path = "GET", f"/api/v1/movements{f'?{q}' if q else ''}"
    elif tool_name == "create_movement":
        method, path, body = "POST", "/api/v1/movements", args
    elif tool_name == "update_movement":
        mov_id = str(args.get("id", ""))
        patch = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "PATCH", f"/api/v1/movements/{quote(mov_id, safe='')}", patch
    elif tool_name == "delete_movement":
        mov_id = str(args.get("id", ""))
        method, path = "DELETE", f"/api/v1/movements/{quote(mov_id, safe='')}"
    elif tool_name == "create_credit_card":
        method, path, body = "POST", "/api/v1/credit-cards", args
    elif tool_name == "list_goals":
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "GET", f"/api/v1/goals{suffix}"
    elif tool_name == "create_goal":
        method, path, body = "POST", "/api/v1/goals", args
    elif tool_name == "update_goal":
        goal_id = str(args.get("id", ""))
        body = {k: v for k, v in args.items() if k != "id"}
        method, path = "PATCH", f"/api/v1/goals/{quote(goal_id, safe='')}"
    elif tool_name == "delete_goal":
        goal_id = str(args.get("id", ""))
        method, path = "DELETE", f"/api/v1/goals/{quote(goal_id, safe='')}"
    elif tool_name == "get_accounts":
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "GET", f"/api/v1/accounts{suffix}"
    elif tool_name == "create_account":
        method, path, body = "POST", "/api/v1/accounts", args
    elif tool_name == "update_account_balance":
        acc_id = str(args.get("id", ""))
        patch = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "PATCH", f"/api/v1/accounts/{quote(acc_id, safe='')}", patch
    elif tool_name == "delete_account":
        acc_id = str(args.get("id", ""))
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "DELETE", f"/api/v1/accounts/{quote(acc_id, safe='')}{suffix}"
    elif tool_name == "adjust_account":
        acc_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = (
            "POST",
            f"/api/v1/accounts/{quote(acc_id, safe='')}/adjustments",
            payload,
        )
    elif tool_name == "list_credit_cards":
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "GET", f"/api/v1/credit-cards{suffix}"
    elif tool_name == "update_credit_card":
        cc_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = (
            "PATCH",
            f"/api/v1/credit-cards/{quote(cc_id, safe='')}",
            payload,
        )
    elif tool_name == "pay_credit_card":
        cc_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = (
            "POST",
            f"/api/v1/credit-cards/{quote(cc_id, safe='')}/payments",
            payload,
        )
    elif tool_name == "list_loans":
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "GET", f"/api/v1/loans{suffix}"
    elif tool_name == "create_loan":
        method, path, body = "POST", "/api/v1/loans", args
    elif tool_name == "update_loan":
        loan_id = str(args.get("id", ""))
        patch = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "PATCH", f"/api/v1/loans/{quote(loan_id, safe='')}", patch
    elif tool_name == "pay_loan":
        loan_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "POST", f"/api/v1/loans/{quote(loan_id, safe='')}/payments", payload
    elif tool_name == "delete_loan":
        loan_id = str(args.get("id", ""))
        method, path = "DELETE", f"/api/v1/loans/{quote(loan_id, safe='')}"
    elif tool_name == "list_transfers":
        qs = urlencode(
            {
                k: str(v)
                for k, v in args.items()
                if k in {"space_id", "from", "to", "limit"} and v is not None
            }
        )
        method, path = "GET", f"/api/v1/transfers{f'?{qs}' if qs else ''}"
    elif tool_name == "create_transfer":
        method, path, body = "POST", "/api/v1/transfers", args
    elif tool_name == "get_budgets":
        q = urlencode(
            {
                k: v
                for k, v in args.items()
                if k in {"ym", "from", "to", "space_id"} and v is not None
            }
        )
        method, path = "GET", f"/api/v1/budgets{f'?{q}' if q else ''}"
    elif tool_name == "upsert_budget":
        method, path, body = "POST", "/api/v1/budgets", args
    elif tool_name == "list_recurring":
        space_id = args.get("space_id")
        suffix = f"?space_id={quote(str(space_id), safe='')}" if space_id else ""
        method, path = "GET", f"/api/v1/recurring{suffix}"
    elif tool_name == "create_recurring":
        method, path, body = "POST", "/api/v1/recurring", args
    elif tool_name == "skip_recurring":
        rec_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "POST", f"/api/v1/recurring/{quote(rec_id, safe='')}/skip", payload
    elif tool_name == "pay_recurring":
        rec_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "POST", f"/api/v1/recurring/{quote(rec_id, safe='')}/pay", payload
    elif tool_name == "delete_recurring":
        rec_id = str(args.get("id", ""))
        method, path = "DELETE", f"/api/v1/recurring/{quote(rec_id, safe='')}"
    elif tool_name == "get_fx_rate":
        q = urlencode(
            {k: v for k, v in args.items() if k in {"base", "quote", "date"} and v is not None}
        )
        method, path = "GET", f"/api/v1/fx{f'?{q}' if q else ''}"
    elif tool_name == "set_fx_rate":
        method, path, body = "POST", "/api/v1/fx", args
    else:
        return 404, {"ok": False, "error": f"Unknown MCP tool: {tool_name}"}

    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {raw_api_key}", "X-Internal-MCP": "1"}
    async with httpx.AsyncClient(
        transport=transport, base_url="https://internal.goldvault"
    ) as client:
        res = await client.request(method, path, headers=headers, json=body)
    try:
        data = res.json()
    except Exception:
        data = {"ok": False, "error": "Non-JSON API response"}
    return res.status_code, data


async def handle_mcp_request(
    request: Request,
    app: FastAPI,
    store: GoldVaultStore,
    version: str,
    rate: RateLimitDecision | None,
    background_tasks: BackgroundTasks,
) -> Response:
    auth, err = await authenticate_request(
        request,
        store,
        rate,
        required_scope=ApiScope.READ,
        allow_jwt=False,
        background_tasks=background_tasks,
    )
    if err or not auth:
        return err or json_response({"ok": False, "error": "Unauthorized"}, 401, rate)

    ok, payload, status, msg = await read_bounded_json_body(request)
    if not ok:
        return json_response(
            {"jsonrpc": "2.0", "error": {"code": -32600, "message": msg}, "id": None},
            status,
            rate,
        )

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return json_response(
            {
                "jsonrpc": "2.0",
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request."},
                "id": None,
            },
            400,
            rate,
        )

    req_id = payload.get("id")
    rpc_method = payload.get("method")
    params = payload.get("params") or {}

    if rpc_method == "initialize":
        return json_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "goldvault-mcp", "version": version},
                },
            },
            200,
            rate,
        )

    if rpc_method in {"notifications/initialized", "ping"}:
        return json_response({"jsonrpc": "2.0", "id": req_id, "result": {}}, 200, rate)

    if rpc_method == "tools/list":
        return json_response(
            {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_definitions()}},
            200,
            rate,
        )

    if rpc_method == "tools/call":
        tool_name = params.get("name") if isinstance(params, dict) else None
        tool_args = params.get("arguments") if isinstance(params, dict) else {}
        if not isinstance(tool_name, str) or tool_name not in MCP_TOOL_NAMES:
            return json_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
                },
                200,
                rate,
            )
        if not isinstance(tool_args, dict):
            tool_args = {}

        api_status, api_data = await _dispatch_tool(app, auth.raw_token, tool_name, tool_args)
        return json_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": api_status >= 400,
                    "content": [
                        {"type": "text", "text": json.dumps(api_data, indent=2, ensure_ascii=False)}
                    ],
                },
            },
            200,
            rate,
        )

    return json_response(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
        },
        200,
        rate,
    )
