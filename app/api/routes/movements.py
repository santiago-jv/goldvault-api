from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import (
    auth_guard,
    get_rate,
    parse_json_body,
    parse_query_model,
    store_unavailable,
)
from app.api.finance_helpers import cycle_date_bounds, dispatch_webhooks, normalize_text
from app.domain.enums import ApiScope, MovementType, PaymentMethod, WebhookEvent
from app.security.guardrails import json_response
from app.services.ledger_service import (
    apply_movement_balance_effect,
    create_single_movement,
    resolve_default_space,
    safe_hard_delete_movement,
    sanitize_movement_for_client,
)
from app.types import MovementRecord
from app.validation.schemas import (
    BatchMovementsInput,
    CreateMovementInput,
    ListMovementsQuery,
    UpdateMovementInput,
    UpsertMovementInput,
    is_safe_id,
)

_BALANCE_IMPACT_FIELDS = (
    "amount",
    "account",
    "source",
    "payment_method",
    "type",
    "status",
    "orig_currency",
    "orig_amount",
    "fx_rate",
    "date",
)


def create_movements_router() -> APIRouter:
    router = APIRouter()

    @router.get("/movements")
    async def list_movements(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        filters, parse_err = parse_query_model(request, ListMovementsQuery, rate)
        if parse_err or filters is None:
            return parse_err or store_unavailable(rate)

        eff_from = filters.from_date
        eff_to = filters.to_date
        cycle_param = filters.cycle or filters.cycle_ym
        if cycle_param and not eff_from and not eff_to:
            spaces = await store.list_spaces(auth.user_id)
            space = resolve_default_space(spaces, filters.space_id)
            cycle_day = int(space.get("cycle_start_day") or 10) if space else 10
            eff_from, eff_to = cycle_date_bounds(cycle_param, cycle_day)

        rows = await store.list_movements(
            auth.user_id,
            space_id=filters.space_id,
            ym=None if (eff_from or eff_to) else filters.ym,
            from_date=eff_from,
            to_date=eff_to,
            movement_type=filters.type,
            status=filters.status,
            external_ref=filters.external_ref,
            updated_since=filters.updated_since,
            include_deleted=bool(filters.updated_since),
            limit=filters.limit,
        )
        if filters.payment_method:
            rows = [
                m
                for m in rows
                if (m.get("payment_method") or PaymentMethod.ACCOUNT) == filters.payment_method
            ]
        if filters.category:
            target = normalize_text(filters.category)
            rows = [m for m in rows if normalize_text(m.get("category") or "") == target]
        if filters.account:
            target = normalize_text(filters.account)
            rows = [m for m in rows if normalize_text(m.get("account") or "") == target]
        if filters.q:
            needle = normalize_text(filters.q)
            rows = [
                m
                for m in rows
                if needle
                in normalize_text(
                    f"{m.get('desc') or ''} {m.get('category') or ''} "
                    f"{m.get('account') or ''} {m.get('source') or ''} {m.get('external_ref') or ''}"
                )
            ]

        clean_rows = [sanitize_movement_for_client(m) for m in rows]
        return json_response(
            {"ok": True, "count": len(clean_rows), "movements": clean_rows}, 200, rate
        )

    @router.post("/movements/batch")
    async def batch_create_movements(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        unknown_qs = set(request.query_params.keys()) - {"dry_run"}
        if unknown_qs:
            return json_response(
                {
                    "ok": False,
                    "error": f"Unknown query parameters: {', '.join(sorted(unknown_qs))}",
                },
                400,
                rate,
            )
        dry_run = request.query_params.get("dry_run", "").lower() in {"1", "true", "yes"}
        batch, parse_err = await parse_json_body(request, BatchMovementsInput, rate)
        if parse_err or batch is None:
            return parse_err or store_unavailable(rate)

        spaces = await store.list_spaces(auth.user_id)
        if not dry_run:
            for item in batch.items:
                pre_st, _, _, _, pre_err = await create_single_movement(
                    store, auth.user_id, spaces, item, dry_run=True
                )
                if pre_err:
                    return json_response({"ok": False, "error": pre_err}, pre_st, rate)

        results: list[MovementRecord] = []
        created_rows_for_rollback: list[MovementRecord] = []
        created_count = 0
        dedup_count = 0
        try:
            for item in batch.items:
                st, mv, inst_list, deduped, err_msg = await create_single_movement(
                    store, auth.user_id, spaces, item, dry_run=dry_run
                )
                if err_msg:
                    for row in reversed(created_rows_for_rollback):
                        space = resolve_default_space(spaces, row.get("space_id"))
                        if space:
                            with contextlib.suppress(Exception):
                                await apply_movement_balance_effect(
                                    store, auth.user_id, space, row, sign=-1
                                )
                        await safe_hard_delete_movement(store, auth.user_id, row["id"])
                    return json_response({"ok": False, "error": err_msg}, st, rate)
                if deduped:
                    dedup_count += 1
                    results.append(mv)
                else:
                    created_count += 1
                    batch_slice = inst_list if inst_list else [mv]
                    results.extend(batch_slice)
                    if not dry_run:
                        created_rows_for_rollback.extend(batch_slice)
        except Exception:
            for row in reversed(created_rows_for_rollback):
                space = resolve_default_space(spaces, row.get("space_id"))
                if space:
                    with contextlib.suppress(Exception):
                        await apply_movement_balance_effect(
                            store, auth.user_id, space, row, sign=-1
                        )
                await safe_hard_delete_movement(store, auth.user_id, row["id"])
            raise

        return json_response(
            {
                "ok": True,
                "dry_run": dry_run,
                "count": len(results),
                "created_count": created_count,
                "deduplicated_count": dedup_count,
                "movements": results,
            },
            200 if (dry_run or created_count == 0) else 201,
            rate,
        )

    @router.post("/movements")
    async def create_movement(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        unknown_qs = set(request.query_params.keys()) - {"dry_run"}
        if unknown_qs:
            return json_response(
                {
                    "ok": False,
                    "error": f"Unknown query parameters: {', '.join(sorted(unknown_qs))}",
                },
                400,
                rate,
            )
        dry_run = request.query_params.get("dry_run", "").lower() in {"1", "true", "yes"}
        inp, parse_err = await parse_json_body(request, CreateMovementInput, rate)
        if parse_err or inp is None:
            return parse_err or store_unavailable(rate)

        spaces = await store.list_spaces(auth.user_id)
        header_idem = request.headers.get("idempotency-key")
        mv_status, created, inst_list, deduped, mv_err = await create_single_movement(
            store, auth.user_id, spaces, inp, header_idempotency_key=header_idem, dry_run=dry_run
        )
        if mv_err:
            return json_response({"ok": False, "error": mv_err}, mv_status, rate)
        if not deduped and not dry_run:
            background_tasks.add_task(
                dispatch_webhooks,
                store,
                auth.user_id,
                WebhookEvent.MOVEMENT_CREATED,
                dict(created),
            )
        clean_created = sanitize_movement_for_client(created)
        payload: dict[str, Any] = {"ok": True, "movement": clean_created}
        if dry_run:
            payload["dry_run"] = True
            payload["persisted"] = deduped
            payload["would_create"] = not deduped
        if deduped:
            payload["idempotent"] = True
        if inst_list is not None:
            clean_inst_list = [sanitize_movement_for_client(m) for m in inst_list]
            plan = [
                {
                    "movement_id": m["id"],
                    "installment": (m.get("installments") or {}).get("index"),
                    "due_date": m.get("due_date"),
                    "amount": m.get("amount"),
                    "status": m.get("status"),
                }
                for m in clean_inst_list
            ]
            payload["movement"] = {**clean_created, "installment_plan": plan}
            payload["movements"] = clean_inst_list
            payload["installment_plan"] = plan
        else:
            payload["movement"] = {**clean_created, "installment_plan": None}
        return json_response(payload, mv_status, rate)

    @router.get("/movements/{movement_id}")
    async def get_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        mv = await store.get_movement(auth.user_id, clean_id)
        include_deleted = request.query_params.get("include_deleted", "").lower() in {"1", "true"}
        if not mv or (mv.get("deleted_at") and not include_deleted):
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        installment_plan: list[dict[str, Any]] | None = None
        inst = mv.get("installments")
        if isinstance(inst, dict) and inst.get("group_id"):
            group_id = inst["group_id"]
            all_movs = await store.list_movements(
                auth.user_id, space_id=mv.get("space_id"), limit=None
            )
            siblings = sorted(
                [
                    m
                    for m in all_movs
                    if isinstance(m.get("installments"), dict)
                    and (m.get("installments") or {}).get("group_id") == group_id
                ],
                key=lambda m: int((m.get("installments") or {}).get("index") or 0),
            )
            installment_plan = [
                {
                    "movement_id": m["id"],
                    "installment": (m.get("installments") or {}).get("index"),
                    "due_date": m.get("due_date"),
                    "amount": m.get("amount"),
                    "status": m.get("status"),
                }
                for m in siblings
            ]
        clean_mv = sanitize_movement_for_client(mv)
        return json_response(
            {
                "ok": True,
                "movement": {**clean_mv, "installment_plan": installment_plan},
                "installment_plan": installment_plan,
            },
            200,
            rate,
        )

    @router.put("/movements/{movement_id}")
    async def upsert_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        d, parse_err = await parse_json_body(request, UpsertMovementInput, rate)
        if parse_err or d is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, d.space_id)
        if not space:
            return json_response({"ok": False, "error": "Space not found."}, 404, rate)
        effective_source = (
            (d.destination or d.pocket_id or d.source)
            if d.type == MovementType.SAVING
            else d.source
        )
        mov_payload: MovementRecord = {
            "deleted_at": None,
            "id": clean_id,
            "user_id": auth.user_id,
            "space_id": d.space_id,
            "date": d.date,
            "due_date": d.due_date,
            "type": d.type,
            "desc": d.desc,
            "amount": d.amount,
            "category": d.category,
            "account": d.account,
            "payment_method": d.payment_method,
            "status": d.status,
            "goal_id": d.goal_id,
            "source": effective_source,
            "external_ref": d.external_ref,
            "orig_currency": d.orig_currency,
            "orig_amount": d.orig_amount,
            "fx_rate": d.fx_rate,
            "auto_bank": d.auto_bank,
            "auto_raw": d.auto_raw,
            "auto_reviewed": d.auto_reviewed,
        }
        before = await store.get_movement(auth.user_id, clean_id)
        if before and before.get("space_id") != d.space_id:
            return json_response(
                {"ok": False, "error": "Movement belongs to another space."}, 409, rate
            )
        if before and all(before.get(k) == value for k, value in mov_payload.items()):
            return json_response({"ok": True, "movement": before}, 200, rate)

        saved = await store.upsert_movement(mov_payload)
        if not before or before.get("deleted_at"):
            await apply_movement_balance_effect(store, auth.user_id, space, saved)
        elif any(before.get(field) != saved.get(field) for field in _BALANCE_IMPACT_FIELDS):
            await apply_movement_balance_effect(store, auth.user_id, space, before, sign=-1)
            await apply_movement_balance_effect(store, auth.user_id, space, saved)
        background_tasks.add_task(
            dispatch_webhooks,
            store,
            auth.user_id,
            WebhookEvent.MOVEMENT_UPDATED,
            dict(saved),
        )
        return json_response(
            {"ok": True, "movement": sanitize_movement_for_client(saved)}, 200, rate
        )

    @router.patch("/movements/{movement_id}")
    async def patch_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, UpdateMovementInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        before_mv = await store.get_movement(auth.user_id, clean_id)
        if not before_mv or before_mv.get("deleted_at"):
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        patch_data = parsed.model_dump(exclude_unset=True)
        effective_type = patch_data.get("type", before_mv.get("type"))
        has_dest = "destination" in patch_data or "pocket_id" in patch_data
        dest_val = patch_data.pop("destination", None)
        pocket_val = patch_data.pop("pocket_id", None)
        if has_dest and effective_type == MovementType.SAVING:
            patch_data["source"] = dest_val if dest_val is not None else pocket_val
        if (
            effective_type == MovementType.EXPENSE
            and "account" in patch_data
            and not str(patch_data.get("account") or "").strip()
        ):
            return json_response(
                {
                    "ok": False,
                    "error": "Origin is required for expenses: account cannot be empty or null.",
                },
                400,
                rate,
            )
        if "amount" in patch_data and patch_data["amount"] != before_mv.get("amount"):
            patch_data.update(orig_currency=None, orig_amount=None)
        updated = await store.update_movement(auth.user_id, clean_id, patch_data)
        if not updated:
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        if any(before_mv.get(k) != updated.get(k) for k in _BALANCE_IMPACT_FIELDS):
            spaces = await store.list_spaces(auth.user_id)
            space = resolve_default_space(spaces, before_mv.get("space_id"))
            if space:
                await apply_movement_balance_effect(store, auth.user_id, space, before_mv, sign=-1)
                await apply_movement_balance_effect(store, auth.user_id, space, updated, sign=1)
        background_tasks.add_task(
            dispatch_webhooks,
            store,
            auth.user_id,
            WebhookEvent.MOVEMENT_UPDATED,
            dict(updated),
        )
        return json_response(
            {"ok": True, "movement": sanitize_movement_for_client(updated)}, 200, rate
        )

    @router.delete("/movements/{movement_id}")
    async def delete_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        before_mv = await store.get_movement(auth.user_id, clean_id)
        deleted = await store.delete_movement(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        if before_mv and not before_mv.get("deleted_at"):
            spaces = await store.list_spaces(auth.user_id)
            space = resolve_default_space(spaces, before_mv.get("space_id"))
            if space:
                await apply_movement_balance_effect(store, auth.user_id, space, before_mv, sign=-1)
        background_tasks.add_task(
            dispatch_webhooks,
            store,
            auth.user_id,
            WebhookEvent.MOVEMENT_DELETED,
            {"id": clean_id},
        )
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
