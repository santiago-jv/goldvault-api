from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import format_account, normalize_text
from app.domain.enums import (
    DEFAULT_USD_COP_RATE,
    ApiScope,
    CurrencyCode,
    MovementStatus,
    MovementType,
    PaymentMethod,
)
from app.security.guardrails import generate_secure_id, json_response
from app.services.fx_service import fetch_live_fx_rate
from app.services.ledger_service import (
    adjust_or_materialize_account_balance,
    find_or_materialize_account,
    resolve_default_space,
    restore_account_snapshot,
    safe_hard_delete_movement,
    sanitize_movement_for_client,
)
from app.types import AccountRecord, MovementRecord
from app.validation.schemas import CreateTransferInput, is_safe_id


def create_transfers_router() -> APIRouter:
    router = APIRouter()

    @router.get("/transfers")
    async def list_transfers(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        from_date = request.query_params.get("from")
        to_date = request.query_params.get("to")
        raw_limit = request.query_params.get("limit")
        limit = int(raw_limit) if raw_limit and raw_limit.isdigit() else 100
        limit = max(1, min(limit, 500))

        rows = await store.list_movements(
            auth.user_id,
            space_id=raw_space,
            from_date=from_date,
            to_date=to_date,
            movement_type=MovementType.TRANSFER,
            limit=limit,
        )
        transfers = []
        for m in rows:
            clean = sanitize_movement_for_client(m)
            transfers.append(
                {
                    "id": clean["id"],
                    "space_id": clean.get("space_id"),
                    "date": clean.get("date"),
                    "from_account": clean.get("account"),
                    "to_account": clean.get("source"),
                    "amount": clean.get("orig_amount")
                    if clean.get("orig_amount") is not None
                    else clean.get("amount"),
                    "currency": clean.get("orig_currency") or CurrencyCode.COP,
                    "amount_cop": clean.get("amount"),
                    "fx_rate": clean.get("fx_rate"),
                    "note": clean.get("desc"),
                    "status": clean.get("status"),
                }
            )
        return json_response(
            {"ok": True, "count": len(transfers), "transfers": transfers}, 200, rate
        )

    @router.post("/transfers")
    async def create_transfer(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateTransferInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        if normalize_text(parsed.from_account) == normalize_text(parsed.to_account):
            return json_response(
                {"ok": False, "error": "from_account and to_account must be different."}, 400, rate
            )
        header_idem = request.headers.get("idempotency-key")
        idem_key = (header_idem or parsed.idempotency_key or "").strip() or None
        ext_ref = (parsed.external_ref or "").strip() or None
        if idem_key or ext_ref:
            existing_mv = await store.find_movement_by_idempotency(
                auth.user_id, idempotency_key=idem_key, external_ref=ext_ref
            )
            if existing_mv is not None:
                return json_response(
                    {
                        "ok": True,
                        "idempotent": True,
                        "movement": existing_mv,
                        "from_account": existing_mv.get("account"),
                        "to_account": existing_mv.get("source"),
                    },
                    200,
                    rate,
                )

        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        from_target = await find_or_materialize_account(
            store, auth.user_id, space, parsed.from_account
        )
        if from_target is None:
            return json_response(
                {"ok": False, "error": f'Origin account "{parsed.from_account}" not found.'},
                404,
                rate,
            )
        to_target = await find_or_materialize_account(store, auth.user_id, space, parsed.to_account)
        if to_target is None:
            return json_response(
                {"ok": False, "error": f'Destination account "{parsed.to_account}" not found.'},
                404,
                rate,
            )

        tx_date = parsed.date or today_iso()
        is_usd = parsed.currency == CurrencyCode.USD
        fx_val = DEFAULT_USD_COP_RATE
        if is_usd:
            stored_fx = await store.get_fx_rate(
                auth.user_id, tx_date, CurrencyCode.USD, CurrencyCode.COP
            )
            if stored_fx:
                fx_val = float(stored_fx["rate"])
            else:
                fx_val, _ = await fetch_live_fx_rate(CurrencyCode.USD, CurrencyCode.COP)
        amount_cop = round(parsed.amount * fx_val) if is_usd else round(parsed.amount)

        # Accounting rule: internal transfer is neither income nor expense.
        # Persist the movement record FIRST so a failed insert never leaves partial debits.
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": tx_date,
            "type": MovementType.TRANSFER,
            "desc": parsed.note or f"Transferencia {from_target['name']} → {to_target['name']}",
            "amount": amount_cop,
            "category": None,
            "account": from_target["name"],
            "payment_method": PaymentMethod.ACCOUNT,
            "status": MovementStatus.PAID,
            "source": to_target["name"],
            "external_ref": ext_ref,
            "idempotency_key": idem_key,
            "orig_currency": CurrencyCode.USD if is_usd else None,
            "orig_amount": parsed.amount if is_usd else None,
            "fx_rate": fx_val if is_usd else None,
        }
        created_mv = await store.create_movement(mv)
        prev_from: AccountRecord | None = None
        from_acct: AccountRecord | None = None
        prev_to: AccountRecord | None = None
        to_acct: AccountRecord | None = None
        try:
            prev_from, from_acct = await adjust_or_materialize_account_balance(
                store,
                auth.user_id,
                space,
                from_target["name"],
                -amount_cop,
                tx_date,
                delta_usd=(-parsed.amount if is_usd else None),
                fx_rate=fx_val if is_usd else None,
            )
            prev_to, to_acct = await adjust_or_materialize_account_balance(
                store,
                auth.user_id,
                space,
                to_target["name"],
                amount_cop,
                tx_date,
                delta_usd=(parsed.amount if is_usd else None),
                fx_rate=fx_val if is_usd else None,
            )
        except Exception:
            if to_acct is not None:
                await restore_account_snapshot(store, auth.user_id, prev_to, to_acct["id"])
            if from_acct is not None:
                await restore_account_snapshot(store, auth.user_id, prev_from, from_acct["id"])
            await safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {
                "ok": True,
                "movement": created_mv,
                "from_account": format_account(from_acct) if from_acct else from_target["name"],
                "to_account": format_account(to_acct) if to_acct else to_target["name"],
            },
            201,
            rate,
        )

    return router
