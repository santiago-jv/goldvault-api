from __future__ import annotations

from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import (
    format_account,
    merge_space_accounts,
    normalize_text,
    slugify_id,
)
from app.domain.enums import ApiScope, MovementStatus, MovementType, PaymentMethod
from app.security.guardrails import generate_secure_id, json_response
from app.services.ledger_service import (
    find_or_materialize_account,
    resolve_default_space,
    safe_hard_delete_movement,
    sanitize_movement_for_client,
)
from app.types import AccountRecord, MovementRecord
from app.validation.schemas import (
    AccountAdjustmentInput,
    CreateAccountInput,
    UpdateAccountInput,
    is_safe_id,
)


def create_accounts_router() -> APIRouter:
    router = APIRouter()

    @router.get("/accounts")
    async def list_accounts(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        stored = await store.list_accounts(auth.user_id, space["id"])
        merged = merge_space_accounts(space, stored, auth.user_id)
        return json_response({"ok": True, "space_id": space["id"], "accounts": merged}, 200, rate)

    @router.post("/accounts")
    async def create_account(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateAccountInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        acct_name = parsed.name.strip()
        existing_names = list(space.get("accounts") or [])
        already_exists = any(normalize_text(a) == normalize_text(acct_name) for a in existing_names)
        if not already_exists:
            existing_names.append(acct_name)
            await store.upsert_space({**space, "accounts": existing_names})

        resolved_rate = parsed.annual_rate if parsed.annual_rate is not None else parsed.yield_rate
        acct_rec: AccountRecord = {
            "id": slugify_id("acc", acct_name),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": acct_name,
            "type": parsed.type,
            "currency": parsed.currency,
            "balance": round(parsed.balance, 2),
            "annual_rate": float(resolved_rate) if resolved_rate is not None else None,
            "excluded": bool(parsed.excluded),
            "notes": parsed.notes.strip()
            if isinstance(parsed.notes, str) and parsed.notes.strip()
            else None,
            "earmarked_loan_id": (parsed.earmarked_loan_id or "").strip() or None,
            "balance_as_of": parsed.balance_as_of or today_iso(),
        }
        saved = await store.upsert_account(acct_rec)
        return json_response(
            {"ok": True, "space_id": space["id"], "account": format_account(saved)},
            200 if already_exists else 201,
            rate,
        )

    @router.patch("/accounts/{account_id}")
    async def update_account(
        account_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(account_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response({"ok": False, "error": "Invalid account identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, UpdateAccountInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await find_or_materialize_account(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Account not found."}, 404, rate)
        fields_set = parsed.model_fields_set
        updated: AccountRecord = {**existing}
        balance_delta = 0.0
        adj_date = parsed.balance_as_of or today_iso()
        if "balance" in fields_set and parsed.balance is not None:
            new_bal = round(parsed.balance, 2)
            balance_delta = round(new_bal - float(existing.get("balance", 0)), 2)
            updated["balance"] = new_bal
            updated["balance_as_of"] = adj_date
        elif "balance_as_of" in fields_set and parsed.balance_as_of is not None:
            updated["balance_as_of"] = parsed.balance_as_of
        if "currency" in fields_set and parsed.currency is not None:
            updated["currency"] = parsed.currency
        if "type" in fields_set and parsed.type is not None:
            updated["type"] = parsed.type
        if {"annual_rate", "yield_rate"} & fields_set:
            resolved_rate = parsed.annual_rate if "annual_rate" in fields_set else parsed.yield_rate
            updated["annual_rate"] = float(resolved_rate) if resolved_rate is not None else None
        if "excluded" in fields_set and parsed.excluded is not None:
            updated["excluded"] = bool(parsed.excluded)
        if "notes" in fields_set:
            updated["notes"] = (
                parsed.notes.strip()
                if isinstance(parsed.notes, str) and parsed.notes.strip()
                else None
            )
        if "earmarked_loan_id" in fields_set:
            updated["earmarked_loan_id"] = (parsed.earmarked_loan_id or "").strip() or None
        if "name" in fields_set and parsed.name is not None:
            new_name = parsed.name.strip()
            old_name = existing["name"]
            updated["name"] = new_name
            if normalize_text(new_name) != normalize_text(old_name):
                acct_names = list(space.get("accounts") or [])
                replaced = False
                for idx, item_name in enumerate(acct_names):
                    if normalize_text(item_name) == normalize_text(old_name):
                        acct_names[idx] = new_name
                        replaced = True
                if not replaced:
                    acct_names.append(new_name)
                await store.upsert_space({**space, "accounts": acct_names})
        created_adj: MovementRecord | None = None
        if balance_delta != 0.0 and parsed.record_adjustment:
            acct_ccy = str(updated.get("currency") or "COP").upper()
            exact_abs = round(abs(balance_delta), 2)
            adj_mv: MovementRecord = {
                "id": generate_secure_id("mv"),
                "user_id": auth.user_id,
                "space_id": space["id"],
                "date": adj_date,
                "type": MovementType.ADJUSTMENT,
                "desc": (parsed.reason or "Ajuste manual de saldo").strip(),
                "amount": round(exact_abs),
                "orig_currency": acct_ccy,
                "orig_amount": exact_abs,
                "category": None,
                "account": updated["name"],
                "payment_method": PaymentMethod.ACCOUNT,
                "status": MovementStatus.PAID,
                "source": MovementType.ADJUSTMENT,
                "installments": {"_gv_adj_delta": balance_delta},
            }
            created_adj = await store.create_movement(adj_mv)
        try:
            saved = await store.upsert_account(updated)
        except Exception:
            if created_adj is not None:
                await safe_hard_delete_movement(store, auth.user_id, created_adj["id"])
            raise
        resp_body: dict[str, object] = {"ok": True, "account": format_account(saved)}
        if created_adj is not None:
            resp_body["adjustment_movement"] = sanitize_movement_for_client(created_adj)
        return json_response(resp_body, 200, rate)

    @router.delete("/accounts/{account_id}")
    async def delete_account(
        account_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(account_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response({"ok": False, "error": "Invalid account identifier."}, 400, rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, raw_space)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await find_or_materialize_account(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Account not found."}, 404, rate)
        target_norm = normalize_text(existing["name"])
        remaining = [
            n
            for n in (space.get("accounts") or [])
            if normalize_text(n) != target_norm and slugify_id("acc", n) != existing["id"]
        ]
        if len(remaining) != len(space.get("accounts") or []):
            await store.upsert_space({**space, "accounts": remaining})
        await store.delete_account_record(auth.user_id, existing["id"])
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "deleted_id": existing["id"],
                "accounts": remaining,
            },
            200,
            rate,
        )

    @router.post("/accounts/{account_id}/adjustments")
    async def adjust_account(
        account_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(account_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response({"ok": False, "error": "Invalid account identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, AccountAdjustmentInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await find_or_materialize_account(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Account not found."}, 404, rate)
        adj_date = parsed.date or today_iso()
        acct_ccy = str(existing.get("currency") or "COP").upper()
        signed_delta = round(parsed.amount, 2)
        exact_abs = round(abs(signed_delta), 2)
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": adj_date,
            "type": MovementType.ADJUSTMENT,
            "desc": parsed.reason,
            "amount": round(exact_abs),
            "orig_currency": acct_ccy,
            "orig_amount": exact_abs,
            "category": None,
            "account": existing["name"],
            "payment_method": PaymentMethod.ACCOUNT,
            "status": MovementStatus.PAID,
            "source": MovementType.ADJUSTMENT,
            "installments": {"_gv_adj_delta": signed_delta},
        }
        created_mv = await store.create_movement(mv)
        new_balance = round(float(existing.get("balance", 0)) + parsed.amount, 2)
        try:
            saved_acct = await store.upsert_account(
                {**existing, "balance": new_balance, "balance_as_of": adj_date}
            )
        except Exception:
            await safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {
                "ok": True,
                "account": format_account(saved_acct),
                "movement": sanitize_movement_for_client(created_mv),
            },
            201,
            rate,
        )

    return router
