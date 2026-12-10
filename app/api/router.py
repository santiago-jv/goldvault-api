from __future__ import annotations

import asyncio
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from pydantic import ValidationError

from app.security.guardrails import (
    API_KEY_PATTERN,
    JWT_PATTERN,
    RateLimitDecision,
    extract_api_key,
    generate_raw_api_key,
    generate_secure_id,
    json_response,
    read_bounded_json_body,
    sha256_hex,
)
from app.types import AuthContext, GoalRecord, GoldVaultStore, MovementRecord, SpaceRecord
from app.validation.schemas import (
    CreateApiKeyInput,
    CreateCreditCardInput,
    CreateGoalInput,
    CreateMovementInput,
    ListMovementsQuery,
    SummaryQuery,
    UpdateMovementInput,
    UpsertBudgetInput,
    UpsertGoalInput,
    UpsertMovementInput,
    UpsertProfileInput,
    UpsertSpaceInput,
    current_iso_date,
    current_year_month,
    format_validation_errors,
    is_safe_id,
    is_year_month,
)

DEFAULT_USD_COP_RATE = 4200.0


def normalize_query(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.lower().strip()


def resolve_default_space(
    spaces: list[SpaceRecord], requested_space_id: str | None = None
) -> SpaceRecord | None:
    if not spaces:
        return None
    if requested_space_id:
        for sp in spaces:
            if sp.get("id") == requested_space_id:
                return sp
        return None
    return spaces[0]


async def fetch_live_usd_to_cop_rate() -> float:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get("https://open.er-api.com/v6/latest/USD")
        if res.is_success:
            data = res.json()
            cop = data.get("rates", {}).get("COP") if isinstance(data, dict) else None
            if isinstance(cop, (int, float)) and cop > 0:
                return float(cop)
    except Exception:
        pass
    return DEFAULT_USD_COP_RATE


async def authenticate_request(
    request: Request,
    store: GoldVaultStore,
    rate: RateLimitDecision | None = None,
    *,
    required_scope: str = "read",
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

    # Path A: Per-user API Key (`gv_live_...`)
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

        scopes = record.get("scopes") or ["read", "write"]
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
                auth_method="api-key",
                key_id=record["id"],
                key_name=record["name"],
                scopes=list(scopes),
                raw_token=raw_token,
            ),
            None,
        )

    # Path B: Supabase Google OAuth Session JWT
    if allow_jwt and JWT_PATTERN.match(raw_token):
        verified = await store.verify_supabase_jwt(raw_token)
        if not verified:
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid or expired user session."}, 401, rate
            )
        return (
            AuthContext(
                user_id=verified["user_id"],
                auth_method="jwt",
                scopes=["read", "write"],
                raw_token=raw_token,
            ),
            None,
        )

    return None, json_response(
        {"ok": False, "error": "Unauthorized: invalid API key or session token format."}, 401, rate
    )


def _get_rate(request: Request) -> RateLimitDecision | None:
    return getattr(request.state, "rate", None)


def _get_store(request: Request) -> GoldVaultStore | None:
    return getattr(request.state, "store", None)


def _store_unavailable(rate: RateLimitDecision | None) -> Response:
    return json_response(
        {"ok": False, "error": "Server configuration error: backend credentials not configured."},
        503,
        rate,
    )


def create_api_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    async def _auth(
        request: Request,
        background_tasks: BackgroundTasks,
        *,
        required_scope: str = "read",
        require_jwt: bool = False,
    ) -> tuple[AuthContext | None, GoldVaultStore | None, Response | None]:
        rate = _get_rate(request)
        store = _get_store(request)
        if store is None:
            return None, None, _store_unavailable(rate)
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

    # ── Client App Bootstrap & Profile Routes ───────────────────────────────────

    @router.get("/bootstrap")
    async def bootstrap(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        spaces, goals, movements, profile = await asyncio.gather(
            store.list_spaces(auth.user_id),
            store.list_goals(auth.user_id),
            store.list_movements(auth.user_id, limit=2000),
            store.get_profile(auth.user_id),
        )
        return json_response(
            {
                "ok": True,
                "spaces": spaces,
                "goals": goals,
                "movements": movements,
                "profile": profile,
            },
            200,
            rate,
        )

    @router.put("/profile")
    async def upsert_profile(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertProfileInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        profile = await store.upsert_profile(
            {
                "user_id": auth.user_id,
                "display_name": parsed.display_name,
                "avatar": parsed.avatar,
            }
        )
        return json_response({"ok": True, "profile": profile}, 200, rate)

    # ── Per-User API Keys Management (JWT-only) ─────────────────────────────────

    @router.get("/api-keys")
    async def list_api_keys(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, require_jwt=True)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        keys = await store.list_api_keys(auth.user_id)
        return json_response({"ok": True, "api_keys": keys}, 200, rate)

    @router.post("/api-keys")
    async def create_api_key(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateApiKeyInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        raw_key = generate_raw_api_key()
        key_hash = sha256_hex(raw_key)
        key_prefix = raw_key[:16]
        expires_at = (
            (datetime.now(UTC) + timedelta(days=parsed.expires_in_days))
            .isoformat()
            .replace("+00:00", "Z")
            if parsed.expires_in_days
            else None
        )
        created = await store.insert_api_key(
            {
                "user_id": auth.user_id,
                "name": parsed.name,
                "key_prefix": key_prefix,
                "key_hash": key_hash,
                "scopes": list(parsed.scopes),
                "expires_at": expires_at,
                "revoked_at": None,
            }
        )
        return json_response({"ok": True, "api_key": created, "secret": raw_key}, 201, rate)

    @router.post("/api-keys/{key_id}/rotate")
    async def rotate_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        raw_key = generate_raw_api_key()
        rotated = await store.rotate_api_key(
            auth.user_id, clean_id, raw_key[:16], sha256_hex(raw_key)
        )
        if not rotated:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "api_key": rotated, "secret": raw_key}, 200, rate)

    @router.post("/api-keys/{key_id}/revoke")
    async def revoke_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        revoked = await store.revoke_api_key(auth.user_id, clean_id)
        if not revoked:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "revoked_id": clean_id}, 200, rate)

    @router.delete("/api-keys/{key_id}")
    async def delete_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        deleted = await store.delete_api_key(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    # ── Spaces Routes ───────────────────────────────────────────────────────────

    @router.get("/spaces")
    async def list_spaces(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        return json_response({"ok": True, "spaces": spaces}, 200, rate)

    @router.put("/spaces/{space_id}")
    async def upsert_space(
        space_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertSpaceInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        space_payload: SpaceRecord = {
            "id": clean_id,
            "user_id": auth.user_id,
            "name": parsed.name,
            "emoji": parsed.emoji,
            "categories": [{"name": c.name, "icon": c.icon} for c in parsed.categories],
            "accounts": list(parsed.accounts),
            "credit_cards": list(parsed.credit_cards),
            "sources": list(parsed.sources),
            "frequents": list(parsed.frequents),
            "budgets": dict(parsed.budgets),
            "rec_skipped": list(parsed.rec_skipped),
        }
        saved = await store.upsert_space(space_payload)
        return json_response({"ok": True, "space": saved}, 200, rate)

    # ── Accounts, Credit Cards & Budgets Routes ─────────────────────────────────

    @router.get("/accounts")
    async def list_accounts(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "accounts": list(space.get("accounts") or []),
            },
            200,
            rate,
        )

    @router.get("/credit-cards")
    async def list_credit_cards(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "credit_cards": list(space.get("credit_cards") or []),
            },
            200,
            rate,
        )

    @router.get("/budgets")
    async def list_budgets(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        raw_ym = request.query_params.get("ym")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        if raw_ym and not is_year_month(raw_ym):
            return json_response(
                {"ok": False, "error": "Month must use YYYY-MM format."}, 400, rate
            )
        ym = raw_ym or current_year_month()
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        rows = await store.list_movements(
            auth.user_id, space_id=space["id"], ym=ym, movement_type="expense", limit=500
        )
        spent_by_cat: dict[str, int] = {}
        for m in rows:
            if m.get("status") != "cancelled":
                cat = m.get("category") or "Otros"
                spent_by_cat[cat] = spent_by_cat.get(cat, 0) + int(m.get("amount", 0))
        budgets_map = space.get("budgets") or {}
        items = []
        for cat, cap in budgets_map.items():
            cap_int = int(cap)
            spent = spent_by_cat.get(cat, 0)
            items.append(
                {
                    "category": cat,
                    "budget": cap_int,
                    "spent": spent,
                    "remaining": cap_int - spent,
                    "budget_pct": round((spent / cap_int) * 100) if cap_int > 0 else None,
                }
            )
        return json_response(
            {"ok": True, "space_id": space["id"], "ym": ym, "budgets": items}, 200, rate
        )

    @router.put("/budgets")
    async def upsert_budget(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertBudgetInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        budgets_map = dict(space.get("budgets") or {})
        if parsed.amount == 0:
            budgets_map.pop(parsed.category, None)
        else:
            budgets_map[parsed.category] = parsed.amount
        await store.upsert_space({**space, "budgets": budgets_map})
        return json_response(
            {"ok": True, "space_id": space["id"], "budgets": budgets_map}, 200, rate
        )

    @router.post("/credit-cards")
    async def create_credit_card(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateCreditCardInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = list(space.get("credit_cards") or [])
        card_name = parsed.name.strip()
        already_exists = any(normalize_query(c) == normalize_query(card_name) for c in existing)
        if not already_exists:
            existing.append(card_name)
            await store.upsert_space({**space, "credit_cards": existing})
        return json_response(
            {"ok": True, "space_id": space["id"], "credit_cards": existing},
            200 if already_exists else 201,
            rate,
        )

    @router.delete("/credit-cards/{card_name}")
    async def delete_credit_card(
        card_name: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_name = unquote(card_name).strip()
        if not clean_name or len(clean_name) > 80:
            return json_response({"ok": False, "error": "Invalid credit card name."}, 400, rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = list(space.get("credit_cards") or [])
        target = normalize_query(clean_name)
        remaining = [c for c in existing if normalize_query(c) != target]
        if len(remaining) == len(existing):
            return json_response({"ok": False, "error": "Credit card not found."}, 404, rate)
        await store.upsert_space({**space, "credit_cards": remaining})
        return json_response(
            {"ok": True, "space_id": space["id"], "credit_cards": remaining}, 200, rate
        )

    # ── Summary Route ───────────────────────────────────────────────────────────

    @router.get("/summary")
    async def monthly_summary(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_params = dict(request.query_params)
        try:
            parsed = SummaryQuery.model_validate(raw_params)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Invalid query parameters",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

        ym = parsed.ym or current_year_month()
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        rows = await store.list_movements(auth.user_id, space_id=space["id"], ym=ym, limit=500)
        active = [m for m in rows if m.get("status") != "cancelled"]

        income = 0
        expense = 0
        saving = 0
        pending_count = 0
        pending_total = 0
        by_cat_map: dict[str, int] = {}
        by_account: dict[str, int] = {}
        by_credit_card: dict[str, int] = {}

        for m in active:
            amt = int(m.get("amount", 0))
            mtype = m.get("type")
            if mtype == "income":
                income += amt
            elif mtype == "saving":
                saving += amt
            else:
                expense += amt
                cat = m.get("category") or "Otros"
                by_cat_map[cat] = by_cat_map.get(cat, 0) + amt

            if mtype != "income":
                if m.get("payment_method") == "credit_card":
                    card = m.get("account") or "Tarjeta de crédito"
                    by_credit_card[card] = by_credit_card.get(card, 0) + amt
                else:
                    acc = m.get("account") or "Sin cuenta"
                    by_account[acc] = by_account.get(acc, 0) + amt
                if m.get("status") == "pending":
                    pending_count += 1
                    pending_total += amt

        budgets = space.get("budgets") or {}
        by_category = []
        for cat, spent in sorted(by_cat_map.items(), key=lambda kv: kv[1], reverse=True):
            raw_cap = budgets.get(cat)
            cap = int(raw_cap) if isinstance(raw_cap, (int, float)) and raw_cap > 0 else None
            by_category.append(
                {
                    "category": cat,
                    "spent": spent,
                    "budget": cap,
                    "budget_pct": round((spent / cap) * 100) if cap else None,
                }
            )

        summary = {
            "ym": ym,
            "space_id": space["id"],
            "space_name": space["name"],
            "currency": "COP",
            "income": income,
            "expense": expense,
            "saving": saving,
            "available": income - expense - saving,
            "movement_count": len(active),
            "pending_count": pending_count,
            "pending_total": pending_total,
            "by_category": by_category,
            "by_account": by_account,
            "by_credit_card": by_credit_card,
        }
        return json_response({"ok": True, "summary": summary}, 200, rate)

    # ── Movements Routes ────────────────────────────────────────────────────────

    @router.get("/movements")
    async def list_movements(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_params = dict(request.query_params)
        try:
            filters = ListMovementsQuery.model_validate(raw_params)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Invalid query parameters",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

        rows = await store.list_movements(
            auth.user_id,
            space_id=filters.space_id,
            ym=filters.ym,
            movement_type=filters.type,
            status=filters.status,
            updated_since=filters.updated_since,
            limit=filters.limit,
        )
        if filters.payment_method:
            rows = [
                m for m in rows if (m.get("payment_method") or "account") == filters.payment_method
            ]
        if filters.category:
            target = normalize_query(filters.category)
            rows = [m for m in rows if normalize_query(m.get("category") or "") == target]
        if filters.account:
            target = normalize_query(filters.account)
            rows = [m for m in rows if normalize_query(m.get("account") or "") == target]
        if filters.q:
            needle = normalize_query(filters.q)
            rows = [
                m
                for m in rows
                if needle
                in normalize_query(
                    f"{m.get('desc') or ''} {m.get('category') or ''} "
                    f"{m.get('account') or ''} {m.get('source') or ''}"
                )
            ]

        return json_response({"ok": True, "count": len(rows), "movements": rows}, 200, rate)

    @router.post("/movements")
    async def create_movement(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            inp = CreateMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, inp.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        is_usd = inp.currency == "USD"
        resolved_fx = (
            (inp.fx_rate if inp.fx_rate is not None else await fetch_live_usd_to_cop_rate())
            if is_usd
            else inp.fx_rate
        )
        amount_cop = (
            round(inp.amount * (resolved_fx or DEFAULT_USD_COP_RATE))
            if is_usd
            else round(inp.amount)
        )

        has_card_shorthand = bool(inp.credit_card and inp.credit_card.strip())
        resolved_method: str = (
            "account"
            if inp.type == "income"
            else ("credit_card" if has_card_shorthand else inp.payment_method)
        )
        space_accounts = space.get("accounts") or []
        space_cards = space.get("credit_cards") or []
        space_sources = space.get("sources") or []

        if resolved_method == "credit_card":
            resolved_account = (
                (inp.credit_card or "").strip()
                or (inp.account or "").strip()
                or (space_cards[0] if space_cards else "Tarjeta de crédito")
            )
            existing_cards = list(space_cards)
            if not any(
                normalize_query(c) == normalize_query(resolved_account) for c in existing_cards
            ):
                existing_cards.append(resolved_account)
                await store.upsert_space({**space, "credit_cards": existing_cards})
        else:
            resolved_account = (inp.account or "").strip() or (
                space_accounts[0] if space_accounts else "Efectivo"
            )

        record: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": inp.date or current_iso_date(),
            "type": inp.type,
            "desc": inp.desc,
            "amount": amount_cop,
            "category": (inp.category or "Otros") if inp.type == "expense" else None,
            "account": resolved_account,
            "payment_method": "credit_card" if resolved_method == "credit_card" else "account",
            "status": "paid" if inp.type == "income" else inp.status,
            "goal_id": inp.goal_id if inp.type == "saving" else None,
            "source": (inp.source or (space_sources[0] if space_sources else "Ingreso"))
            if inp.type == "income"
            else None,
            "orig_currency": "USD" if is_usd else inp.orig_currency,
            "orig_amount": inp.amount if is_usd else inp.orig_amount,
            "fx_rate": (resolved_fx or DEFAULT_USD_COP_RATE) if is_usd else inp.fx_rate,
        }
        created = await store.create_movement(record)
        return json_response({"ok": True, "movement": created}, 201, rate)

    @router.put("/movements/{movement_id}")
    async def upsert_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            d = UpsertMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        mov_payload: MovementRecord = {
            "id": clean_id,
            "user_id": auth.user_id,
            "space_id": d.space_id,
            "date": d.date,
            "type": d.type,
            "desc": d.desc,
            "amount": d.amount,
            "category": d.category,
            "account": d.account,
            "payment_method": d.payment_method,
            "status": d.status,
            "goal_id": d.goal_id,
            "source": d.source,
            "orig_currency": d.orig_currency,
            "orig_amount": d.orig_amount,
            "fx_rate": d.fx_rate,
            "auto_bank": d.auto_bank,
            "auto_raw": d.auto_raw,
            "auto_reviewed": d.auto_reviewed,
        }
        saved = await store.upsert_movement(mov_payload)
        return json_response({"ok": True, "movement": saved}, 200, rate)

    @router.patch("/movements/{movement_id}")
    async def patch_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpdateMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        patch_data = parsed.model_dump(exclude_unset=True)
        updated = await store.update_movement(auth.user_id, clean_id, patch_data)
        if not updated:
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        return json_response({"ok": True, "movement": updated}, 200, rate)

    @router.delete("/movements/{movement_id}")
    async def delete_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        deleted = await store.delete_movement(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    # ── Goals Routes ────────────────────────────────────────────────────────────

    @router.get("/goals")
    async def list_goals(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)

        goals = await store.list_goals(auth.user_id, raw_space)
        saving_movs = await store.list_movements(
            auth.user_id, space_id=raw_space, movement_type="saving", limit=500
        )
        saved_by_goal: dict[str, int] = {}
        for m in saving_movs:
            gid = m.get("goal_id")
            if m.get("status") != "cancelled" and gid:
                saved_by_goal[gid] = saved_by_goal.get(gid, 0) + int(m.get("amount", 0))

        enriched: list[dict[str, Any]] = []
        for g in goals:
            gid = g["id"]
            saved = saved_by_goal.get(gid, 0)
            target = int(g.get("target", 0))
            pct = min(100, round((saved / target) * 100)) if target > 0 else 0
            enriched.append({**g, "saved": saved, "progress_pct": pct})

        return json_response({"ok": True, "goals": enriched}, 200, rate)

    @router.post("/goals")
    async def create_goal(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateGoalInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        goal: GoalRecord = {
            "id": generate_secure_id("goal"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": parsed.name,
            "target": parsed.target,
            "achieved_at": None,
        }
        created = await store.create_goal(goal)
        return json_response({"ok": True, "goal": created}, 201, rate)

    @router.put("/goals/{goal_id}")
    async def upsert_goal(
        goal_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertGoalInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        saved = await store.upsert_goal(
            {
                "id": clean_id,
                "user_id": auth.user_id,
                "space_id": parsed.space_id,
                "name": parsed.name,
                "target": parsed.target,
                "achieved_at": parsed.achieved_at,
            }
        )
        return json_response({"ok": True, "goal": saved}, 200, rate)

    @router.delete("/goals/{goal_id}")
    async def delete_goal(
        goal_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        deleted = await store.delete_goal(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Goal not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
