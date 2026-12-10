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
    CreateCreditCardInput,
    CreateGoalInput,
    CreateMovementInput,
    ListMovementsQuery,
    SummaryQuery,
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
                "and spending per credit card (by_credit_card) for a given month (YYYY-MM)."
            ),
            "inputSchema": SummaryQuery.model_json_schema(),
        },
        {
            "name": "list_movements",
            "title": "List Movements",
            "description": (
                "Lists expenses, incomes, and savings movements filtered by month, type, status, "
                "category, account, or search text."
            ),
            "inputSchema": ListMovementsQuery.model_json_schema(),
        },
        {
            "name": "create_movement",
            "title": "Create Movement (Expense, Income, or Saving)",
            "description": (
                "Records a new expense, income, or saving transaction in GoldVault. Supports COP or USD "
                "(auto-converted to COP) and bank accounts or credit cards via credit_card shorthand."
            ),
            "inputSchema": CreateMovementInput.model_json_schema(),
        },
        {
            "name": "update_movement",
            "title": "Update Movement",
            "description": "Updates an existing movement owned by the authenticated user.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "description": "Movement ID to update"},
                    "date": {"type": "string"},
                    "type": {"type": "string", "enum": ["expense", "income", "saving"]},
                    "amount": {"type": "integer"},
                    "desc": {"type": ["string", "null"]},
                    "category": {"type": ["string", "null"]},
                    "account": {"type": ["string", "null"]},
                    "payment_method": {"type": "string", "enum": ["account", "credit_card"]},
                    "source": {"type": ["string", "null"]},
                    "goal_id": {"type": ["string", "null"]},
                    "status": {"type": "string", "enum": ["paid", "pending", "cancelled"]},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "delete_movement",
            "title": "Delete Movement",
            "description": "Permanently deletes a movement owned by the authenticated user.",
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
            "description": (
                'Adds a new credit card by name to the user space (e.g. "Nu Crédito", "Visa Bancolombia").'
            ),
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
        q = urlencode({k: v for k, v in args.items() if k in {"ym", "space_id"} and v is not None})
        method, path = "GET", f"/api/v1/summary{f'?{q}' if q else ''}"
    elif tool_name == "list_movements":
        allowed = {
            "ym",
            "space_id",
            "type",
            "status",
            "payment_method",
            "category",
            "account",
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
    # Enforce per-user API key auth on every MCP call (JWTs disallowed on /mcp)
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

    if rpc_method == "notifications/initialized":
        return json_response({"jsonrpc": "2.0", "id": req_id, "result": {}}, 200, rate)

    if rpc_method == "ping":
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
