from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import normalize_text
from app.domain.enums import (
    OPEN_PENDING_STATUSES,
    ApiScope,
    CurrencyCode,
    MovementStatus,
    MovementType,
)
from app.security.guardrails import generate_secure_id, json_response
from app.services.fx_service import resolve_usd_cop_rate
from app.services.ledger_service import resolve_default_space
from app.types import AccountRecord, GoalRecord
from app.validation.schemas import CreateGoalInput, PatchGoalInput, UpsertGoalInput, is_safe_id


def _resolve_linked_account(ref: str | None, accounts: list[AccountRecord]) -> AccountRecord | None:
    clean = (ref or "").strip()
    if not clean:
        return None
    norm = normalize_text(clean)
    for acct in accounts:
        if acct.get("id") == clean or normalize_text(acct.get("name") or "") == norm:
            return acct
    return None


def _enrich_goal(
    g: GoalRecord,
    *,
    saved_by_goal: dict[str, int],
    pending_by_goal: dict[str, int],
    accounts: list[AccountRecord],
    fx_rate: float | None,
) -> dict[str, Any]:
    gid = g["id"]
    pending_saved = pending_by_goal.get(gid, 0)
    linked_ref = g.get("linked_account_id")
    linked_acct = _resolve_linked_account(linked_ref, accounts)
    manual_saved = g.get("saved")

    if linked_acct is not None:
        bal = float(linked_acct.get("balance", 0))
        if (
            str(linked_acct.get("currency") or CurrencyCode.COP).upper() == CurrencyCode.USD
            and fx_rate
        ):
            bal = bal * fx_rate
        saved_val: float | int = round(max(0.0, bal), 2)
        tracking_mode = "account"
    elif manual_saved is not None:
        saved_val = round(float(manual_saved), 2)
        if saved_val == int(saved_val):
            saved_val = int(saved_val)
        tracking_mode = "manual"
    else:
        saved_val = saved_by_goal.get(gid, 0)
        tracking_mode = "movements"

    target = int(g.get("target", 0))
    pct = min(100, round((float(saved_val) / target) * 100)) if target > 0 else 0
    return {
        **g,
        "saved": saved_val,
        "saved_override": float(manual_saved) if manual_saved is not None else None,
        "linked_account_id": linked_acct["id"] if linked_acct is not None else linked_ref,
        "linked_account_name": linked_acct["name"] if linked_acct is not None else None,
        "tracking_mode": tracking_mode,
        "pending_saved": pending_saved,
        "progress_pct": pct,
    }


def create_goals_router() -> APIRouter:
    router = APIRouter()

    @router.get("/goals")
    async def list_goals(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)

        goals, saving_movs, accounts = await asyncio.gather(
            store.list_goals(auth.user_id, raw_space),
            store.list_movements(
                auth.user_id, space_id=raw_space, movement_type=MovementType.SAVING, limit=None
            ),
            store.list_accounts(auth.user_id, raw_space),
        )
        has_usd = any(
            str(a.get("currency") or CurrencyCode.COP).upper() == CurrencyCode.USD for a in accounts
        )
        fx_rate = await resolve_usd_cop_rate(store, auth.user_id, today_iso()) if has_usd else None

        saved_by_goal: dict[str, int] = {}
        pending_by_goal: dict[str, int] = {}
        for m in saving_movs:
            gid = m.get("goal_id")
            if not gid:
                continue
            st = m.get("status")
            if st == MovementStatus.PAID:
                saved_by_goal[gid] = saved_by_goal.get(gid, 0) + int(m.get("amount", 0))
            elif st in OPEN_PENDING_STATUSES:
                pending_by_goal[gid] = pending_by_goal.get(gid, 0) + int(m.get("amount", 0))

        enriched = [
            _enrich_goal(
                g,
                saved_by_goal=saved_by_goal,
                pending_by_goal=pending_by_goal,
                accounts=accounts,
                fx_rate=fx_rate,
            )
            for g in goals
        ]
        return json_response({"ok": True, "goals": enriched}, 200, rate)

    @router.post("/goals")
    async def create_goal(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateGoalInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        accounts = await store.list_accounts(auth.user_id, space["id"])
        linked_ref = parsed.linked_account_id or parsed.account
        linked_acct = _resolve_linked_account(linked_ref, accounts) if linked_ref else None
        if linked_ref and linked_acct is None:
            return json_response(
                {"ok": False, "error": f'Linked account "{linked_ref}" not found in this space.'},
                404,
                rate,
            )

        goal: GoalRecord = {
            "id": generate_secure_id("goal"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": parsed.name,
            "target": parsed.target,
            "saved": round(float(parsed.saved), 2) if parsed.saved is not None else None,
            "linked_account_id": linked_acct["id"] if linked_acct is not None else None,
            "achieved_at": None,
        }
        created = await store.create_goal(goal)
        enriched = _enrich_goal(
            created, saved_by_goal={}, pending_by_goal={}, accounts=accounts, fx_rate=None
        )
        return json_response({"ok": True, "goal": enriched}, 201, rate)

    @router.put("/goals/{goal_id}")
    async def upsert_goal(
        goal_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, UpsertGoalInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        accounts = await store.list_accounts(auth.user_id, space["id"])
        linked_ref = parsed.linked_account_id or parsed.account
        linked_acct = _resolve_linked_account(linked_ref, accounts) if linked_ref else None
        if linked_ref and linked_acct is None:
            return json_response(
                {"ok": False, "error": f'Linked account "{linked_ref}" not found in this space.'},
                404,
                rate,
            )

        payload: GoalRecord = {
            "id": clean_id,
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": parsed.name,
            "target": parsed.target,
            "achieved_at": parsed.achieved_at,
        }
        if "saved" in parsed.model_fields_set:
            payload["saved"] = round(float(parsed.saved), 2) if parsed.saved is not None else None
        if {"linked_account_id", "account"} & parsed.model_fields_set:
            payload["linked_account_id"] = linked_acct["id"] if linked_acct is not None else None

        saved = await store.upsert_goal(payload)
        enriched = _enrich_goal(
            saved, saved_by_goal={}, pending_by_goal={}, accounts=accounts, fx_rate=None
        )
        return json_response({"ok": True, "goal": enriched}, 200, rate)

    @router.patch("/goals/{goal_id}")
    async def patch_goal(
        goal_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, PatchGoalInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)

        goals = await store.list_goals(auth.user_id, parsed.space_id)
        existing = next((g for g in goals if g.get("id") == clean_id), None)
        if existing is None:
            return json_response({"ok": False, "error": "Goal not found."}, 404, rate)

        accounts = await store.list_accounts(auth.user_id, existing.get("space_id"))
        fields_set = parsed.model_fields_set
        updated: GoalRecord = {**existing}
        if "name" in fields_set and parsed.name is not None:
            updated["name"] = parsed.name
        if "target" in fields_set and parsed.target is not None:
            updated["target"] = parsed.target
        if "achieved_at" in fields_set:
            updated["achieved_at"] = parsed.achieved_at
        if "saved" in fields_set:
            updated["saved"] = round(float(parsed.saved), 2) if parsed.saved is not None else None
        if {"linked_account_id", "account"} & fields_set:
            linked_ref = (
                parsed.linked_account_id if "linked_account_id" in fields_set else parsed.account
            )
            if linked_ref:
                linked_acct = _resolve_linked_account(linked_ref, accounts)
                if linked_acct is None:
                    return json_response(
                        {
                            "ok": False,
                            "error": f'Linked account "{linked_ref}" not found in this space.',
                        },
                        404,
                        rate,
                    )
                updated["linked_account_id"] = linked_acct["id"]
            else:
                updated["linked_account_id"] = None

        saved_row = await store.upsert_goal(updated)
        enriched = _enrich_goal(
            saved_row, saved_by_goal={}, pending_by_goal={}, accounts=accounts, fx_rate=None
        )
        return json_response({"ok": True, "goal": enriched}, 200, rate)

    @router.delete("/goals/{goal_id}")
    async def delete_goal(
        goal_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        deleted = await store.delete_goal(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Goal not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
