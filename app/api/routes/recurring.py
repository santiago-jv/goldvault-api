from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import format_recurring
from app.domain.enums import ApiScope, MovementStatus, MovementType
from app.security.guardrails import generate_secure_id, json_response
from app.services.ledger_service import create_single_movement, resolve_default_space
from app.types import RecurringRecord
from app.validation.schemas import (
    CreateMovementInput,
    CreateRecurringInput,
    PayRecurringInput,
    SkipRecurringInput,
    is_safe_id,
)


def create_recurring_router() -> APIRouter:
    router = APIRouter()

    @router.get("/recurring")
    async def list_recurring(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        rec_skipped = list(space.get("rec_skipped") or []) if space else []
        items = await store.list_recurring(auth.user_id, raw_space)
        formatted = []
        for it in items:
            prefix = f"{it['id']}:"
            skipped_yms = {s[len(prefix) :] for s in rec_skipped if s.startswith(prefix)}
            formatted.append(format_recurring(it, skipped_yms=skipped_yms))
        return json_response({"ok": True, "recurring": formatted}, 200, rate)

    @router.post("/recurring")
    async def create_recurring(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateRecurringInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        resolved_day = (
            parsed.day if parsed.day is not None else int(str(parsed.due_date).split("-")[2])
        )
        rec: RecurringRecord = {
            "id": generate_secure_id("rec"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "desc": parsed.desc,
            "amount": parsed.amount,
            "category": parsed.category,
            "account": parsed.account,
            "credit_card": parsed.credit_card,
            "day": resolved_day,
            "active": parsed.active,
            "last_paid_date": None,
        }
        saved = await store.upsert_recurring(rec)
        return json_response({"ok": True, "recurring": format_recurring(saved)}, 201, rate)

    @router.post("/recurring/{rec_id}/skip")
    async def skip_recurring(
        rec_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, SkipRecurringInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        rec = await store.get_recurring(auth.user_id, clean_id)
        if not rec:
            return json_response({"ok": False, "error": "Recurring item not found."}, 404, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, rec.get("space_id"))
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        rec_skipped = list(space.get("rec_skipped") or [])
        token = f"{clean_id}:{parsed.ym}"
        if token not in rec_skipped:
            rec_skipped.append(token)
            await store.upsert_space({**space, "rec_skipped": rec_skipped})
        prefix = f"{clean_id}:"
        skipped_yms = {s[len(prefix) :] for s in rec_skipped if s.startswith(prefix)}
        return json_response(
            {
                "ok": True,
                "recurring_id": clean_id,
                "skipped_ym": parsed.ym,
                "recurring": format_recurring(rec, skipped_yms=skipped_yms),
            },
            200,
            rate,
        )

    @router.delete("/recurring/{rec_id}")
    async def delete_recurring(
        rec_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        rec = await store.get_recurring(auth.user_id, clean_id)
        deleted = await store.delete_recurring(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Recurring item not found."}, 404, rate)
        spaces = await store.list_spaces(auth.user_id)
        prefix = f"{clean_id}:"
        for sp in spaces:
            if rec and sp.get("id") != rec.get("space_id"):
                continue
            existing_skips = list(sp.get("rec_skipped") or [])
            cleaned_skips = [s for s in existing_skips if not s.startswith(prefix)]
            if len(cleaned_skips) != len(existing_skips):
                await store.upsert_space({**sp, "rec_skipped": cleaned_skips})
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    @router.post("/recurring/{rec_id}/pay")
    async def pay_recurring(
        rec_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, PayRecurringInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        rec = await store.get_recurring(auth.user_id, clean_id)
        if not rec:
            return json_response({"ok": False, "error": "Recurring item not found."}, 404, rate)

        pay_date = parsed.date or today_iso()
        pay_amount = parsed.amount if parsed.amount is not None else float(rec["amount"])
        spaces = await store.list_spaces(auth.user_id)
        mv_inp = CreateMovementInput(
            space_id=rec["space_id"],
            date=pay_date,
            type=MovementType.EXPENSE,
            amount=pay_amount,
            desc=rec["desc"],
            category=rec.get("category"),
            account=rec.get("account"),
            credit_card=rec.get("credit_card"),
            source="recurring",
            external_ref=f"recurring:{rec['id']}:{pay_date[:7]}",
            status=MovementStatus.PAID,
        )
        mv_status, created_mv, _, deduped, mv_err = await create_single_movement(
            store, auth.user_id, spaces, mv_inp
        )
        if mv_err:
            return json_response({"ok": False, "error": mv_err}, mv_status, rate)
        updated_rec = await store.upsert_recurring({**rec, "last_paid_date": pay_date})
        return json_response(
            {
                "ok": True,
                "idempotent": deduped,
                "recurring": format_recurring(updated_rec),
                "movement": created_mv,
            },
            200 if deduped else 201,
            rate,
        )

    return router
