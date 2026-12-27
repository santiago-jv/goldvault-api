from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import (
    enrich_loan,
    format_account,
    format_credit_card,
    format_recurring,
    merge_space_accounts,
    merge_space_credit_cards,
)
from app.domain.enums import ApiScope
from app.security.guardrails import generate_raw_api_key, json_response, sha256_hex
from app.services.analytics_service import capture_event
from app.services.fx_service import resolve_usd_cop_rate
from app.services.ledger_service import sanitize_movement_for_client
from app.types import ProfileRecord
from app.validation.schemas import CreateApiKeyInput, UpsertProfileInput, is_safe_id


def create_bootstrap_profile_router() -> APIRouter:
    router = APIRouter()

    @router.get("/bootstrap")
    async def bootstrap(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        fx_task = resolve_usd_cop_rate(store, auth.user_id, today_iso())
        core_task = asyncio.gather(
            store.list_spaces(auth.user_id),
            store.list_goals(auth.user_id),
            store.list_movements(auth.user_id, limit=None),
            store.get_profile(auth.user_id),
        )
        ledger_task = asyncio.gather(
            store.list_accounts(auth.user_id),
            store.list_credit_cards(auth.user_id),
            store.list_loans(auth.user_id),
            store.list_recurring(auth.user_id),
        )
        core, ledger, fx_rate_usd_cop = await asyncio.gather(core_task, ledger_task, fx_task)
        spaces, goals, movements, profile = core
        accounts, credit_cards, loans, recurring = ledger

        merged_accounts: list[dict[str, Any]] = []
        merged_cards: list[dict[str, Any]] = []
        seen_space_ids: set[str] = set()
        for sp in spaces:
            sp_id = str(sp.get("id") or "")
            seen_space_ids.add(sp_id)
            sp_accts = [a for a in accounts if a.get("space_id") == sp_id]
            sp_cards = [c for c in credit_cards if c.get("space_id") == sp_id]
            merged_accounts.extend(merge_space_accounts(sp, sp_accts, auth.user_id))
            merged_cards.extend(merge_space_credit_cards(sp, sp_cards))
        for a in accounts:
            if a.get("space_id") not in seen_space_ids:
                merged_accounts.append(format_account(a))
        for c in credit_cards:
            if c.get("space_id") not in seen_space_ids:
                merged_cards.append(format_credit_card(c))

        return json_response(
            {
                "ok": True,
                "spaces": spaces,
                "goals": goals,
                "movements": [sanitize_movement_for_client(m) for m in movements],
                "profile": profile,
                "accounts": merged_accounts,
                "credit_cards": merged_cards,
                "loans": [enrich_loan(ln) for ln in loans],
                "recurring": [format_recurring(r) for r in recurring],
                "fx_rate_usd_cop": fx_rate_usd_cop,
            },
            200,
            rate,
        )

    @router.put("/profile")
    async def upsert_profile(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, UpsertProfileInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        profile_payload: ProfileRecord = {
            "user_id": auth.user_id,
            "display_name": parsed.display_name,
            "avatar": parsed.avatar,
        }
        if parsed.email is not None:
            profile_payload["email"] = parsed.email
        if parsed.email_digest_enabled is not None:
            profile_payload["email_digest_enabled"] = parsed.email_digest_enabled
        profile = await store.upsert_profile(profile_payload)
        return json_response({"ok": True, "profile": profile}, 200, rate)

    @router.get("/api-keys")
    async def list_api_keys(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks, require_jwt=True)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        keys = await store.list_api_keys(auth.user_id)
        return json_response({"ok": True, "api_keys": keys}, 200, rate)

    @router.post("/api-keys")
    async def create_api_key(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE, require_jwt=True
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateApiKeyInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        raw_key = generate_raw_api_key()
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
                "key_prefix": raw_key[:16],
                "key_hash": sha256_hex(raw_key),
                "scopes": [str(s) for s in parsed.scopes],
                "expires_at": expires_at,
                "revoked_at": None,
            }
        )
        background_tasks.add_task(
            capture_event,
            auth.user_id,
            "api_key_created",
            {"scopes": [str(s) for s in parsed.scopes]},
        )
        return json_response({"ok": True, "api_key": created, "secret": raw_key}, 201, rate)

    @router.post("/api-keys/{key_id}/rotate")
    async def rotate_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE, require_jwt=True
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE, require_jwt=True
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE, require_jwt=True
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        deleted = await store.delete_api_key(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
