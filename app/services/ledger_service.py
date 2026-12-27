from __future__ import annotations

import contextlib
import re

from app.api.finance_helpers import add_months_ym, normalize_text, slugify_id
from app.domain.enums import (
    DEFAULT_CATEGORY_NAME,
    DEFAULT_FALLBACK_CREDIT_CARD,
    DEFAULT_INCOME_SOURCE,
    DEFAULT_USD_COP_RATE,
    SAVINGS_ACCOUNT_TYPES,
    AccountType,
    CurrencyCode,
    MovementStatus,
    MovementType,
    PaymentMethod,
)
from app.security.guardrails import generate_secure_id
from app.services.fx_service import fetch_live_fx_rate, resolve_usd_cop_rate
from app.types import (
    AccountRecord,
    AccountStore,
    CreditCardRecord,
    CreditCardStore,
    GoldVaultStore,
    MovementRecord,
    MovementStore,
    SpaceRecord,
)
from app.validation.schemas import CreateMovementInput, current_iso_date

_CARD_DELTA_KEY = "_gv_card_delta"
_ADJ_DELTA_KEY = "_gv_adj_delta"


def sanitize_movement_for_client(mv: MovementRecord) -> MovementRecord:
    """Strips internal ledger bookkeeping keys and preserves decimal centavos on adjustments."""
    out: MovementRecord = {**mv}
    inst = out.get("installments")
    adj_delta: float | None = None
    if isinstance(inst, dict):
        if _ADJ_DELTA_KEY in inst:
            with contextlib.suppress(TypeError, ValueError):
                adj_delta = round(float(inst[_ADJ_DELTA_KEY]), 2)
        if _CARD_DELTA_KEY in inst or _ADJ_DELTA_KEY in inst:
            cleaned = {k: v for k, v in inst.items() if k not in {_CARD_DELTA_KEY, _ADJ_DELTA_KEY}}
            out["installments"] = cleaned or None
    orig_amt = out.get("orig_amount")
    if out.get("type") == MovementType.ADJUSTMENT:
        if adj_delta is not None:
            out["amount"] = round(abs(adj_delta), 2)  # type: ignore[typeddict-item]
            out["signed_amount"] = adj_delta  # type: ignore[typeddict-unknown-key]
        elif orig_amt is not None:
            exact = round(float(orig_amt), 2)
            out["amount"] = exact  # type: ignore[typeddict-item]
    elif out.get("type") == MovementType.SAVING and out.get("source"):
        out["destination"] = out["source"]  # type: ignore[typeddict-unknown-key]
    return out


def _is_cuota_earmarked_account(acct: AccountRecord) -> bool:
    ref = str(acct.get("earmarked_loan_id") or "").strip()
    if ref and normalize_text(ref) not in {"none", "__none__"}:
        return True
    tokens = re.split(r"[^a-z0-9]+", normalize_text(str(acct.get("name") or "")))
    return "cuota" in tokens


def resolve_default_space(
    spaces: list[SpaceRecord], requested_space_id: str | None = None
) -> SpaceRecord | None:
    if not spaces:
        return None
    if requested_space_id:
        for sp in spaces:
            if sp.get("id") == requested_space_id:
                return sp
        return None
    return spaces[0]


async def find_or_materialize_account(
    store: AccountStore,
    user_id: str,
    space: SpaceRecord,
    account_id_or_name: str,
) -> AccountRecord | None:
    stored = await store.list_accounts(user_id, space["id"])
    target = normalize_text(account_id_or_name)
    for rec in stored:
        if rec["id"] == account_id_or_name or normalize_text(rec["name"]) == target:
            return rec
    for name in space.get("accounts") or []:
        gen_id = slugify_id("acc", name)
        if gen_id == account_id_or_name or normalize_text(name) == target:
            return {
                "id": gen_id,
                "user_id": user_id,
                "space_id": space["id"],
                "name": name,
                "type": AccountType.BANK,
                "currency": CurrencyCode.COP,
                "balance": 0.0,
                "balance_as_of": None,
            }
    return None


async def find_or_materialize_card(
    store: CreditCardStore,
    user_id: str,
    space: SpaceRecord,
    card_id_or_name: str,
) -> CreditCardRecord | None:
    stored = await store.list_credit_cards(user_id, space["id"])
    target = normalize_text(card_id_or_name)
    for rec in stored:
        if rec["id"] == card_id_or_name or normalize_text(rec["name"]) == target:
            return rec
    for name in space.get("credit_cards") or []:
        gen_id = slugify_id("cc", name)
        if gen_id == card_id_or_name or normalize_text(name) == target:
            return {
                "id": gen_id,
                "user_id": user_id,
                "space_id": space["id"],
                "name": name,
                "credit_limit": 0.0,
                "statement_balance": 0.0,
                "current_balance": 0.0,
                "cut_day": None,
                "due_day": None,
                "minimum_payment": 0.0,
                "annual_rate": None,
                "currency": CurrencyCode.COP,
            }
    return None


async def adjust_or_materialize_account_balance(
    store: GoldVaultStore,
    user_id: str,
    space: SpaceRecord,
    account_id_or_name: str,
    delta_cop: float,
    as_of: str,
    *,
    delta_usd: float | None = None,
    fx_rate: float | None = None,
) -> tuple[AccountRecord | None, AccountRecord | None]:
    """
    Adjusts balance for a tracked or space-listed account.
    Returns (previous_snapshot_or_none, updated_record_or_none).
    When previous_snapshot_or_none is None and updated_record_or_none is not None,
    the account was newly materialized in DB (so rollback should delete it).
    """
    stored = await store.list_accounts(user_id, space["id"])
    target = normalize_text(account_id_or_name)
    existed_in_db = True
    match = next(
        (a for a in stored if a["id"] == account_id_or_name or normalize_text(a["name"]) == target),
        None,
    )
    if match is None:
        match = await find_or_materialize_account(store, user_id, space, account_id_or_name)
        existed_in_db = False
    if match is None:
        return None, None
    prev_snapshot: AccountRecord | None = dict(match) if existed_in_db else None  # type: ignore[assignment]
    acct_ccy = (match.get("currency") or CurrencyCode.COP).upper()
    if acct_ccy == CurrencyCode.USD:
        if delta_usd is not None:
            effective_delta = float(delta_usd)
        else:
            rate = (
                float(fx_rate)
                if fx_rate is not None and fx_rate > 0
                else await resolve_usd_cop_rate(store, user_id, as_of)
            )
            effective_delta = round(delta_cop / rate, 2)
    else:
        effective_delta = delta_cop
    updated: AccountRecord = {
        **match,
        "balance": round(float(match.get("balance", 0)) + effective_delta, 2),
        "balance_as_of": as_of,
    }
    saved = await store.upsert_account(updated)
    return prev_snapshot, saved


async def restore_account_snapshot(
    store: AccountStore,
    user_id: str,
    prev_snapshot: AccountRecord | None,
    created_account_id: str | None,
) -> None:
    with contextlib.suppress(Exception):
        if prev_snapshot is not None:
            await store.upsert_account(prev_snapshot)
        elif created_account_id is not None:
            await store.delete_account_record(user_id, created_account_id)


async def safe_hard_delete_movement(store: MovementStore, user_id: str, movement_id: str) -> None:
    with contextlib.suppress(Exception):
        await store.hard_delete_movement(user_id, movement_id)


async def _convert_amount_for_currency(
    store: GoldVaultStore,
    user_id: str,
    mov_date: str,
    amount_cop: float,
    target_ccy: str,
    orig_ccy: str,
    orig_amt: float | None,
    fx_val: float | None,
) -> float:
    if orig_amt is not None and orig_ccy == target_ccy:
        return float(orig_amt)
    if target_ccy == CurrencyCode.USD:
        rate = (
            float(fx_val)
            if fx_val is not None and fx_val > 0
            else await resolve_usd_cop_rate(store, user_id, mov_date)
        )
        return round(amount_cop / rate, 2)
    return amount_cop


async def apply_movement_balance_effect(
    store: GoldVaultStore,
    user_id: str,
    space: SpaceRecord,
    mv: MovementRecord,
    *,
    sign: int = 1,
) -> None:
    """
    Applies (+1) or reverses (-1) a movement's balance effect on tracked accounts or credit cards.
    Strictly ignores non-paid movements (pending/planned/cancelled) and respects account currency.
    """
    if mv.get("status") != MovementStatus.PAID:
        return
    mtype = mv.get("type")
    account_name = mv.get("account")
    if not account_name:
        return
    mov_date = str(mv.get("date") or current_iso_date())
    pm = mv.get("payment_method") or PaymentMethod.ACCOUNT
    orig_ccy = (mv.get("orig_currency") or "").upper()
    orig_amt = mv.get("orig_amount")
    fx_val = mv.get("fx_rate")
    amount_cop = float(mv.get("amount", 0))

    if pm == PaymentMethod.CREDIT_CARD and mtype == MovementType.EXPENSE:
        card = await find_or_materialize_card(store, user_id, space, account_name)
        if card is not None:
            card_ccy = (card.get("currency") or CurrencyCode.COP).upper()
            effective_amt = await _convert_amount_for_currency(
                store, user_id, mov_date, amount_cop, card_ccy, orig_ccy, orig_amt, fx_val
            )
            delta = sign * effective_amt
            await store.upsert_credit_card(
                {
                    **card,
                    "current_balance": round(
                        max(0.0, float(card.get("current_balance", 0)) + delta), 2
                    ),
                }
            )
        return

    if mtype == MovementType.CARD_PAYMENT:
        raw_src = (mv.get("source") or "").strip()
        card_ref = raw_src or (account_name if pm == PaymentMethod.CREDIT_CARD else "")
        card = await find_or_materialize_card(store, user_id, space, card_ref) if card_ref else None
        if card is not None:
            card_ccy = (card.get("currency") or CurrencyCode.COP).upper()
            card_amt = await _convert_amount_for_currency(
                store, user_id, mov_date, amount_cop, card_ccy, orig_ccy, orig_amt, fx_val
            )
            prev_current = float(card.get("current_balance", 0))
            prev_statement = float(card.get("statement_balance", 0))
            if sign > 0:
                applied_current = round(min(prev_current, card_amt), 2)
                applied_statement = round(min(prev_statement, card_amt), 2)
                new_current = round(max(0.0, prev_current - applied_current), 2)
                new_statement = round(max(0.0, prev_statement - applied_statement), 2)
                await store.upsert_credit_card(
                    {
                        **card,
                        "current_balance": new_current,
                        "statement_balance": new_statement,
                    }
                )
                mv_id = mv.get("id")
                if mv_id:
                    existing_inst = mv.get("installments")
                    inst_meta = dict(existing_inst) if isinstance(existing_inst, dict) else {}
                    inst_meta[_CARD_DELTA_KEY] = {
                        "current": applied_current,
                        "statement": applied_statement,
                    }
                    with contextlib.suppress(Exception):
                        await store.update_movement(user_id, mv_id, {"installments": inst_meta})
            else:
                existing_inst = mv.get("installments")
                delta_meta = (
                    existing_inst.get(_CARD_DELTA_KEY) if isinstance(existing_inst, dict) else None
                )
                if isinstance(delta_meta, dict):
                    revert_current = float(delta_meta.get("current", 0.0))
                    revert_statement = float(delta_meta.get("statement", 0.0))
                else:
                    revert_current = card_amt
                    revert_statement = card_amt
                await store.upsert_credit_card(
                    {
                        **card,
                        "current_balance": round(max(0.0, prev_current + revert_current), 2),
                        "statement_balance": round(max(0.0, prev_statement + revert_statement), 2),
                    }
                )
        if pm == PaymentMethod.ACCOUNT and (
            not card_ref or normalize_text(account_name) != normalize_text(card_ref)
        ):
            delta_usd = (
                -sign * float(orig_amt)
                if orig_amt is not None and orig_ccy == CurrencyCode.USD
                else None
            )
            await adjust_or_materialize_account_balance(
                store,
                user_id,
                space,
                account_name,
                -sign * amount_cop,
                mov_date,
                delta_usd=delta_usd,
                fx_rate=fx_val,
            )
        return

    if mtype == MovementType.TRANSFER:
        is_usd_tx = orig_amt is not None and orig_ccy == CurrencyCode.USD
        prev_from, saved_from = await adjust_or_materialize_account_balance(
            store,
            user_id,
            space,
            account_name,
            -sign * amount_cop,
            mov_date,
            delta_usd=(-sign * float(orig_amt) if is_usd_tx and orig_amt is not None else None),
            fx_rate=fx_val,
        )
        dest_name = (mv.get("source") or "").strip()
        if dest_name and normalize_text(dest_name) != normalize_text(account_name):
            try:
                await adjust_or_materialize_account_balance(
                    store,
                    user_id,
                    space,
                    dest_name,
                    sign * amount_cop,
                    mov_date,
                    delta_usd=(
                        sign * float(orig_amt) if is_usd_tx and orig_amt is not None else None
                    ),
                    fx_rate=fx_val,
                )
            except Exception:
                await restore_account_snapshot(
                    store, user_id, prev_from, saved_from["id"] if saved_from else None
                )
                raise
        return

    if mtype == MovementType.ADJUSTMENT:
        stored = await store.list_accounts(user_id, space["id"])
        target = normalize_text(account_name)
        match = next((a for a in stored if normalize_text(a["name"]) == target), None)
        if match is None:
            return
        inst = mv.get("installments")
        signed_delta: float | None = None
        if isinstance(inst, dict) and _ADJ_DELTA_KEY in inst:
            with contextlib.suppress(TypeError, ValueError):
                signed_delta = float(inst[_ADJ_DELTA_KEY])
        if signed_delta is None:
            signed_delta = float(orig_amt) if orig_amt is not None else amount_cop
        delta = round(sign * signed_delta, 2)
        await store.upsert_account(
            {
                **match,
                "balance": round(float(match.get("balance", 0)) + delta, 2),
                "balance_as_of": mov_date,
            }
        )
        return

    if pm == PaymentMethod.ACCOUNT and mtype == MovementType.SAVING:
        stored = await store.list_accounts(user_id, space["id"])
        origin_match = next(
            (a for a in stored if normalize_text(a["name"]) == normalize_text(account_name)),
            None,
        )
        prev_from_sav: AccountRecord | None = None
        saved_from_sav: AccountRecord | None = None
        if origin_match is not None:
            acct_ccy = (origin_match.get("currency") or CurrencyCode.COP).upper()
            effective_amt = await _convert_amount_for_currency(
                store, user_id, mov_date, amount_cop, acct_ccy, orig_ccy, orig_amt, fx_val
            )
            prev_from_sav = dict(origin_match)  # type: ignore[assignment]
            saved_from_sav = await store.upsert_account(
                {
                    **origin_match,
                    "balance": round(
                        float(origin_match.get("balance", 0)) - sign * effective_amt, 2
                    ),
                    "balance_as_of": mov_date,
                }
            )
        dest_name = (mv.get("source") or "").strip()
        if dest_name and normalize_text(dest_name) != normalize_text(account_name):
            is_usd_tx = orig_amt is not None and orig_ccy == CurrencyCode.USD
            try:
                await adjust_or_materialize_account_balance(
                    store,
                    user_id,
                    space,
                    dest_name,
                    sign * amount_cop,
                    mov_date,
                    delta_usd=(
                        sign * float(orig_amt) if is_usd_tx and orig_amt is not None else None
                    ),
                    fx_rate=fx_val,
                )
            except Exception:
                if saved_from_sav is not None:
                    await restore_account_snapshot(
                        store, user_id, prev_from_sav, saved_from_sav["id"]
                    )
                raise
        return

    if pm == PaymentMethod.ACCOUNT and mtype in {MovementType.INCOME, MovementType.EXPENSE}:
        stored = await store.list_accounts(user_id, space["id"])
        target = normalize_text(account_name)
        match = next((a for a in stored if normalize_text(a["name"]) == target), None)
        if match is None:
            return
        acct_ccy = (match.get("currency") or CurrencyCode.COP).upper()
        effective_amt = await _convert_amount_for_currency(
            store, user_id, mov_date, amount_cop, acct_ccy, orig_ccy, orig_amt, fx_val
        )
        direction = 1 if mtype == MovementType.INCOME else -1
        delta = sign * direction * effective_amt
        await store.upsert_account(
            {
                **match,
                "balance": round(float(match.get("balance", 0)) + delta, 2),
                "balance_as_of": mov_date,
            }
        )


async def create_single_movement(
    store: GoldVaultStore,
    user_id: str,
    spaces: list[SpaceRecord],
    inp: CreateMovementInput,
    header_idempotency_key: str | None = None,
    dry_run: bool = False,
) -> tuple[int, MovementRecord, list[MovementRecord] | None, bool, str | None]:
    """
    Core movement creation with strict idempotency, USD FX conversion, credit card
    installments splitting, and automatic atomic balance tracking.
    Returns (http_status, primary_movement, all_installments_or_none, was_deduplicated, error_msg).
    """
    idem_key = (header_idempotency_key or inp.idempotency_key or "").strip() or None
    ext_ref = (inp.external_ref or "").strip() or None

    if idem_key or ext_ref:
        existing = await store.find_movement_by_idempotency(
            user_id, idempotency_key=idem_key, external_ref=ext_ref
        )
        if existing is not None:
            return 200, existing, None, True, None

    space = resolve_default_space(spaces, inp.space_id)
    if not space:
        return 404, {}, None, False, "Space not found for this user."

    mov_date = inp.date or current_iso_date()
    is_usd = inp.currency == CurrencyCode.USD
    resolved_fx = inp.fx_rate
    if is_usd and resolved_fx is None:
        stored_fx = await store.get_fx_rate(user_id, mov_date, CurrencyCode.USD, CurrencyCode.COP)
        if stored_fx is not None:
            resolved_fx = float(stored_fx["rate"])
        else:
            resolved_fx, _ = await fetch_live_fx_rate(CurrencyCode.USD, CurrencyCode.COP)

    amount_cop = (
        round(inp.amount * (resolved_fx or DEFAULT_USD_COP_RATE)) if is_usd else round(inp.amount)
    )

    has_card_shorthand = bool(inp.credit_card and inp.credit_card.strip())
    resolved_method: PaymentMethod = (
        PaymentMethod.ACCOUNT
        if inp.type == MovementType.INCOME
        else (PaymentMethod.CREDIT_CARD if has_card_shorthand else inp.payment_method)
    )
    space_cards = space.get("credit_cards") or []
    space_sources = space.get("sources") or []
    resolved_account: str | None
    resolved_source: str | None

    if inp.type == MovementType.CARD_PAYMENT:
        # Support all 4 card_payment payload variants without auto-creating fake cards.
        raw_acct = (inp.account or "").strip()
        raw_card = (inp.credit_card or "").strip()
        raw_src = (inp.source or "").strip()
        card_ref = raw_card or raw_src or raw_acct
        if not card_ref:
            return 400, {}, None, False, "Credit card is required for card_payment movements."
        card_obj = await find_or_materialize_card(store, user_id, space, card_ref)
        if card_obj is None:
            return 404, {}, None, False, f'Credit card "{card_ref}" not found in this space.'
        paying_acct_name: str | None = None
        if raw_acct and normalize_text(raw_acct) != normalize_text(card_obj["name"]):
            acct_obj = await find_or_materialize_account(store, user_id, space, raw_acct)
            if acct_obj is None:
                return 404, {}, None, False, f'Paying account "{raw_acct}" not found in this space.'
            paying_acct_name = acct_obj["name"]
        if paying_acct_name is not None:
            resolved_method = PaymentMethod.ACCOUNT
            resolved_account = paying_acct_name
        else:
            resolved_method = PaymentMethod.CREDIT_CARD
            resolved_account = card_obj["name"]
        resolved_source = card_obj["name"]
    elif inp.type == MovementType.TRANSFER:
        raw_from = (inp.account or "").strip()
        if not raw_from:
            return 400, {}, None, False, "Origin account is required for transfer movements."
        from_obj = await find_or_materialize_account(store, user_id, space, raw_from)
        if from_obj is None:
            return 404, {}, None, False, f'Origin account "{raw_from}" not found in this space.'
        resolved_method = PaymentMethod.ACCOUNT
        resolved_account = from_obj["name"]
        raw_to = (inp.source or "").strip()
        if raw_to:
            if normalize_text(raw_to) == normalize_text(from_obj["name"]):
                return 400, {}, None, False, "Origin and destination accounts must be different."
            to_obj = await find_or_materialize_account(store, user_id, space, raw_to)
            if to_obj is None:
                return (
                    404,
                    {},
                    None,
                    False,
                    f'Destination account "{raw_to}" not found in this space.',
                )
            resolved_source = to_obj["name"]
        else:
            resolved_source = None
    elif resolved_method == PaymentMethod.CREDIT_CARD:
        resolved_account = (
            (inp.credit_card or "").strip()
            or (inp.account or "").strip()
            or (space_cards[0] if space_cards else DEFAULT_FALLBACK_CREDIT_CARD)
        )
        existing_cards = list(space_cards)
        if not dry_run and not any(
            normalize_text(c) == normalize_text(resolved_account) for c in existing_cards
        ):
            existing_cards.append(resolved_account)
            await store.upsert_space({**space, "credit_cards": existing_cards})
        resolved_source = inp.source
    else:
        raw_acct = (inp.account or "").strip()
        if inp.type == MovementType.EXPENSE and not raw_acct:
            return (
                400,
                {},
                None,
                False,
                "Origin is required for expenses: specify account or credit_card.",
            )
        resolved_account = raw_acct or None
        if inp.type == MovementType.SAVING:
            raw_dest = (inp.destination or inp.pocket_id or inp.source or "").strip()
            if raw_dest:
                dest_obj = await find_or_materialize_account(store, user_id, space, raw_dest)
                if dest_obj is None:
                    if (inp.pocket_id or "").strip() or raw_dest.startswith("acc_"):
                        return (
                            404,
                            {},
                            None,
                            False,
                            f'Destination pocket "{raw_dest}" not found in this space.',
                        )
                    if resolved_account and normalize_text(raw_dest) == normalize_text(
                        resolved_account
                    ):
                        return (
                            400,
                            {},
                            None,
                            False,
                            "Origin and destination accounts must be different.",
                        )
                    if not dry_run:
                        norm_dest = normalize_text(raw_dest)
                        inferred_type = (
                            AccountType.POCKET
                            if any(w in norm_dest for w in ("bolsillo", "pocket", "boveda"))
                            else AccountType.SAVINGS
                        )
                        await store.upsert_account(
                            {
                                "id": slugify_id("acc", raw_dest),
                                "user_id": user_id,
                                "space_id": space["id"],
                                "name": raw_dest,
                                "type": inferred_type,
                                "currency": CurrencyCode.COP,
                                "balance": 0.0,
                                "balance_as_of": mov_date,
                            }
                        )
                    resolved_source = raw_dest
                else:
                    if resolved_account and normalize_text(dest_obj["name"]) == normalize_text(
                        resolved_account
                    ):
                        return (
                            400,
                            {},
                            None,
                            False,
                            "Origin and destination accounts must be different.",
                        )
                    resolved_source = dest_obj["name"]
            else:
                resolved_source = None
                stored_accts = await store.list_accounts(user_id, space["id"])
                if inp.goal_id:
                    goals = await store.list_goals(user_id, space["id"])
                    target_goal = next((g for g in goals if g.get("id") == inp.goal_id), None)
                    linked_ref = (
                        str(target_goal.get("linked_account_id") or "").strip()
                        if target_goal
                        else ""
                    )
                    if linked_ref:
                        norm_linked = normalize_text(linked_ref)
                        linked_acct = next(
                            (
                                a
                                for a in stored_accts
                                if a.get("id") == linked_ref
                                or normalize_text(a.get("name") or "") == norm_linked
                            ),
                            None,
                        )
                        if linked_acct is not None and (
                            not resolved_account
                            or normalize_text(linked_acct["name"])
                            != normalize_text(resolved_account)
                        ):
                            resolved_source = linked_acct["name"]
                if resolved_source is None and resolved_account:
                    origin_acct = next(
                        (
                            a
                            for a in stored_accts
                            if normalize_text(a.get("name") or "")
                            == normalize_text(resolved_account)
                        ),
                        None,
                    )
                    origin_is_savings = (
                        origin_acct is not None and origin_acct.get("type") in SAVINGS_ACCOUNT_TYPES
                    )
                    if not origin_is_savings:
                        savings_candidates = [
                            a
                            for a in stored_accts
                            if not a.get("excluded")
                            and a.get("type") in SAVINGS_ACCOUNT_TYPES
                            and normalize_text(a.get("name") or "")
                            != normalize_text(resolved_account)
                        ]
                        preferred = [
                            a for a in savings_candidates if not _is_cuota_earmarked_account(a)
                        ]
                        chosen = (
                            preferred[0]
                            if preferred
                            else (savings_candidates[0] if savings_candidates else None)
                        )
                        if chosen is not None:
                            resolved_source = chosen["name"]
        else:
            resolved_source = (
                inp.source
                if inp.source is not None
                else (
                    (space_sources[0] if space_sources else DEFAULT_INCOME_SOURCE)
                    if inp.type == MovementType.INCOME
                    else None
                )
            )

    if inp.installments is not None:
        count = inp.installments.count
        first_due_ym = inp.installments.first_due_ym
        group_id = generate_secure_id("inst")
        base_share = amount_cop // count
        remainder = amount_cop - (base_share * count)
        created_rows: list[MovementRecord] = []

        for idx in range(count):
            share = base_share + (remainder if idx == 0 else 0)
            due_dt = add_months_ym(first_due_ym, idx, day=1)
            inst_record: MovementRecord = {
                "id": "" if dry_run else generate_secure_id("mv"),
                "user_id": user_id,
                "space_id": space["id"],
                "date": mov_date if idx == 0 else due_dt,
                "due_date": due_dt,
                "type": inp.type,
                "desc": f"{inp.desc or 'Compra'} ({idx + 1}/{count})",
                "amount": share,
                "category": (
                    (inp.category or DEFAULT_CATEGORY_NAME)
                    if inp.type == MovementType.EXPENSE
                    else None
                ),
                "account": resolved_account,
                "payment_method": resolved_method,
                "status": (
                    MovementStatus.PAID
                    if idx == 0 and inp.status == MovementStatus.PAID
                    else MovementStatus.PLANNED
                ),
                "goal_id": inp.goal_id if inp.type == MovementType.SAVING else None,
                "source": resolved_source,
                "external_ref": f"{ext_ref}#{idx + 1}" if ext_ref else None,
                "idempotency_key": f"{idem_key}#{idx + 1}" if idem_key else None,
                "installments": {
                    "count": count,
                    "index": idx + 1,
                    "first_due_ym": first_due_ym,
                    "group_id": group_id,
                },
                "orig_currency": CurrencyCode.USD if is_usd else inp.orig_currency,
                "orig_amount": round(inp.amount / count, 2) if is_usd else inp.orig_amount,
                "fx_rate": (resolved_fx or DEFAULT_USD_COP_RATE) if is_usd else inp.fx_rate,
            }
            created_rows.append(inst_record)

        if dry_run:
            preview_rows: list[MovementRecord] = [
                {**r, "id": None}  # type: ignore[typeddict-item]
                for r in created_rows
            ]
            return 200, preview_rows[0], preview_rows, False, None

        persisted_rows: list[MovementRecord] = []
        try:
            for r in created_rows:
                persisted_rows.append(await store.create_movement(r))
            if (
                resolved_method == PaymentMethod.CREDIT_CARD
                and inp.status == MovementStatus.PAID
                and resolved_account
            ):
                card = await find_or_materialize_card(store, user_id, space, resolved_account)
                if card is not None:
                    await store.upsert_credit_card(
                        {
                            **card,
                            "current_balance": round(
                                float(card.get("current_balance", 0)) + amount_cop, 2
                            ),
                        }
                    )
        except Exception:
            for saved_row in persisted_rows:
                await safe_hard_delete_movement(store, user_id, saved_row["id"])
            raise

        return 201, persisted_rows[0], persisted_rows, False, None

    record: MovementRecord = {
        "id": "" if dry_run else generate_secure_id("mv"),
        "user_id": user_id,
        "space_id": space["id"],
        "date": mov_date,
        "due_date": inp.due_date,
        "type": inp.type,
        "desc": inp.desc,
        "amount": amount_cop,
        "category": (
            (inp.category or DEFAULT_CATEGORY_NAME) if inp.type == MovementType.EXPENSE else None
        ),
        "account": resolved_account,
        "payment_method": resolved_method,
        "status": inp.status,
        "goal_id": inp.goal_id if inp.type == MovementType.SAVING else None,
        "source": resolved_source,
        "external_ref": ext_ref,
        "idempotency_key": idem_key,
        "orig_currency": CurrencyCode.USD if is_usd else inp.orig_currency,
        "orig_amount": inp.amount if is_usd else inp.orig_amount,
        "fx_rate": (resolved_fx or DEFAULT_USD_COP_RATE) if is_usd else inp.fx_rate,
    }
    if dry_run:
        preview: MovementRecord = {**record, "id": None}  # type: ignore[typeddict-item]
        return 200, preview, None, False, None

    created = await store.create_movement(record)
    try:
        await apply_movement_balance_effect(store, user_id, space, created, sign=1)
    except Exception:
        await safe_hard_delete_movement(store, user_id, created["id"])
        raise
    return 201, created, None, False, None
