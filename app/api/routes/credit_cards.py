from __future__ import annotations

import contextlib
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import (
    format_credit_card,
    merge_space_credit_cards,
    normalize_text,
    slugify_id,
)
from app.domain.enums import (
    ApiScope,
    CurrencyCode,
    MovementStatus,
    MovementType,
    PaymentMethod,
)
from app.security.guardrails import generate_secure_id, json_response
from app.services.fx_service import resolve_usd_cop_rate
from app.services.ledger_service import (
    adjust_or_materialize_account_balance,
    find_or_materialize_account,
    find_or_materialize_card,
    resolve_default_space,
    restore_account_snapshot,
    safe_hard_delete_movement,
    sanitize_movement_for_client,
)
from app.types import AccountRecord, CreditCardRecord, MovementRecord
from app.validation.schemas import (
    CreateCreditCardInput,
    PayCreditCardInput,
    UpdateCreditCardInput,
    is_safe_id,
)


def create_credit_cards_router() -> APIRouter:
    router = APIRouter()

    @router.get("/credit-cards")
    async def list_credit_cards(request: Request, background_tasks: BackgroundTasks) -> Response:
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
        stored = await store.list_credit_cards(auth.user_id, space["id"])
        merged = merge_space_credit_cards(space, stored)
        return json_response(
            {"ok": True, "space_id": space["id"], "credit_cards": merged}, 200, rate
        )

    @router.post("/credit-cards")
    async def create_credit_card(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateCreditCardInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing_names = list(space.get("credit_cards") or [])
        card_name = parsed.name.strip()
        already_exists = any(normalize_text(c) == normalize_text(card_name) for c in existing_names)
        if not already_exists:
            existing_names.append(card_name)
            await store.upsert_space({**space, "credit_cards": existing_names})
        resolved_rate = (
            parsed.annual_rate
            if parsed.annual_rate is not None
            else (parsed.interest_rate if parsed.interest_rate is not None else parsed.rate)
        )
        card_rec: CreditCardRecord = {
            "id": slugify_id("cc", card_name),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": card_name,
            "credit_limit": float(parsed.limit or 0),
            "statement_balance": 0.0,
            "current_balance": 0.0,
            "cut_day": parsed.cut_day,
            "due_day": parsed.due_day,
            "minimum_payment": float(parsed.minimum_payment or 0),
            "annual_rate": float(resolved_rate) if resolved_rate is not None else None,
            "currency": parsed.currency,
        }
        saved_card = await store.upsert_credit_card(card_rec)
        return json_response(
            {
                "ok": True,
                "space_id": space["id"],
                "credit_card": format_credit_card(saved_card),
                "credit_cards": existing_names,
            },
            200 if already_exists else 201,
            rate,
        )

    @router.patch("/credit-cards/{card_id}")
    async def update_credit_card(
        card_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(card_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response(
                {"ok": False, "error": "Invalid credit card identifier."}, 400, rate
            )
        parsed, parse_err = await parse_json_body(request, UpdateCreditCardInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await find_or_materialize_card(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Credit card not found."}, 404, rate)
        updated: CreditCardRecord = {**existing}
        fields_set = parsed.model_fields_set
        if parsed.limit is not None:
            updated["credit_limit"] = parsed.limit
        if parsed.statement_balance is not None:
            updated["statement_balance"] = parsed.statement_balance
        if parsed.current_balance is not None:
            updated["current_balance"] = parsed.current_balance
        if parsed.minimum_payment is not None:
            updated["minimum_payment"] = parsed.minimum_payment
        if "cut_day" in fields_set:
            updated["cut_day"] = parsed.cut_day
        if "due_day" in fields_set:
            updated["due_day"] = parsed.due_day
        if {"annual_rate", "interest_rate", "rate"} & fields_set:
            resolved_rate = (
                parsed.annual_rate
                if "annual_rate" in fields_set
                else (parsed.interest_rate if "interest_rate" in fields_set else parsed.rate)
            )
            updated["annual_rate"] = float(resolved_rate) if resolved_rate is not None else None
        if parsed.currency is not None:
            updated["currency"] = parsed.currency
        saved = await store.upsert_credit_card(updated)
        return json_response({"ok": True, "credit_card": format_credit_card(saved)}, 200, rate)

    @router.post("/credit-cards/{card_id}/payments")
    async def pay_credit_card(
        card_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(card_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response(
                {"ok": False, "error": "Invalid credit card identifier."}, 400, rate
            )
        parsed, parse_err = await parse_json_body(request, PayCreditCardInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        card = await find_or_materialize_card(store, auth.user_id, space, clean_id)
        if card is None:
            return json_response({"ok": False, "error": "Credit card not found."}, 404, rate)
        paying_acct = await find_or_materialize_account(store, auth.user_id, space, parsed.account)
        if paying_acct is None:
            return json_response(
                {"ok": False, "error": f'Paying account "{parsed.account}" not found.'},
                404,
                rate,
            )

        stored_cards = await store.list_credit_cards(auth.user_id, space["id"])
        card_existed_in_db = any(c["id"] == card["id"] for c in stored_cards)
        prev_card: CreditCardRecord | None = dict(card) if card_existed_in_db else None  # type: ignore[assignment]

        pay_date = parsed.date or today_iso()
        is_usd = parsed.currency == CurrencyCode.USD
        usd_card = (card.get("currency") or CurrencyCode.COP).upper() == CurrencyCode.USD
        fx_rate_val = (
            await resolve_usd_cop_rate(store, auth.user_id, pay_date) if is_usd or usd_card else 1.0
        )
        amount_cop = round(parsed.amount * fx_rate_val) if is_usd else round(parsed.amount)
        card_amount = (
            (parsed.amount if is_usd else round(amount_cop / fx_rate_val, 2))
            if usd_card
            else amount_cop
        )
        prev_current = float(card.get("current_balance", 0))
        prev_statement = float(card.get("statement_balance", 0))
        applied_current = round(min(prev_current, card_amount), 2)
        applied_statement = round(min(prev_statement, card_amount), 2)
        new_current = round(max(0.0, prev_current - applied_current), 2)
        new_statement = round(max(0.0, prev_statement - applied_statement), 2)

        # Accounting rule: credit card payment reduces debt and is NOT a new expense.
        # Persist the movement record FIRST so a failed insert never mutates balances.
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": pay_date,
            "type": MovementType.CARD_PAYMENT,
            "desc": f"Pago tarjeta {card['name']}",
            "amount": amount_cop,
            "category": None,
            "account": paying_acct["name"],
            "payment_method": PaymentMethod.ACCOUNT,
            "status": MovementStatus.PAID,
            "source": card["name"],
            "installments": {
                "_gv_card_delta": {
                    "current": applied_current,
                    "statement": applied_statement,
                }
            },
            "orig_currency": CurrencyCode.USD if is_usd else None,
            "orig_amount": parsed.amount if is_usd else None,
            "fx_rate": fx_rate_val if is_usd else None,
        }
        created_mv = await store.create_movement(mv)
        saved_card: CreditCardRecord | None = None
        prev_acct: AccountRecord | None = None
        saved_acct: AccountRecord | None = None
        try:
            saved_card = await store.upsert_credit_card(
                {**card, "current_balance": new_current, "statement_balance": new_statement}
            )
            prev_acct, saved_acct = await adjust_or_materialize_account_balance(
                store,
                auth.user_id,
                space,
                paying_acct["name"],
                -amount_cop,
                pay_date,
                delta_usd=-parsed.amount if is_usd else None,
                fx_rate=fx_rate_val if usd_card else None,
            )
        except Exception:
            if saved_acct is not None:
                await restore_account_snapshot(store, auth.user_id, prev_acct, saved_acct["id"])
            if saved_card is not None:
                with contextlib.suppress(Exception):
                    if prev_card is not None:
                        await store.upsert_credit_card(prev_card)
                    else:
                        await store.delete_credit_card_record(auth.user_id, saved_card["id"])
            await safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {
                "ok": True,
                "credit_card": format_credit_card(saved_card),
                "movement": sanitize_movement_for_client(created_mv),
            },
            201,
            rate,
        )

    @router.delete("/credit-cards/{card_name}")
    async def delete_credit_card(
        card_name: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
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
        target = normalize_text(clean_name)
        matched_names = [
            c for c in existing if normalize_text(c) == target or slugify_id("cc", c) == clean_name
        ]
        remaining = [c for c in existing if c not in matched_names]
        if len(remaining) == len(existing):
            return json_response({"ok": False, "error": "Credit card not found."}, 404, rate)
        await store.upsert_space({**space, "credit_cards": remaining})
        for matched_name in matched_names:
            await store.delete_credit_card_record(auth.user_id, slugify_id("cc", matched_name))
        await store.delete_credit_card_record(auth.user_id, clean_name)
        return json_response(
            {"ok": True, "space_id": space["id"], "credit_cards": remaining}, 200, rate
        )

    return router
