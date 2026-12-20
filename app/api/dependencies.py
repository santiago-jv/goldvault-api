from __future__ import annotations

from datetime import UTC, datetime

from fastapi import BackgroundTasks, Request
from fastapi.responses import Response
from pydantic import BaseModel, ValidationError

from app.domain.enums import ApiScope, AuthMethod
from app.security.guardrails import (
    API_KEY_PATTERN,
    JWT_PATTERN,
    RateLimitDecision,
    extract_api_key,
    json_response,
    read_bounded_json_body,
    sha256_hex,
)
from app.types import AuthContext, GoldVaultStore
from app.validation.schemas import format_validation_errors


def get_rate(request: Request) -> RateLimitDecision | None:
    return getattr(request.state, "rate", None)


def today_iso() -> str:
    """Resolves current ISO date via router facade so clock monkeypatches work uniformly."""
    import app.api.router as router_mod

    return router_mod.current_iso_date()


def get_store(request: Request) -> GoldVaultStore | None:
    return getattr(request.state, "store", None)


def store_unavailable(rate: RateLimitDecision | None) -> Response:
    return json_response(
        {"ok": False, "error": "Server configuration error: backend credentials not configured."},
        503,
        rate,
    )


async def authenticate_request(
    request: Request,
    store: GoldVaultStore,
    rate: RateLimitDecision | None = None,
    *,
    required_scope: ApiScope | str = ApiScope.READ,
    allow_jwt: bool = True,
    require_jwt: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> tuple[AuthContext | None, Response | None]:
    raw_token = extract_api_key(request)
    if not raw_token:
        return None, json_response(
            {
                "ok": False,
                "error": (
                    "Unauthorized: provide a Bearer token (API key or Supabase session JWT) "
                    "or X-API-Key header."
                ),
            },
            401,
            rate,
        )

    if raw_token.startswith("gv_live_"):
        if require_jwt:
            return None, json_response(
                {
                    "ok": False,
                    "error": "Forbidden: API key management requires an authenticated user session.",
                },
                403,
                rate,
            )

        if not API_KEY_PATTERN.match(raw_token):
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid API key format."}, 401, rate
            )

        key_hash = sha256_hex(raw_token)
        record = await store.find_api_key_by_hash(key_hash)
        if not record:
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid API key."}, 401, rate
            )

        if record.get("revoked_at"):
            return None, json_response(
                {"ok": False, "error": "Unauthorized: API key has been revoked."}, 401, rate
            )

        expires_at = record.get("expires_at")
        if expires_at:
            exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if exp_dt <= datetime.now(UTC):
                return None, json_response(
                    {"ok": False, "error": "Unauthorized: API key has expired."}, 401, rate
                )

        scopes = record.get("scopes") or [ApiScope.READ, ApiScope.WRITE]
        if required_scope not in scopes:
            return None, json_response(
                {
                    "ok": False,
                    "error": f'Forbidden: API key lacks required "{required_scope}" scope.',
                },
                403,
                rate,
            )

        if background_tasks is not None:
            background_tasks.add_task(store.touch_api_key_last_used, record["id"])

        return (
            AuthContext(
                user_id=record["user_id"],
                auth_method=AuthMethod.API_KEY,
                key_id=record["id"],
                key_name=record["name"],
                scopes=list(scopes),
                raw_token=raw_token,
            ),
            None,
        )

    if allow_jwt and JWT_PATTERN.match(raw_token):
        verified = await store.verify_supabase_jwt(raw_token)
        if not verified:
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid or expired user session."}, 401, rate
            )
        return (
            AuthContext(
                user_id=verified["user_id"],
                auth_method=AuthMethod.JWT,
                scopes=[ApiScope.READ, ApiScope.WRITE],
                raw_token=raw_token,
            ),
            None,
        )

    return None, json_response(
        {"ok": False, "error": "Unauthorized: invalid API key or session token format."}, 401, rate
    )


async def auth_guard(
    request: Request,
    background_tasks: BackgroundTasks,
    *,
    required_scope: ApiScope | str = ApiScope.READ,
    require_jwt: bool = False,
) -> tuple[AuthContext | None, GoldVaultStore | None, Response | None]:
    rate = get_rate(request)
    store = get_store(request)
    if store is None:
        return None, None, store_unavailable(rate)
    auth, err = await authenticate_request(
        request,
        store,
        rate,
        required_scope=required_scope,
        allow_jwt=True,
        require_jwt=require_jwt,
        background_tasks=background_tasks,
    )
    return auth, store, err


async def parse_json_body[ModelT: BaseModel](
    request: Request,
    model_cls: type[ModelT],
    rate: RateLimitDecision | None,
) -> tuple[ModelT | None, Response | None]:
    ok, raw, err_status, err_msg = await read_bounded_json_body(request)
    if not ok:
        return None, json_response({"ok": False, "error": err_msg}, err_status, rate)
    try:
        return model_cls.model_validate(raw), None
    except ValidationError as exc:
        return None, json_response(
            {"ok": False, "error": "Validation failed", "details": format_validation_errors(exc)},
            400,
            rate,
        )


def parse_query_model[ModelT: BaseModel](
    request: Request,
    model_cls: type[ModelT],
    rate: RateLimitDecision | None,
) -> tuple[ModelT | None, Response | None]:
    try:
        return model_cls.model_validate(dict(request.query_params)), None
    except ValidationError as exc:
        return None, json_response(
            {
                "ok": False,
                "error": "Invalid query parameters",
                "details": format_validation_errors(exc),
            },
            400,
            rate,
        )
