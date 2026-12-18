from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import Response

from app.api.router import authenticate_request
from app.security.guardrails import (
    RateLimitDecision,
    json_response,
    read_bounded_json_body,
)
from app.types import GoldVaultStore
from app.validation.schemas import (
    CreateAccountInput,
    CreateCreditCardInput,
    CreateGoalInput,
    CreateLoanInput,
    CreateMovementInput,
    CreateTransferInput,
    ListMovementsQuery,
    SummaryQuery,
    UpsertBudgetInput,
)

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOL_NAMES: tuple[str, ...] = (
    "get_spaces",
    "get_monthly_summary",
    "list_movements",
    "create_movement",
    "update_movement",
    "delete_movement",
    "create_credit_card",
    "list_goals",
    "create_goal",
    "delete_goal",
    # New P1-P3 MCP tools
    "get_accounts",
    "create_account",
    "update_account_balance",
    "adjust_account",
    "list_credit_cards",
    "update_credit_card",
    "pay_credit_card",
    "list_loans",
    "create_loan",
    "pay_loan",
    "delete_loan",
    "create_transfer",
    "get_budgets",
    "upsert_budget",
    "list_recurring",
    "pay_recurring",
    "delete_recurring",
    "get_fx_rate",
)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "get_spaces",
            "title": "List GoldVault Spaces",
            "description": (
                "Returns the user financial spaces, available categories, bank accounts, "
                "credit cards, income sources, and monthly category budgets."
            ),
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "get_monthly_summary",
            "title": "Get Monthly Financial Summary",
            "description": (
                "Returns total income, expenses, savings, available balance, pending totals, "
                "category breakdown with budget percentages, spending per bank account (by_account), "
                "and spending per credit card (by_credit_card) for any month (YYYY-MM)."
            ),
            "inputSchema": SummaryQuery.model_json_schema(),
        },
        {
            "name": "list_movements",
            "title": "List Movements",
            "description": (
                "Lists movements filtered by month (ym), type, status, payment_method, category, "
                "account, external_ref, updated_since (incremental sync with deleted_at), or search text."
            ),
            "inputSchema": ListMovementsQuery.model_json_schema(),
        },
        {
            "name": "create_movement",
            "title": "Create Movement (Idempotent)",
            "description": (
                "Records a new expense, income, or saving transaction in GoldVault. Supports COP/USD, "
                "credit_card shorthand, installments splitting, and idempotency via external_ref / idempotency_key."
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
                    "payment_method": {"type": "string", "enum": ["account", "credit_card"]},
                    "source": {"type": ["string", "null"]},
                    "external_ref": {"type": ["string", "null"]},
                    "goal_id": {"type": ["string", "null"]},
                    "status": {
                        "type": "string",
                        "enum": ["paid", "pending", "planned", "cancelled"],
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
            "description": "Creates a new savings goal with a target amount in COP.",
            "inputSchema": CreateGoalInput.model_json_schema(),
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
            "title": "List Bank Accounts with Balances",
            "description": "Returns all accounts with id, name, type, currency, balance, and balance_as_of.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "create_account",
            "title": "Create Account",
            "description": "Creates a new bank, savings (e.g. Cajita), or wallet account with optional initial balance and currency.",
            "inputSchema": CreateAccountInput.model_json_schema(),
        },
        {
            "name": "update_account_balance",
            "title": "Update Account Balance",
            "description": "Sets the real balance and balance_as_of date for an account by ID or name.",
            "inputSchema": {
                "type": "object",
                "required": ["id", "balance"],
                "properties": {
                    "id": {"type": "string", "description": "Account ID or name"},
                    "balance": {"type": "number"},
                    "balance_as_of": {"type": "string"},
                    "currency": {"type": "string"},
                    "type": {"type": "string", "enum": ["bank", "savings", "wallet"]},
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
                    "currency": {"type": "string", "enum": ["COP", "USD"]},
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
                    "currency": {"type": "string", "enum": ["COP", "USD"]},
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
            "description": "Lists recurring fixed expenses with next_due_date and last_paid_date.",
            "inputSchema": {
                "type": "object",
                "properties": {"space_id": {"type": "string"}},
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
            "description": "Returns the pinned or live FX rate for a currency pair (e.g. USD -> COP) on a given date.",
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
    elif tool_name == "pay_loan":
        loan_id = str(args.get("id", ""))
        payload = {k: v for k, v in args.items() if k != "id"}
        method, path, body = "POST", f"/api/v1/loans/{quote(loan_id, safe='')}/payments", payload
    elif tool_name == "delete_loan":
        loan_id = str(args.get("id", ""))
        method, path = "DELETE", f"/api/v1/loans/{quote(loan_id, safe='')}"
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
        required_scope="read",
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
