from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, Response

from app.api.router import create_api_router
from app.data.supabase_store import SupabaseStore
from app.mcp.server import MCP_TOOL_NAMES, handle_mcp_request
from app.security.guardrails import (
    apply_standard_headers,
    build_cors_preflight_response,
    check_rate_limit,
    extract_client_ip,
    json_response,
    resolve_config,
)
from app.types import GoldVaultStore
from app.ui.docs_page import render_docs_html
from app.validation.schemas import (
    AccountAdjustmentInput,
    BatchMovementsInput,
    CreateAccountInput,
    CreateCreditCardInput,
    CreateFxRateInput,
    CreateGoalInput,
    CreateLoanInput,
    CreateMovementInput,
    CreateRecurringInput,
    CreateTransferInput,
    CreateWebhookInput,
    ListMovementsQuery,
    PayCreditCardInput,
    PayLoanInput,
    SkipRecurringInput,
    SummaryQuery,
    UpdateAccountInput,
    UpdateCreditCardInput,
    UpdateLoanInput,
    UpdateMovementInput,
    UpsertBudgetInput,
    UpsertSpaceInput,
)

logger = logging.getLogger("goldvault-api")

_OPENAPI_SCHEMA_MODELS = (
    CreateMovementInput,
    BatchMovementsInput,
    UpdateMovementInput,
    ListMovementsQuery,
    SummaryQuery,
    UpsertSpaceInput,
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
    CreateRecurringInput,
    SkipRecurringInput,
    CreateFxRateInput,
    CreateGoalInput,
    CreateWebhookInput,
)


def create_app(
    store_override: GoldVaultStore | None = None,
    env_override: dict[str, str] | None = None,
) -> FastAPI:
    app = FastAPI(
        title="GoldVault API & MCP",
        version="2.1.0",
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
                "carryover opening/closing balances, idempotent writes, dry_run validation, "
                "account balances, credit card debt & installments, loans, transfers, budgets, "
                "recurring items, FX rates, and webhooks."
            ),
            routes=app.routes,
        )
        components = schema.setdefault("components", {})
        schemas_dict = components.setdefault("schemas", {})
        for model in _OPENAPI_SCHEMA_MODELS:
            schemas_dict[model.__name__] = model.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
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
        except Exception:
            logger.exception("[goldvault-api] Unhandled server error")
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
