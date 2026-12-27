from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel

from app.api.router import create_api_router
from app.api.routes.growth import CreateFeedbackInput, UpsertPushSubscriptionInput
from app.data.supabase_store import StorePersistenceError, SupabaseStore
from app.domain.enums import APP_VERSION
from app.mcp.server import MCP_TOOL_NAMES, handle_mcp_request
from app.security.guardrails import (
    apply_standard_headers,
    build_cors_preflight_response,
    check_rate_limit,
    extract_client_ip,
    json_response,
    resolve_config,
)
from app.services.analytics_service import capture_exception
from app.types import GoldVaultStore
from app.ui.docs_page import render_docs_html
from app.validation.schemas import (
    AccountAdjustmentInput,
    BatchMovementsInput,
    CreateAccountInput,
    CreateApiKeyInput,
    CreateCreditCardInput,
    CreateFxRateInput,
    CreateGoalInput,
    CreateLoanInput,
    CreateMovementInput,
    CreateRecurringInput,
    CreateTransferInput,
    CreateWebhookInput,
    ListMovementsQuery,
    ListTransfersQuery,
    PatchBudgetInput,
    PatchGoalInput,
    PatchSpaceInput,
    PayCreditCardInput,
    PayLoanInput,
    PayRecurringInput,
    SkipRecurringInput,
    SummaryQuery,
    UpdateAccountInput,
    UpdateCreditCardInput,
    UpdateLoanInput,
    UpdateMovementInput,
    UpsertBudgetInput,
    UpsertGoalInput,
    UpsertMovementInput,
    UpsertProfileInput,
    UpsertSpaceInput,
)

logger = logging.getLogger("goldvault-api")

_OPENAPI_SCHEMA_MODELS: tuple[type[BaseModel], ...] = (
    CreateMovementInput,
    BatchMovementsInput,
    UpdateMovementInput,
    UpsertMovementInput,
    ListMovementsQuery,
    ListTransfersQuery,
    SummaryQuery,
    UpsertSpaceInput,
    PatchSpaceInput,
    UpsertProfileInput,
    CreateApiKeyInput,
    CreateAccountInput,
    UpdateAccountInput,
    AccountAdjustmentInput,
    CreateCreditCardInput,
    UpdateCreditCardInput,
    PayCreditCardInput,
    CreateLoanInput,
    UpdateLoanInput,
    PayLoanInput,
    CreateTransferInput,
    UpsertBudgetInput,
    PatchBudgetInput,
    CreateRecurringInput,
    PayRecurringInput,
    SkipRecurringInput,
    CreateFxRateInput,
    CreateGoalInput,
    UpsertGoalInput,
    PatchGoalInput,
    CreateWebhookInput,
    CreateFeedbackInput,
    UpsertPushSubscriptionInput,
)

_REQUEST_BODY_MODELS: dict[tuple[str, str], type[BaseModel]] = {
    ("/api/v1/profile", "put"): UpsertProfileInput,
    ("/api/v1/api-keys", "post"): CreateApiKeyInput,
    ("/api/v1/spaces/{space_id}", "put"): UpsertSpaceInput,
    ("/api/v1/spaces/{space_id}", "patch"): PatchSpaceInput,
    ("/api/v1/accounts", "post"): CreateAccountInput,
    ("/api/v1/accounts/{account_id}", "patch"): UpdateAccountInput,
    ("/api/v1/accounts/{account_id}/adjustments", "post"): AccountAdjustmentInput,
    ("/api/v1/credit-cards", "post"): CreateCreditCardInput,
    ("/api/v1/credit-cards/{card_id}", "patch"): UpdateCreditCardInput,
    ("/api/v1/credit-cards/{card_id}/payments", "post"): PayCreditCardInput,
    ("/api/v1/loans", "post"): CreateLoanInput,
    ("/api/v1/loans/{loan_id}", "patch"): UpdateLoanInput,
    ("/api/v1/loans/{loan_id}/payments", "post"): PayLoanInput,
    ("/api/v1/transfers", "post"): CreateTransferInput,
    ("/api/v1/budgets", "post"): UpsertBudgetInput,
    ("/api/v1/budgets/{budget_id}", "patch"): PatchBudgetInput,
    ("/api/v1/recurring", "post"): CreateRecurringInput,
    ("/api/v1/recurring/{recurring_id}/pay", "post"): PayRecurringInput,
    ("/api/v1/recurring/{recurring_id}/skip", "post"): SkipRecurringInput,
    ("/api/v1/fx", "post"): CreateFxRateInput,
    ("/api/v1/webhooks", "post"): CreateWebhookInput,
    ("/api/v1/movements", "post"): CreateMovementInput,
    ("/api/v1/movements/batch", "post"): BatchMovementsInput,
    ("/api/v1/movements/{movement_id}", "patch"): UpdateMovementInput,
    ("/api/v1/movements/{movement_id}", "put"): UpsertMovementInput,
    ("/api/v1/goals", "post"): CreateGoalInput,
    ("/api/v1/goals/{goal_id}", "put"): UpsertGoalInput,
    ("/api/v1/goals/{goal_id}", "patch"): PatchGoalInput,
    ("/api/v1/feedback", "post"): CreateFeedbackInput,
    ("/api/v1/push/subscriptions", "post"): UpsertPushSubscriptionInput,
}

_QUERY_MODELS: dict[tuple[str, str], type[BaseModel]] = {
    ("/api/v1/summary", "get"): SummaryQuery,
    ("/api/v1/movements", "get"): ListMovementsQuery,
    ("/api/v1/transfers", "get"): ListTransfersQuery,
}

_EXTRA_QUERY_PARAMS: dict[tuple[str, str], list[dict[str, object]]] = {
    ("/api/v1/movements", "post"): [
        {
            "name": "dry_run",
            "in": "query",
            "required": False,
            "description": "When true, validates and previews the movement without persisting it.",
            "schema": {"type": "boolean", "default": False},
        }
    ],
    ("/api/v1/movements/batch", "post"): [
        {
            "name": "dry_run",
            "in": "query",
            "required": False,
            "description": "When true, validates and previews all batch items without persisting.",
            "schema": {"type": "boolean", "default": False},
        }
    ],
    ("/api/v1/spaces/{space_id}", "delete"): [
        {
            "name": "force",
            "in": "query",
            "required": False,
            "description": "When true, deletes the space and all its child records even if non-empty.",
            "schema": {"type": "boolean", "default": False},
        }
    ],
    ("/api/v1/accounts", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}}
    ],
    ("/api/v1/credit-cards", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}}
    ],
    ("/api/v1/loans", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}}
    ],
    ("/api/v1/budgets", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}},
        {
            "name": "ym",
            "in": "query",
            "required": False,
            "description": "Month or cycle YYYY-MM.",
            "schema": {"type": "string"},
        },
        {
            "name": "from",
            "in": "query",
            "required": False,
            "description": "Range start date YYYY-MM-DD.",
            "schema": {"type": "string"},
        },
        {
            "name": "to",
            "in": "query",
            "required": False,
            "description": "Range end date YYYY-MM-DD.",
            "schema": {"type": "string"},
        },
    ],
    ("/api/v1/recurring", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}}
    ],
    ("/api/v1/goals", "get"): [
        {"name": "space_id", "in": "query", "required": False, "schema": {"type": "string"}}
    ],
    ("/api/v1/fx", "get"): [
        {
            "name": "base",
            "in": "query",
            "required": False,
            "schema": {"type": "string", "default": "USD"},
        },
        {
            "name": "quote",
            "in": "query",
            "required": False,
            "schema": {"type": "string", "default": "COP"},
        },
        {
            "name": "date",
            "in": "query",
            "required": False,
            "description": "Historical or current date YYYY-MM-DD.",
            "schema": {"type": "string"},
        },
    ],
}


def _query_params_from_model(model: type[BaseModel]) -> list[dict[str, object]]:
    raw = model.model_json_schema(ref_template="#/components/schemas/{model}")
    props = raw.get("properties", {})
    required_fields = set(raw.get("required", []))
    params: list[dict[str, object]] = []
    if isinstance(props, dict):
        for field_name, field_schema in props.items():
            if not isinstance(field_schema, dict):
                continue
            params.append(
                {
                    "name": field_name,
                    "in": "query",
                    "required": field_name in required_fields,
                    "schema": field_schema,
                }
            )
    return params


def create_app(
    store_override: GoldVaultStore | None = None,
    env_override: dict[str, str] | None = None,
) -> FastAPI:
    app = FastAPI(
        title="GoldVault API & MCP",
        version=APP_VERSION,
        docs_url="/swagger",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    def custom_openapi() -> dict[str, object]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=(
                "GoldVault Financial Ledger API v1 & Streamable HTTP MCP Server. "
                "Supports custom billing cycles (cycle_start_day, from/to, cycle), "
                "carryover opening/closing balances, idempotent atomic writes, dry_run validation, "
                "accounts & savings pockets with annual_rate (% E.A.) yield estimates, mandatory "
                "expense origin, credit card debt & installments, loans with equal-month or "
                "calendar-day interest schedules, transfers, budgets, "
                "recurring items, historical FX rates, and webhooks. Agent onboarding guide: /skill.md"
            ),
            routes=app.routes,
        )
        schema["servers"] = [
            {
                "url": "https://goldvault-api.vercel.app",
                "description": "GoldVault API Production",
            }
        ]
        components = schema.setdefault("components", {})
        schemas_dict = components.setdefault("schemas", {})
        components["securitySchemes"] = {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "gv_live_... or Supabase JWT",
            }
        }
        schema["security"] = [{"BearerAuth": []}]

        for model in _OPENAPI_SCHEMA_MODELS:
            model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
            defs = model_schema.pop("$defs", None)
            if isinstance(defs, dict):
                for def_name, def_schema in defs.items():
                    schemas_dict[def_name] = def_schema
            schemas_dict[model.__name__] = model_schema

        paths = schema.get("paths", {})
        if isinstance(paths, dict):
            for path_key, path_item in paths.items():
                if not isinstance(path_item, dict):
                    continue
                for method_key, operation in path_item.items():
                    if not isinstance(operation, dict):
                        continue
                    op_key = (path_key, method_key.lower())

                    body_model = _REQUEST_BODY_MODELS.get(op_key)
                    if body_model is not None:
                        operation["requestBody"] = {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": f"#/components/schemas/{body_model.__name__}"
                                    }
                                }
                            },
                        }

                    existing_params = list(operation.get("parameters") or [])
                    seen_names = {
                        (p.get("name"), p.get("in")) for p in existing_params if isinstance(p, dict)
                    }

                    q_model = _QUERY_MODELS.get(op_key)
                    if q_model is not None:
                        for qp in _query_params_from_model(q_model):
                            if (qp["name"], "query") not in seen_names:
                                existing_params.append(qp)
                                seen_names.add((qp["name"], "query"))

                    for extra_p in _EXTRA_QUERY_PARAMS.get(op_key, []):
                        if (extra_p["name"], "query") not in seen_names:
                            existing_params.append(extra_p)
                            seen_names.add((extra_p["name"], "query"))

                    if existing_params:
                        operation["parameters"] = existing_params

        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]

    @app.middleware("http")
    async def security_and_rate_limit_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method.upper() == "OPTIONS":
            return build_cors_preflight_response()

        config = resolve_config(request, env_override)
        request.state.config = config

        # Internal MCP -> REST dispatch already passed edge rate limiting
        if request.headers.get("x-internal-mcp") == "1":
            rate = None
        else:
            client_ip = extract_client_ip(request)
            rate = check_rate_limit(f"ip:{client_ip}", config.rate_limit_max)
            if not rate.allowed:
                return json_response(
                    {
                        "ok": False,
                        "error": f"Rate limit exceeded. Retry in {rate.reset_seconds}s.",
                    },
                    429,
                    rate,
                    {"Retry-After": str(rate.reset_seconds)},
                )
        request.state.rate = rate

        if store_override is not None:
            request.state.store = store_override
        elif config.supabase_service_role_key:
            request.state.store = SupabaseStore(
                config.supabase_url, config.supabase_service_role_key
            )
        else:
            request.state.store = None

        try:
            response = await call_next(request)
        except StorePersistenceError as exc:
            logger.warning(
                "[goldvault-api] Persistence error (%s): %s", exc.status_code, exc.public_message
            )
            return json_response({"ok": False, "error": exc.public_message}, exc.status_code, rate)
        except Exception as exc:
            logger.exception("[goldvault-api] Unhandled server error")
            await capture_exception(
                "anonymous-api",
                type(exc).__name__,
                str(exc),
                path=request.url.path,
                method=request.method,
            )
            return json_response({"ok": False, "error": "Internal server error."}, 500, rate)

        response = apply_standard_headers(response, rate)
        if request.url.path == "/swagger":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "img-src 'self' data: https:; font-src 'self' data: https://cdn.jsdelivr.net; "
                "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        return response

    @app.get("/", include_in_schema=False)
    @app.get("/docs", include_in_schema=False)
    async def docs_page(request: Request) -> Response:
        config = request.state.config
        html_doc = render_docs_html(
            origin=config.origin,
            app_url=config.app_url,
            version=config.version,
        )
        res = HTMLResponse(content=html_doc, status_code=200)
        res.headers["Cache-Control"] = "public, max-age=300"
        return res

    @app.get("/skill.md", include_in_schema=False)
    async def skill_markdown() -> Response:
        skill_path = (
            Path(__file__).resolve().parent.parent / "skills" / "goldvault-agent" / "SKILL.md"
        )
        if not skill_path.exists():
            return PlainTextResponse("GoldVault AI Agent Skill file not found.", status_code=404)
        content = skill_path.read_text(encoding="utf-8")
        res = PlainTextResponse(
            content=content,
            status_code=200,
            media_type="text/markdown; charset=utf-8",
        )
        res.headers["Cache-Control"] = "public, max-age=300"
        return res

    @app.get("/health")
    @app.get("/status")
    async def health(request: Request) -> Response:
        config = request.state.config
        rate = request.state.rate
        return json_response(
            {
                "ok": True,
                "status": "operational",
                "runtime": "python-fastapi",
                "server": config.server_name,
                "version": config.version,
                "auth": "api-key",
                "endpoints": {
                    "docs": f"{config.origin}/docs",
                    "swagger": f"{config.origin}/swagger",
                    "openapi": f"{config.origin}/openapi.json",
                    "skill": f"{config.origin}/skill.md",
                    "api": f"{config.origin}/api/v1",
                    "mcp": f"{config.origin}/mcp",
                },
                "mcp_tools": list(MCP_TOOL_NAMES),
            },
            200,
            rate,
            {"Cache-Control": "public, max-age=30"},
        )

    @app.post("/mcp")
    async def mcp_endpoint(request: Request, background_tasks: BackgroundTasks) -> Response:
        config = request.state.config
        rate = request.state.rate
        store: GoldVaultStore | None = request.state.store
        if store is None:
            return json_response(
                {
                    "ok": False,
                    "error": "Server configuration error: backend credentials not configured.",
                },
                503,
                rate,
            )
        return await handle_mcp_request(request, app, store, config.version, rate, background_tasks)

    app.include_router(create_api_router())
    return app


app = create_app()
