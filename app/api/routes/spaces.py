from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable
from app.domain.enums import ApiScope, MovementStatus
from app.security.guardrails import json_response
from app.services.ledger_service import resolve_default_space
from app.types import SpaceRecord
from app.validation.schemas import PatchSpaceInput, UpsertSpaceInput, is_safe_id


def create_spaces_router() -> APIRouter:
    router = APIRouter()

    @router.get("/spaces")
    async def list_spaces(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        return json_response({"ok": True, "spaces": spaces}, 200, rate)

    @router.put("/spaces/{space_id}")
    async def upsert_space(
        space_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, UpsertSpaceInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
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
        if parsed.cycle_start_day is not None:
            space_payload["cycle_start_day"] = parsed.cycle_start_day
        saved = await store.upsert_space(space_payload)
        return json_response({"ok": True, "space": saved}, 200, rate)

    @router.patch("/spaces/{space_id}")
    async def patch_space(
        space_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, PatchSpaceInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        existing = resolve_default_space(spaces, clean_id)
        if not existing:
            return json_response({"ok": False, "error": "Space not found."}, 404, rate)
        fields = parsed.model_fields_set
        updated: SpaceRecord = {**existing, "id": clean_id, "user_id": auth.user_id}
        if "name" in fields and parsed.name is not None:
            updated["name"] = parsed.name
        if "emoji" in fields and parsed.emoji is not None:
            updated["emoji"] = parsed.emoji
        if "categories" in fields and parsed.categories is not None:
            updated["categories"] = [{"name": c.name, "icon": c.icon} for c in parsed.categories]
        if "accounts" in fields and parsed.accounts is not None:
            updated["accounts"] = list(parsed.accounts)
        if "credit_cards" in fields and parsed.credit_cards is not None:
            updated["credit_cards"] = list(parsed.credit_cards)
        if "sources" in fields and parsed.sources is not None:
            updated["sources"] = list(parsed.sources)
        if "budgets" in fields and parsed.budgets is not None:
            updated["budgets"] = dict(parsed.budgets)
        if "cycle_start_day" in fields:
            updated["cycle_start_day"] = parsed.cycle_start_day
        saved = await store.upsert_space(updated)
        return json_response({"ok": True, "space": saved}, 200, rate)

    @router.delete("/spaces/{space_id}")
    async def delete_space(
        space_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        unknown_qs = set(request.query_params.keys()) - {"force"}
        if unknown_qs:
            return json_response(
                {
                    "ok": False,
                    "error": f"Unknown query parameters: {', '.join(sorted(unknown_qs))}",
                },
                400,
                rate,
            )
        force = request.query_params.get("force", "").lower() in {"1", "true", "yes"}
        spaces = await store.list_spaces(auth.user_id)
        existing = resolve_default_space(spaces, clean_id)
        if not existing:
            return json_response({"ok": False, "error": "Space not found."}, 404, rate)
        if len(spaces) <= 1:
            return json_response(
                {"ok": False, "error": "Cannot delete your only remaining space."}, 400, rate
            )
        if not force:
            movs = await store.list_movements(auth.user_id, space_id=clean_id, limit=None)
            active_movs = [
                m
                for m in movs
                if not m.get("deleted_at") and m.get("status") != MovementStatus.CANCELLED
            ]
            accts = await store.list_accounts(auth.user_id, clean_id)
            non_zero_accts = [a for a in accts if abs(float(a.get("balance", 0))) > 0.005]
            cards = await store.list_credit_cards(auth.user_id, clean_id)
            active_cards = [c for c in cards if abs(float(c.get("current_balance", 0))) > 0.005]
            loans = await store.list_loans(auth.user_id, clean_id)
            active_loans = [ln for ln in loans if abs(float(ln.get("balance", 0))) > 0.005]
            if active_movs or non_zero_accts or active_cards or active_loans:
                return json_response(
                    {
                        "ok": False,
                        "error": (
                            "Space has active movements or non-zero balances. "
                            "Pass ?force=true to permanently delete it and all its data."
                        ),
                    },
                    409,
                    rate,
                )
        deleted = await store.delete_space(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Space not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
