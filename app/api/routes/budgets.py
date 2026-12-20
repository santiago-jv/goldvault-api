from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable
from app.api.finance_helpers import normalize_text, slugify_id
from app.data.supabase_store import month_date_bounds
from app.domain.enums import (
    DEFAULT_CATEGORY_NAME,
    ApiScope,
    BudgetPeriod,
    MovementStatus,
    MovementType,
)
from app.security.guardrails import json_response
from app.services.ledger_service import resolve_default_space
from app.validation.schemas import (
    PatchBudgetInput,
    UpsertBudgetInput,
    current_year_month,
    is_safe_id,
    is_year_month,
)


def create_budgets_router() -> APIRouter:
    router = APIRouter()

    @router.get("/budgets")
    async def list_budgets(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        raw_ym = request.query_params.get("ym")
        raw_from = request.query_params.get("from")
        raw_to = request.query_params.get("to")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        if raw_ym and not is_year_month(raw_ym):
            return json_response(
                {"ok": False, "error": "Month must use YYYY-MM format."}, 400, rate
            )
        has_range = bool(raw_from or raw_to)
        ym = raw_ym or current_year_month()
        start_d, end_d = (raw_from, raw_to) if has_range else month_date_bounds(ym)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        rows = await store.list_movements(
            auth.user_id,
            space_id=space["id"],
            ym=None if has_range else ym,
            from_date=raw_from,
            to_date=raw_to,
            movement_type=MovementType.EXPENSE,
            status=MovementStatus.PAID,
            limit=None,
        )
        spent_by_cat: dict[str, int] = {}
        for m in rows:
            if m.get("status") == MovementStatus.PAID:
                cat = m.get("category") or DEFAULT_CATEGORY_NAME
                spent_by_cat[cat] = spent_by_cat.get(cat, 0) + int(m.get("amount", 0))
        budgets_map = space.get("budgets") or {}
        items = []
        for cat, cap in budgets_map.items():
            cap_int = int(cap)
            spent = spent_by_cat.get(cat, 0)
            items.append(
                {
                    "id": slugify_id("bdg", cat),
                    "category": cat,
                    "limit": cap_int,
                    "budget": cap_int,
                    "spent": spent,
                    "remaining": cap_int - spent,
                    "budget_pct": round((spent / cap_int) * 100) if cap_int > 0 else None,
                    "period": BudgetPeriod.CYCLE if has_range else BudgetPeriod.MONTH,
                }
            )
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "ym": None if has_range else ym,
                "from": start_d,
                "to": end_d,
                "budgets": items,
            },
            200,
            rate,
        )

    @router.post("/budgets")
    @router.put("/budgets")
    async def upsert_budget(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, UpsertBudgetInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        budgets_map = dict(space.get("budgets") or {})
        space_cats = list(space.get("categories") or [])
        matched_cat = next(
            (
                c["name"]
                for c in space_cats
                if normalize_text(c["name"]) == normalize_text(parsed.category)
            ),
            None,
        )
        if matched_cat is None:
            if not parsed.create_category:
                return json_response(
                    {
                        "ok": False,
                        "error": (
                            f'Category "{parsed.category}" does not exist in this space. '
                            "Use an existing category or pass create_category: true."
                        ),
                    },
                    400,
                    rate,
                )
            space_cats.append({"name": parsed.category, "icon": "🏷️"})
            matched_cat = parsed.category

        if parsed.amount == 0:
            budgets_map.pop(matched_cat, None)
        else:
            budgets_map[matched_cat] = parsed.amount
        await store.upsert_space({**space, "categories": space_cats, "budgets": budgets_map})
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "budget": {
                    "id": slugify_id("bdg", matched_cat),
                    "category": matched_cat,
                    "limit": parsed.amount,
                    "currency": parsed.currency,
                    "period": parsed.period,
                },
                "budgets": budgets_map,
            },
            200,
            rate,
        )

    @router.patch("/budgets/{budget_id}")
    async def patch_budget(
        budget_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(budget_id).strip()
        parsed, parse_err = await parse_json_body(request, PatchBudgetInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        budgets_map = dict(space.get("budgets") or {})
        target_cat = next(
            (
                cat
                for cat in budgets_map
                if slugify_id("bdg", cat) == clean_id
                or normalize_text(cat) == normalize_text(clean_id)
            ),
            None,
        )
        if target_cat is None:
            return json_response({"ok": False, "error": "Budget not found."}, 404, rate)
        if parsed.amount == 0:
            budgets_map.pop(target_cat, None)
        else:
            budgets_map[target_cat] = parsed.amount
        await store.upsert_space({**space, "budgets": budgets_map})
        return json_response(
            {"ok": True, "space_id": space["id"], "category": target_cat, "limit": parsed.amount},
            200,
            rate,
        )

    @router.delete("/budgets/{budget_id}")
    async def delete_budget(
        budget_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(budget_id).strip()
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        budgets_map = dict(space.get("budgets") or {})
        target_cat = next(
            (
                cat
                for cat in budgets_map
                if slugify_id("bdg", cat) == clean_id
                or normalize_text(cat) == normalize_text(clean_id)
            ),
            None,
        )
        if target_cat is None:
            return json_response({"ok": False, "error": "Budget not found."}, 404, rate)
        budgets_map.pop(target_cat, None)
        await store.upsert_space({**space, "budgets": budgets_map})
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "deleted_category": target_cat,
                "budgets": budgets_map,
            },
            200,
            rate,
        )

    return router
