from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable
from app.domain.enums import OPEN_PENDING_STATUSES, ApiScope, MovementStatus, MovementType
from app.security.guardrails import generate_secure_id, json_response
from app.services.ledger_service import resolve_default_space
from app.types import GoalRecord
from app.validation.schemas import CreateGoalInput, UpsertGoalInput, is_safe_id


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

        goals = await store.list_goals(auth.user_id, raw_space)
        saving_movs = await store.list_movements(
            auth.user_id, space_id=raw_space, movement_type=MovementType.SAVING, limit=None
        )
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

        enriched: list[dict[str, Any]] = []
        for g in goals:
            gid = g["id"]
            saved = saved_by_goal.get(gid, 0)
            pending_saved = pending_by_goal.get(gid, 0)
            target = int(g.get("target", 0))
            pct = min(100, round((saved / target) * 100)) if target > 0 else 0
            enriched.append(
                {**g, "saved": saved, "pending_saved": pending_saved, "progress_pct": pct}
            )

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
        saved = await store.upsert_goal(
            {
                "id": clean_id,
                "user_id": auth.user_id,
                "space_id": space["id"],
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
