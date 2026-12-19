from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from pydantic import ValidationError

from app.api.finance_helpers import (
    active_cycle_bounds,
    add_months_ym,
    build_loan_schedule,
    cycle_date_bounds,
    dispatch_webhooks,
    enrich_loan,
    format_account,
    format_credit_card,
    format_recurring,
    merge_space_accounts,
    merge_space_credit_cards,
    normalize_text,
    slugify_id,
)
from app.data.supabase_store import month_date_bounds
from app.security.guardrails import (
    API_KEY_PATTERN,
    JWT_PATTERN,
    RateLimitDecision,
    extract_api_key,
    generate_raw_api_key,
    generate_secure_id,
    json_response,
    read_bounded_json_body,
    sha256_hex,
)
from app.types import (
    AccountRecord,
    AuthContext,
    CreditCardRecord,
    FxRateRecord,
    GoalRecord,
    GoldVaultStore,
    LoanRecord,
    MovementRecord,
    RecurringRecord,
    SpaceRecord,
    WebhookRecord,
)
from app.validation.schemas import (
    AccountAdjustmentInput,
    BatchMovementsInput,
    CreateAccountInput,
    CreateApiKeyInput,
    CreateCreditCardInput,
    CreateFxRateInput,
    CreateGoalInput,
    CreateLoanInput,
    CreateMovementInput,
    CreateRecurringInput,
    CreateTransferInput,
    CreateWebhookInput,
    ListMovementsQuery,
    PatchBudgetInput,
    PatchSpaceInput,
    PayCreditCardInput,
    PayLoanInput,
    PayRecurringInput,
    SkipRecurringInput,
    SummaryQuery,
    UpdateAccountInput,
    UpdateCreditCardInput,
    UpdateLoanInput,
    UpdateMovementInput,
    UpsertBudgetInput,
    UpsertGoalInput,
    UpsertMovementInput,
    UpsertProfileInput,
    UpsertSpaceInput,
    current_iso_date,
    current_year_month,
    format_validation_errors,
    is_safe_id,
    is_year_month,
)

DEFAULT_USD_COP_RATE = 4200.0
NON_EXPENSE_TYPES = {"income", "saving", "adjustment", "transfer", "card_payment", "loan_payment"}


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


async def fetch_live_fx_rate(base: str = "USD", quote_ccy: str = "COP") -> tuple[float, str]:
    if base == quote_ccy:
        return 1.0, "identity"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(f"https://open.er-api.com/v6/latest/{base}")
        if res.is_success:
            data = res.json()
            rate = data.get("rates", {}).get(quote_ccy) if isinstance(data, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                return float(rate), "open.er-api.com"
    except Exception:
        pass
    return (DEFAULT_USD_COP_RATE if base == "USD" and quote_ccy == "COP" else 1.0), "fallback"


async def fetch_historical_fx_rate(
    rate_date: str, base: str = "USD", quote_ccy: str = "COP"
) -> tuple[float, str] | None:
    if base == quote_ccy:
        return 1.0, "identity"
    base_l = base.lower()
    quote_l = quote_ccy.lower()
    url = f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{rate_date}/v1/currencies/{base_l}.json"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            res = await client.get(url)
        if res.is_success:
            data = res.json()
            rate = data.get(base_l, {}).get(quote_l) if isinstance(data, dict) else None
            if isinstance(rate, (int, float)) and rate > 0:
                return float(rate), "currency-api (historical)"
    except Exception:
        pass
    return None


async def authenticate_request(
    request: Request,
    store: GoldVaultStore,
    rate: RateLimitDecision | None = None,
    *,
    required_scope: str = "read",
    allow_jwt: bool = True,
    require_jwt: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> tuple[AuthContext | None, Response | None]:
    raw_token = extract_api_key(request)
    if not raw_token:
        return None, json_response(
            {
                "ok": False,
                "error": (
                    "Unauthorized: provide a Bearer token (API key or Supabase session JWT) "
                    "or X-API-Key header."
                ),
            },
            401,
            rate,
        )

    if raw_token.startswith("gv_live_"):
        if require_jwt:
            return None, json_response(
                {
                    "ok": False,
                    "error": "Forbidden: API key management requires an authenticated user session.",
                },
                403,
                rate,
            )

        if not API_KEY_PATTERN.match(raw_token):
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid API key format."}, 401, rate
            )

        key_hash = sha256_hex(raw_token)
        record = await store.find_api_key_by_hash(key_hash)
        if not record:
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid API key."}, 401, rate
            )

        if record.get("revoked_at"):
            return None, json_response(
                {"ok": False, "error": "Unauthorized: API key has been revoked."}, 401, rate
            )

        expires_at = record.get("expires_at")
        if expires_at:
            exp_dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if exp_dt <= datetime.now(UTC):
                return None, json_response(
                    {"ok": False, "error": "Unauthorized: API key has expired."}, 401, rate
                )

        scopes = record.get("scopes") or ["read", "write"]
        if required_scope not in scopes:
            return None, json_response(
                {
                    "ok": False,
                    "error": f'Forbidden: API key lacks required "{required_scope}" scope.',
                },
                403,
                rate,
            )

        if background_tasks is not None:
            background_tasks.add_task(store.touch_api_key_last_used, record["id"])

        return (
            AuthContext(
                user_id=record["user_id"],
                auth_method="api-key",
                key_id=record["id"],
                key_name=record["name"],
                scopes=list(scopes),
                raw_token=raw_token,
            ),
            None,
        )

    if allow_jwt and JWT_PATTERN.match(raw_token):
        verified = await store.verify_supabase_jwt(raw_token)
        if not verified:
            return None, json_response(
                {"ok": False, "error": "Unauthorized: invalid or expired user session."}, 401, rate
            )
        return (
            AuthContext(
                user_id=verified["user_id"],
                auth_method="jwt",
                scopes=["read", "write"],
                raw_token=raw_token,
            ),
            None,
        )

    return None, json_response(
        {"ok": False, "error": "Unauthorized: invalid API key or session token format."}, 401, rate
    )


def _get_rate(request: Request) -> RateLimitDecision | None:
    return getattr(request.state, "rate", None)


def _get_store(request: Request) -> GoldVaultStore | None:
    return getattr(request.state, "store", None)


def _store_unavailable(rate: RateLimitDecision | None) -> Response:
    return json_response(
        {"ok": False, "error": "Server configuration error: backend credentials not configured."},
        503,
        rate,
    )


async def _resolve_usd_cop_rate(store: GoldVaultStore, user_id: str, ref_date: str) -> float:
    stored_fx = await store.get_fx_rate(user_id, ref_date, "USD", "COP")
    if stored_fx is not None and float(stored_fx["rate"]) > 0:
        return float(stored_fx["rate"])
    live_rate, _ = await fetch_live_fx_rate("USD", "COP")
    return float(live_rate) if live_rate > 0 else DEFAULT_USD_COP_RATE


async def _adjust_or_materialize_account_balance(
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
        match = await _find_or_materialize_account(store, user_id, space, account_id_or_name)
        existed_in_db = False
    if match is None:
        return None, None
    prev_snapshot: AccountRecord | None = dict(match) if existed_in_db else None  # type: ignore[assignment]
    acct_ccy = (match.get("currency") or "COP").upper()
    if acct_ccy == "USD":
        if delta_usd is not None:
            effective_delta = float(delta_usd)
        else:
            rate = (
                float(fx_rate)
                if fx_rate is not None and fx_rate > 0
                else await _resolve_usd_cop_rate(store, user_id, as_of)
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


async def _restore_account_snapshot(
    store: GoldVaultStore,
    user_id: str,
    prev_snapshot: AccountRecord | None,
    created_account_id: str | None,
) -> None:
    try:
        if prev_snapshot is not None:
            await store.upsert_account(prev_snapshot)
        elif created_account_id is not None:
            await store.delete_account_record(user_id, created_account_id)
    except Exception:
        pass


async def _safe_hard_delete_movement(store: GoldVaultStore, user_id: str, movement_id: str) -> None:
    with contextlib.suppress(Exception):
        await store.hard_delete_movement(user_id, movement_id)


async def _find_or_materialize_account(
    store: GoldVaultStore,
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
                "type": "bank",
                "currency": "COP",
                "balance": 0.0,
                "balance_as_of": None,
            }
    return None


async def _find_or_materialize_card(
    store: GoldVaultStore,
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
                "currency": "COP",
            }
    return None


async def _apply_movement_balance_effect(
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
    if mv.get("status") != "paid":
        return
    mtype = mv.get("type")
    account_name = mv.get("account")
    if not account_name:
        return
    mov_date = str(mv.get("date") or current_iso_date())
    pm = mv.get("payment_method") or "account"

    if pm == "credit_card" and mtype == "expense":
        card = await _find_or_materialize_card(store, user_id, space, account_name)
        if card is not None:
            card_ccy = (card.get("currency") or "COP").upper()
            orig_ccy = (mv.get("orig_currency") or "").upper()
            orig_amt = mv.get("orig_amount")
            fx_val = mv.get("fx_rate")
            if orig_amt is not None and orig_ccy == card_ccy:
                effective_amt = float(orig_amt)
            elif card_ccy == "USD":
                rate = (
                    float(fx_val)
                    if fx_val is not None and fx_val > 0
                    else await _resolve_usd_cop_rate(store, user_id, mov_date)
                )
                effective_amt = round(float(mv.get("amount", 0)) / rate, 2)
            else:
                effective_amt = float(mv.get("amount", 0))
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

    if mtype == "card_payment":
        card_ref = (mv.get("source") or "").strip() or account_name
        card = await _find_or_materialize_card(store, user_id, space, card_ref)
        orig_ccy = (mv.get("orig_currency") or "").upper()
        orig_amt = mv.get("orig_amount")
        fx_val = mv.get("fx_rate")
        amount_cop = float(mv.get("amount", 0))
        if card is not None:
            card_ccy = (card.get("currency") or "COP").upper()
            if orig_amt is not None and orig_ccy == card_ccy:
                card_amt = float(orig_amt)
            elif card_ccy == "USD":
                rate = (
                    float(fx_val)
                    if fx_val is not None and fx_val > 0
                    else await _resolve_usd_cop_rate(store, user_id, mov_date)
                )
                card_amt = round(amount_cop / rate, 2)
            else:
                card_amt = amount_cop
            card_delta = -sign * card_amt
            await store.upsert_credit_card(
                {
                    **card,
                    "current_balance": round(
                        max(0.0, float(card.get("current_balance", 0)) + card_delta), 2
                    ),
                    "statement_balance": round(
                        max(0.0, float(card.get("statement_balance", 0)) + card_delta), 2
                    ),
                }
            )
        if pm == "account" and normalize_text(account_name) != normalize_text(card_ref):
            delta_usd = (
                -sign * float(orig_amt) if orig_amt is not None and orig_ccy == "USD" else None
            )
            await _adjust_or_materialize_account_balance(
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

    if mtype == "transfer":
        amount_cop = float(mv.get("amount", 0))
        orig_ccy = (mv.get("orig_currency") or "").upper()
        orig_amt = mv.get("orig_amount")
        fx_val = mv.get("fx_rate")
        is_usd_tx = orig_amt is not None and orig_ccy == "USD"
        prev_from, saved_from = await _adjust_or_materialize_account_balance(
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
                await _adjust_or_materialize_account_balance(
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
                await _restore_account_snapshot(
                    store, user_id, prev_from, saved_from["id"] if saved_from else None
                )
                raise
        return

    if pm == "account" and mtype in {"income", "expense", "saving"}:
        stored = await store.list_accounts(user_id, space["id"])
        target = normalize_text(account_name)
        match = next((a for a in stored if normalize_text(a["name"]) == target), None)
        if match is None:
            return
        acct_ccy = (match.get("currency") or "COP").upper()
        orig_ccy = (mv.get("orig_currency") or "").upper()
        orig_amt = mv.get("orig_amount")
        fx_val = mv.get("fx_rate")
        if orig_amt is not None and orig_ccy == acct_ccy:
            effective_amt = float(orig_amt)
        elif acct_ccy == "USD":
            rate = (
                float(fx_val)
                if fx_val is not None and fx_val > 0
                else await _resolve_usd_cop_rate(store, user_id, mov_date)
            )
            effective_amt = round(float(mv.get("amount", 0)) / rate, 2)
        else:
            effective_amt = float(mv.get("amount", 0))
        direction = 1 if mtype == "income" else -1
        delta = sign * direction * effective_amt
        await store.upsert_account(
            {
                **match,
                "balance": round(float(match.get("balance", 0)) + delta, 2),
                "balance_as_of": mov_date,
            }
        )


async def _create_single_movement_internal(
    store: GoldVaultStore,
    user_id: str,
    spaces: list[SpaceRecord],
    inp: CreateMovementInput,
    header_idempotency_key: str | None = None,
    dry_run: bool = False,
) -> tuple[int, MovementRecord, list[MovementRecord] | None, bool, str | None]:
    """
    Core movement creation with strict idempotency, USD FX conversion, credit card
    installments splitting, and automatic balance tracking.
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
    is_usd = inp.currency == "USD"
    resolved_fx = inp.fx_rate
    if is_usd and resolved_fx is None:
        stored_fx = await store.get_fx_rate(user_id, mov_date, "USD", "COP")
        if stored_fx is not None:
            resolved_fx = float(stored_fx["rate"])
        else:
            resolved_fx, _ = await fetch_live_fx_rate("USD", "COP")

    amount_cop = (
        round(inp.amount * (resolved_fx or DEFAULT_USD_COP_RATE)) if is_usd else round(inp.amount)
    )

    has_card_shorthand = bool(inp.credit_card and inp.credit_card.strip())
    resolved_method: str = (
        "account"
        if inp.type == "income"
        else ("credit_card" if has_card_shorthand else inp.payment_method)
    )
    space_accounts = space.get("accounts") or []
    space_cards = space.get("credit_cards") or []
    space_sources = space.get("sources") or []
    resolved_source: str | None

    if inp.type == "card_payment":
        # Support all 4 card_payment payload variants without auto-creating fake cards:
        # A: account=paying bank (pm=account) + credit_card/source=card
        # B: account=card (pm omitted)
        # C: account=card (pm=credit_card)
        # D: account=card + credit_card=card (pm=credit_card)
        raw_acct = (inp.account or "").strip()
        raw_card = (inp.credit_card or "").strip()
        raw_src = (inp.source or "").strip()
        card_ref = raw_card or raw_src or raw_acct
        if not card_ref:
            return 400, {}, None, False, "Credit card is required for card_payment movements."
        card_obj = await _find_or_materialize_card(store, user_id, space, card_ref)
        if card_obj is None:
            return (
                404,
                {},
                None,
                False,
                f'Credit card "{card_ref}" not found in this space.',
            )
        paying_acct_name: str | None = None
        if raw_acct and normalize_text(raw_acct) != normalize_text(card_obj["name"]):
            acct_obj = await _find_or_materialize_account(store, user_id, space, raw_acct)
            if acct_obj is None:
                return (
                    404,
                    {},
                    None,
                    False,
                    f'Paying account "{raw_acct}" not found in this space.',
                )
            paying_acct_name = acct_obj["name"]
        if paying_acct_name is not None:
            resolved_method = "account"
            resolved_account = paying_acct_name
        else:
            resolved_method = "credit_card"
            resolved_account = card_obj["name"]
        resolved_source = card_obj["name"]
    elif inp.type == "transfer":
        raw_from = (inp.account or "").strip()
        if not raw_from:
            return 400, {}, None, False, "Origin account is required for transfer movements."
        from_obj = await _find_or_materialize_account(store, user_id, space, raw_from)
        if from_obj is None:
            return (
                404,
                {},
                None,
                False,
                f'Origin account "{raw_from}" not found in this space.',
            )
        resolved_method = "account"
        resolved_account = from_obj["name"]
        raw_to = (inp.source or "").strip()
        if raw_to:
            if normalize_text(raw_to) == normalize_text(from_obj["name"]):
                return 400, {}, None, False, "Origin and destination accounts must be different."
            to_obj = await _find_or_materialize_account(store, user_id, space, raw_to)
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
    elif resolved_method == "credit_card":
        resolved_account = (
            (inp.credit_card or "").strip()
            or (inp.account or "").strip()
            or (space_cards[0] if space_cards else "Tarjeta de crédito")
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
        if inp.type == "expense" and not raw_acct:
            return (
                400,
                {},
                None,
                False,
                "Origin is required for expenses: specify account or credit_card.",
            )
        resolved_account = raw_acct or (space_accounts[0] if space_accounts else "Efectivo")
        resolved_source = (
            inp.source
            if inp.source is not None
            else (
                (space_sources[0] if space_sources else "Ingreso") if inp.type == "income" else None
            )
        )

    # Handle credit card installments splitting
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
                "category": (inp.category or "Otros") if inp.type == "expense" else None,
                "account": resolved_account,
                "payment_method": "credit_card" if resolved_method == "credit_card" else "account",
                "status": "paid" if idx == 0 and inp.status == "paid" else "planned",
                "goal_id": inp.goal_id if inp.type == "saving" else None,
                "source": resolved_source,
                "external_ref": f"{ext_ref}#{idx + 1}" if ext_ref else None,
                "idempotency_key": f"{idem_key}#{idx + 1}" if idem_key else None,
                "installments": {
                    "count": count,
                    "index": idx + 1,
                    "first_due_ym": first_due_ym,
                    "group_id": group_id,
                },
                "orig_currency": "USD" if is_usd else inp.orig_currency,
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
            if resolved_method == "credit_card" and inp.status == "paid":
                card = await _find_or_materialize_card(store, user_id, space, resolved_account)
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
                await _safe_hard_delete_movement(store, user_id, saved_row["id"])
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
        "category": (inp.category or "Otros") if inp.type == "expense" else None,
        "account": resolved_account,
        "payment_method": "credit_card" if resolved_method == "credit_card" else "account",
        "status": inp.status,
        "goal_id": inp.goal_id if inp.type == "saving" else None,
        "source": resolved_source,
        "external_ref": ext_ref,
        "idempotency_key": idem_key,
        "orig_currency": "USD" if is_usd else inp.orig_currency,
        "orig_amount": inp.amount if is_usd else inp.orig_amount,
        "fx_rate": (resolved_fx or DEFAULT_USD_COP_RATE) if is_usd else inp.fx_rate,
    }
    if dry_run:
        preview: MovementRecord = {**record, "id": None}  # type: ignore[typeddict-item]
        return 200, preview, None, False, None

    created = await store.create_movement(record)
    try:
        await _apply_movement_balance_effect(store, user_id, space, created, sign=1)
    except Exception:
        await _safe_hard_delete_movement(store, user_id, created["id"])
        raise
    return 201, created, None, False, None


def create_api_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    async def _auth(
        request: Request,
        background_tasks: BackgroundTasks,
        *,
        required_scope: str = "read",
        require_jwt: bool = False,
    ) -> tuple[AuthContext | None, GoldVaultStore | None, Response | None]:
        rate = _get_rate(request)
        store = _get_store(request)
        if store is None:
            return None, None, _store_unavailable(rate)
        auth, err = await authenticate_request(
            request,
            store,
            rate,
            required_scope=required_scope,
            allow_jwt=True,
            require_jwt=require_jwt,
            background_tasks=background_tasks,
        )
        return auth, store, err

    # ── Client App Bootstrap & Profile Routes ───────────────────────────────────

    @router.get("/bootstrap")
    async def bootstrap(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        fx_task = _resolve_usd_cop_rate(store, auth.user_id, current_iso_date())
        core_task = asyncio.gather(
            store.list_spaces(auth.user_id),
            store.list_goals(auth.user_id),
            store.list_movements(auth.user_id, limit=None),
            store.get_profile(auth.user_id),
        )
        ledger_task = asyncio.gather(
            store.list_accounts(auth.user_id),
            store.list_credit_cards(auth.user_id),
            store.list_loans(auth.user_id),
            store.list_recurring(auth.user_id),
        )
        core, ledger, fx_rate_usd_cop = await asyncio.gather(core_task, ledger_task, fx_task)
        spaces, goals, movements, profile = core
        accounts, credit_cards, loans, recurring = ledger

        merged_accounts: list[dict[str, Any]] = []
        merged_cards: list[dict[str, Any]] = []
        seen_space_ids: set[str] = set()
        for sp in spaces:
            sp_id = str(sp.get("id") or "")
            seen_space_ids.add(sp_id)
            sp_accts = [a for a in accounts if a.get("space_id") == sp_id]
            sp_cards = [c for c in credit_cards if c.get("space_id") == sp_id]
            merged_accounts.extend(merge_space_accounts(sp, sp_accts, auth.user_id))
            merged_cards.extend(merge_space_credit_cards(sp, sp_cards))
        for a in accounts:
            if a.get("space_id") not in seen_space_ids:
                merged_accounts.append(format_account(a))
        for c in credit_cards:
            if c.get("space_id") not in seen_space_ids:
                merged_cards.append(format_credit_card(c))

        return json_response(
            {
                "ok": True,
                "spaces": spaces,
                "goals": goals,
                "movements": movements,
                "profile": profile,
                "accounts": merged_accounts,
                "credit_cards": merged_cards,
                "loans": [enrich_loan(ln) for ln in loans],
                "recurring": [format_recurring(r) for r in recurring],
                "fx_rate_usd_cop": fx_rate_usd_cop,
            },
            200,
            rate,
        )

    @router.put("/profile")
    async def upsert_profile(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertProfileInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        profile = await store.upsert_profile(
            {"user_id": auth.user_id, "display_name": parsed.display_name, "avatar": parsed.avatar}
        )
        return json_response({"ok": True, "profile": profile}, 200, rate)

    # ── Per-User API Keys Management (JWT-only) ─────────────────────────────────

    @router.get("/api-keys")
    async def list_api_keys(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, require_jwt=True)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        keys = await store.list_api_keys(auth.user_id)
        return json_response({"ok": True, "api_keys": keys}, 200, rate)

    @router.post("/api-keys")
    async def create_api_key(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateApiKeyInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        raw_key = generate_raw_api_key()
        expires_at = (
            (datetime.now(UTC) + timedelta(days=parsed.expires_in_days))
            .isoformat()
            .replace("+00:00", "Z")
            if parsed.expires_in_days
            else None
        )
        created = await store.insert_api_key(
            {
                "user_id": auth.user_id,
                "name": parsed.name,
                "key_prefix": raw_key[:16],
                "key_hash": sha256_hex(raw_key),
                "scopes": list(parsed.scopes),
                "expires_at": expires_at,
                "revoked_at": None,
            }
        )
        return json_response({"ok": True, "api_key": created, "secret": raw_key}, 201, rate)

    @router.post("/api-keys/{key_id}/rotate")
    async def rotate_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        raw_key = generate_raw_api_key()
        rotated = await store.rotate_api_key(
            auth.user_id, clean_id, raw_key[:16], sha256_hex(raw_key)
        )
        if not rotated:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "api_key": rotated, "secret": raw_key}, 200, rate)

    @router.post("/api-keys/{key_id}/revoke")
    async def revoke_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        revoked = await store.revoke_api_key(auth.user_id, clean_id)
        if not revoked:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "revoked_id": clean_id}, 200, rate)

    @router.delete("/api-keys/{key_id}")
    async def delete_api_key(
        key_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(
            request, background_tasks, required_scope="write", require_jwt=True
        )
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(key_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid API key identifier."}, 400, rate)
        deleted = await store.delete_api_key(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "API key not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    # ── Spaces Routes ───────────────────────────────────────────────────────────

    @router.get("/spaces")
    async def list_spaces(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        spaces = await store.list_spaces(auth.user_id)
        return json_response({"ok": True, "spaces": spaces}, 200, rate)

    @router.put("/spaces/{space_id}")
    async def upsert_space(
        space_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertSpaceInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(space_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid space identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = PatchSpaceInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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

    # ── P1: Accounts & Balances Routes ──────────────────────────────────────────

    @router.get("/accounts")
    async def list_accounts(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateAccountInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
            "balance_as_of": parsed.balance_as_of or current_iso_date(),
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(account_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response({"ok": False, "error": "Invalid account identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpdateAccountInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await _find_or_materialize_account(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Account not found."}, 404, rate)
        fields_set = parsed.model_fields_set
        updated: AccountRecord = {**existing}
        if "balance" in fields_set and parsed.balance is not None:
            updated["balance"] = round(parsed.balance, 2)
            updated["balance_as_of"] = parsed.balance_as_of or current_iso_date()
        elif "balance_as_of" in fields_set and parsed.balance_as_of is not None:
            updated["balance_as_of"] = parsed.balance_as_of
        if "currency" in fields_set and parsed.currency is not None:
            updated["currency"] = parsed.currency
        if "type" in fields_set and parsed.type is not None:
            updated["type"] = parsed.type
        if {"annual_rate", "yield_rate"} & fields_set:
            resolved_rate = parsed.annual_rate if "annual_rate" in fields_set else parsed.yield_rate
            updated["annual_rate"] = float(resolved_rate) if resolved_rate is not None else None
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
        saved = await store.upsert_account(updated)
        return json_response({"ok": True, "account": format_account(saved)}, 200, rate)

    @router.delete("/accounts/{account_id}")
    async def delete_account(
        account_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        existing = await _find_or_materialize_account(store, auth.user_id, space, clean_id)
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(account_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response({"ok": False, "error": "Invalid account identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = AccountAdjustmentInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await _find_or_materialize_account(store, auth.user_id, space, clean_id)
        if existing is None:
            return json_response({"ok": False, "error": "Account not found."}, 404, rate)
        adj_date = parsed.date or current_iso_date()
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": adj_date,
            "type": "adjustment",
            "desc": parsed.reason,
            "amount": round(abs(parsed.amount)),
            "category": None,
            "account": existing["name"],
            "payment_method": "account",
            "status": "paid",
            "source": "adjustment",
        }
        created_mv = await store.create_movement(mv)
        new_balance = round(float(existing.get("balance", 0)) + parsed.amount, 2)
        try:
            saved_acct = await store.upsert_account(
                {**existing, "balance": new_balance, "balance_as_of": adj_date}
            )
        except Exception:
            await _safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {"ok": True, "account": format_account(saved_acct), "movement": created_mv},
            201,
            rate,
        )

    # ── P1: Credit Cards Routes ─────────────────────────────────────────────────

    @router.get("/credit-cards")
    async def list_credit_cards(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateCreditCardInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(card_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response(
                {"ok": False, "error": "Invalid credit card identifier."}, 400, rate
            )
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpdateCreditCardInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        existing = await _find_or_materialize_card(store, auth.user_id, space, clean_id)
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(card_id).strip()
        if not clean_id or len(clean_id) > 80:
            return json_response(
                {"ok": False, "error": "Invalid credit card identifier."}, 400, rate
            )
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = PayCreditCardInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        card = await _find_or_materialize_card(store, auth.user_id, space, clean_id)
        if card is None:
            return json_response({"ok": False, "error": "Credit card not found."}, 404, rate)
        paying_acct = await _find_or_materialize_account(store, auth.user_id, space, parsed.account)
        if paying_acct is None:
            return json_response(
                {"ok": False, "error": f'Paying account "{parsed.account}" not found.'},
                404,
                rate,
            )

        stored_cards = await store.list_credit_cards(auth.user_id, space["id"])
        card_existed_in_db = any(c["id"] == card["id"] for c in stored_cards)
        prev_card: CreditCardRecord | None = dict(card) if card_existed_in_db else None  # type: ignore[assignment]

        pay_date = parsed.date or current_iso_date()
        is_usd = parsed.currency == "USD"
        usd_card = (card.get("currency") or "COP").upper() == "USD"
        fx_rate_val = (
            await _resolve_usd_cop_rate(store, auth.user_id, pay_date)
            if is_usd or usd_card
            else 1.0
        )
        amount_cop = round(parsed.amount * fx_rate_val) if is_usd else round(parsed.amount)
        card_amount = (
            (parsed.amount if is_usd else round(amount_cop / fx_rate_val, 2))
            if usd_card
            else amount_cop
        )
        new_current = round(max(0.0, float(card.get("current_balance", 0)) - card_amount), 2)
        new_statement = round(max(0.0, float(card.get("statement_balance", 0)) - card_amount), 2)

        # Accounting rule: credit card payment reduces debt and is NOT a new expense.
        # Persist the movement record FIRST so a failed insert never mutates balances.
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": pay_date,
            "type": "card_payment",
            "desc": f"Pago tarjeta {card['name']}",
            "amount": amount_cop,
            "category": None,
            "account": paying_acct["name"],
            "payment_method": "account",
            "status": "paid",
            "source": card["name"],
            "orig_currency": "USD" if is_usd else None,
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
            prev_acct, saved_acct = await _adjust_or_materialize_account_balance(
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
                await _restore_account_snapshot(store, auth.user_id, prev_acct, saved_acct["id"])
            if saved_card is not None:
                try:
                    if prev_card is not None:
                        await store.upsert_credit_card(prev_card)
                    else:
                        await store.delete_credit_card_record(auth.user_id, saved_card["id"])
                except Exception:
                    pass
            await _safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {"ok": True, "credit_card": format_credit_card(saved_card), "movement": created_mv},
            201,
            rate,
        )

    @router.delete("/credit-cards/{card_name}")
    async def delete_credit_card(
        card_name: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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

    # ── P2: Loans Routes ────────────────────────────────────────────────────────

    @router.get("/loans")
    async def list_loans(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        loans = await store.list_loans(auth.user_id, raw_space)
        return json_response({"ok": True, "loans": [enrich_loan(ln) for ln in loans]}, 200, rate)

    @router.post("/loans")
    async def create_loan(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateLoanInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )
        effective_balance = (
            round(parsed.balance, 2) if parsed.balance is not None else round(parsed.principal, 2)
        )
        effective_rate = (
            parsed.annual_rate
            if parsed.annual_rate is not None
            else (parsed.interest_rate if parsed.interest_rate is not None else parsed.rate)
        )

        loan_rec: LoanRecord = {
            "id": generate_secure_id("loan"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "name": parsed.name,
            "principal": parsed.principal,
            "balance": effective_balance,
            "currency": parsed.currency,
            "annual_rate": effective_rate,
            "term_months": parsed.term_months,
            "cuota": round(parsed.cuota, 2) if parsed.cuota is not None else None,
            "first_due_date": parsed.first_due_date,
            "payment_day": parsed.payment_day,
            "account": parsed.account,
            "paid_count": parsed.paid_count,
            "notes": parsed.notes,
        }
        saved = await store.upsert_loan(loan_rec)
        return json_response({"ok": True, "loan": enrich_loan(saved)}, 201, rate)

    @router.patch("/loans/{loan_id}")
    async def update_loan(
        loan_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpdateLoanInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        existing = await store.get_loan(auth.user_id, clean_id)
        if not existing:
            return json_response({"ok": False, "error": "Loan not found."}, 404, rate)
        updated: LoanRecord = {**existing}
        fields = parsed.model_fields_set
        if "name" in fields and parsed.name is not None:
            updated["name"] = parsed.name
        if "principal" in fields and parsed.principal is not None:
            updated["principal"] = parsed.principal
        if "balance" in fields and parsed.balance is not None:
            updated["balance"] = parsed.balance
        if "annual_rate" in fields:
            updated["annual_rate"] = parsed.annual_rate
        elif "interest_rate" in fields:
            updated["annual_rate"] = parsed.interest_rate
        elif "rate" in fields:
            updated["annual_rate"] = parsed.rate
        if "term_months" in fields:
            updated["term_months"] = parsed.term_months
        if "cuota" in fields:
            updated["cuota"] = parsed.cuota
        if "first_due_date" in fields:
            updated["first_due_date"] = parsed.first_due_date
        if "payment_day" in fields:
            updated["payment_day"] = parsed.payment_day
        if "account" in fields:
            updated["account"] = parsed.account
        if "paid_count" in fields and parsed.paid_count is not None:
            updated["paid_count"] = parsed.paid_count
        if "notes" in fields:
            updated["notes"] = parsed.notes
        saved = await store.upsert_loan(updated)
        return json_response({"ok": True, "loan": enrich_loan(saved)}, 200, rate)

    @router.delete("/loans/{loan_id}")
    async def delete_loan(
        loan_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        deleted = await store.delete_loan(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Loan not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    @router.get("/loans/{loan_id}/schedule")
    async def loan_schedule(
        loan_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        loan = await store.get_loan(auth.user_id, clean_id)
        if not loan:
            return json_response({"ok": False, "error": "Loan not found."}, 404, rate)
        return json_response(
            {"ok": True, "loan": enrich_loan(loan), "schedule": build_loan_schedule(loan)},
            200,
            rate,
        )

    @router.post("/loans/{loan_id}/payments")
    async def pay_loan(
        loan_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = PayLoanInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        loan = await store.get_loan(auth.user_id, clean_id)
        if not loan:
            return json_response({"ok": False, "error": "Loan not found."}, 404, rate)
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, loan.get("space_id"))
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this loan."}, 404, rate
            )

        prev_loan: LoanRecord = dict(loan)  # type: ignore[assignment]
        pay_date = parsed.date or current_iso_date()
        # Loan payments are entered in the loan currency. Ledger amounts are COP.
        usd_loan = (loan.get("currency") or "COP").upper() == "USD"
        loan_fx = await _resolve_usd_cop_rate(store, auth.user_id, pay_date) if usd_loan else None
        amount_cop = round(parsed.amount * (loan_fx or 1))
        new_balance = round(max(0.0, float(loan.get("balance", 0)) - parsed.amount), 2)
        new_paid_count = int(loan.get("paid_count", 0)) + (0 if parsed.extra else 1)

        # Accounting rule: loan payment reduces debt and is NOT a new expense.
        # Persist the movement record FIRST so a failed insert never mutates balances.
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": loan["space_id"],
            "date": pay_date,
            "type": "loan_payment",
            "desc": f"{'Abono extra' if parsed.extra else 'Cuota'} préstamo {loan['name']}",
            "amount": amount_cop,
            "orig_currency": "USD" if usd_loan else None,
            "orig_amount": parsed.amount if usd_loan else None,
            "fx_rate": loan_fx,
            "category": None,
            "account": parsed.account,
            "payment_method": "account",
            "status": "paid",
            "source": loan["id"],
        }
        created_mv = await store.create_movement(mv)
        saved_loan: LoanRecord | None = None
        prev_acct: AccountRecord | None = None
        saved_acct: AccountRecord | None = None
        try:
            saved_loan = await store.upsert_loan(
                {**loan, "balance": new_balance, "paid_count": new_paid_count}
            )
            prev_acct, saved_acct = await _adjust_or_materialize_account_balance(
                store,
                auth.user_id,
                space,
                parsed.account,
                -amount_cop,
                pay_date,
                delta_usd=-parsed.amount if usd_loan else None,
                fx_rate=loan_fx,
            )
        except Exception:
            if saved_acct is not None:
                await _restore_account_snapshot(store, auth.user_id, prev_acct, saved_acct["id"])
            if saved_loan is not None:
                with contextlib.suppress(Exception):
                    await store.upsert_loan(prev_loan)
            await _safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {"ok": True, "loan": enrich_loan(saved_loan), "movement": created_mv}, 201, rate
        )

    # ── P2: Transfers Route ─────────────────────────────────────────────────────

    @router.post("/transfers")
    async def create_transfer(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateTransferInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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

        from_target = await _find_or_materialize_account(
            store, auth.user_id, space, parsed.from_account
        )
        if from_target is None:
            return json_response(
                {"ok": False, "error": f'Origin account "{parsed.from_account}" not found.'},
                404,
                rate,
            )
        to_target = await _find_or_materialize_account(
            store, auth.user_id, space, parsed.to_account
        )
        if to_target is None:
            return json_response(
                {"ok": False, "error": f'Destination account "{parsed.to_account}" not found.'},
                404,
                rate,
            )

        tx_date = parsed.date or current_iso_date()
        is_usd = parsed.currency == "USD"
        fx_val = DEFAULT_USD_COP_RATE
        if is_usd:
            stored_fx = await store.get_fx_rate(auth.user_id, tx_date, "USD", "COP")
            if stored_fx:
                fx_val = float(stored_fx["rate"])
            else:
                fx_val, _ = await fetch_live_fx_rate("USD", "COP")
        amount_cop = round(parsed.amount * fx_val) if is_usd else round(parsed.amount)

        # Accounting rule: internal transfer is neither income nor expense.
        # Persist the movement record FIRST so a failed insert never leaves partial debits.
        mv: MovementRecord = {
            "id": generate_secure_id("mv"),
            "user_id": auth.user_id,
            "space_id": space["id"],
            "date": tx_date,
            "type": "transfer",
            "desc": parsed.note or f"Transferencia {from_target['name']} → {to_target['name']}",
            "amount": amount_cop,
            "category": None,
            "account": from_target["name"],
            "payment_method": "account",
            "status": "paid",
            "source": to_target["name"],
            "external_ref": ext_ref,
            "idempotency_key": idem_key,
            "orig_currency": "USD" if is_usd else None,
            "orig_amount": parsed.amount if is_usd else None,
            "fx_rate": fx_val if is_usd else None,
        }
        created_mv = await store.create_movement(mv)
        prev_from: AccountRecord | None = None
        from_acct: AccountRecord | None = None
        prev_to: AccountRecord | None = None
        to_acct: AccountRecord | None = None
        try:
            prev_from, from_acct = await _adjust_or_materialize_account_balance(
                store,
                auth.user_id,
                space,
                from_target["name"],
                -amount_cop,
                tx_date,
                delta_usd=(-parsed.amount if is_usd else None),
                fx_rate=fx_val if is_usd else None,
            )
            prev_to, to_acct = await _adjust_or_materialize_account_balance(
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
                await _restore_account_snapshot(store, auth.user_id, prev_to, to_acct["id"])
            if from_acct is not None:
                await _restore_account_snapshot(store, auth.user_id, prev_from, from_acct["id"])
            await _safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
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

    # ── P3: Budgets Routes ──────────────────────────────────────────────────────

    @router.get("/budgets")
    async def list_budgets(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
            movement_type="expense",
            status="paid",
            limit=None,
        )
        spent_by_cat: dict[str, int] = {}
        for m in rows:
            if m.get("status") == "paid":
                cat = m.get("category") or "Otros"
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
                    "period": "cycle" if has_range else "month",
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertBudgetInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(budget_id).strip()
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = PatchBudgetInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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

    # ── P3: Recurring Routes ────────────────────────────────────────────────────

    @router.get("/recurring")
    async def list_recurring(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateRecurringInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = SkipRecurringInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        rec = await store.get_recurring(auth.user_id, clean_id)
        deleted = await store.delete_recurring(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Recurring item not found."}, 404, rate)
        # Clean up any orphan skip entries (`{rec_id}:YYYY-MM`) in the space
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(rec_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid recurring identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = PayRecurringInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        rec = await store.get_recurring(auth.user_id, clean_id)
        if not rec:
            return json_response({"ok": False, "error": "Recurring item not found."}, 404, rate)

        pay_date = parsed.date or current_iso_date()
        pay_amount = parsed.amount if parsed.amount is not None else float(rec["amount"])
        spaces = await store.list_spaces(auth.user_id)
        mv_inp = CreateMovementInput(
            space_id=rec["space_id"],
            date=pay_date,
            type="expense",
            amount=pay_amount,
            desc=rec["desc"],
            category=rec.get("category"),
            account=rec.get("account"),
            credit_card=rec.get("credit_card"),
            source="recurring",
            external_ref=f"recurring:{rec['id']}:{pay_date[:7]}",
            status="paid",
        )
        mv_status, created_mv, _, deduped, mv_err = await _create_single_movement_internal(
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

    # ── P3: FX Rates & Webhooks Routes ──────────────────────────────────────────

    @router.get("/fx")
    async def get_fx_rate(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        base = (request.query_params.get("base") or "USD").upper()
        quote_ccy = (request.query_params.get("quote") or "COP").upper()
        today = current_iso_date()
        rate_date = request.query_params.get("date") or today
        stored = await store.get_fx_rate(auth.user_id, rate_date, base, quote_ccy)
        if stored:
            return json_response(
                {
                    "ok": True,
                    "base": stored["base"],
                    "quote": stored["quote"],
                    "date": stored["rate_date"],
                    "requested_date": rate_date,
                    "as_of": stored["rate_date"],
                    "is_live_fallback": False,
                    "rate": float(stored["rate"]),
                    "source": stored.get("source", "manual"),
                },
                200,
                rate,
            )
        if rate_date < today:
            hist = await fetch_historical_fx_rate(rate_date, base, quote_ccy)
            if hist is not None:
                hist_rate, hist_src = hist
                return json_response(
                    {
                        "ok": True,
                        "base": base,
                        "quote": quote_ccy,
                        "date": rate_date,
                        "requested_date": rate_date,
                        "as_of": rate_date,
                        "is_live_fallback": False,
                        "rate": hist_rate,
                        "source": hist_src,
                    },
                    200,
                    rate,
                )
            return json_response(
                {
                    "ok": False,
                    "error": (
                        f"No historical FX rate available for {base}/{quote_ccy} on {rate_date}. "
                        "Pin one with POST /api/v1/fx."
                    ),
                },
                404,
                rate,
            )

        live_rate, src = await fetch_live_fx_rate(base, quote_ccy)
        return json_response(
            {
                "ok": True,
                "base": base,
                "quote": quote_ccy,
                "date": today,
                "requested_date": rate_date,
                "as_of": today,
                "is_live_fallback": rate_date != today,
                "rate": live_rate,
                "source": src,
            },
            200,
            rate,
        )

    @router.post("/fx")
    async def set_fx_rate(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateFxRateInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        fx_rec: FxRateRecord = {
            "user_id": auth.user_id,
            "rate_date": parsed.date,
            "base": parsed.base,
            "quote": parsed.quote,
            "rate": parsed.rate,
            "source": parsed.source,
        }
        saved = await store.upsert_fx_rate(fx_rec)
        return json_response(
            {
                "ok": True,
                "fx": {
                    "date": saved["rate_date"],
                    "base": saved["base"],
                    "quote": saved["quote"],
                    "rate": float(saved["rate"]),
                    "source": saved["source"],
                },
            },
            201,
            rate,
        )

    @router.get("/webhooks")
    async def list_webhooks(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        hooks = await store.list_webhooks(auth.user_id)
        return json_response({"ok": True, "webhooks": hooks}, 200, rate)

    @router.post("/webhooks")
    async def create_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateWebhookInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        hook: WebhookRecord = {
            "id": generate_secure_id("wh"),
            "user_id": auth.user_id,
            "url": parsed.url,
            "events": list(parsed.events),
            "active": True,
        }
        saved = await store.insert_webhook(hook)
        return json_response({"ok": True, "webhook": saved}, 201, rate)

    @router.delete("/webhooks/{webhook_id}")
    async def delete_webhook(
        webhook_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(webhook_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid webhook identifier."}, 400, rate)
        deleted = await store.delete_webhook(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Webhook not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    # ── Summary Route ───────────────────────────────────────────────────────────

    @router.get("/summary")
    async def monthly_summary(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        try:
            parsed = SummaryQuery.model_validate(dict(request.query_params))
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Invalid query parameters",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, parsed.space_id)
        if not space:
            return json_response(
                {"ok": False, "error": "Space not found for this user."}, 404, rate
            )

        cycle_day = space.get("cycle_start_day")
        cycle_param = parsed.cycle or parsed.cycle_ym
        has_explicit_range = bool(parsed.from_date or parsed.to_date)

        active_cycle_ym: str | None = None
        if has_explicit_range:
            start_d, end_d = parsed.from_date, parsed.to_date
            ym_out: str | None = None
        elif cycle_param:
            effective_day = int(cycle_day) if cycle_day else 10
            start_d, end_d = cycle_date_bounds(cycle_param, effective_day)
            active_cycle_ym = cycle_param
            ym_out = None
        elif parsed.ym:
            start_d, end_d = month_date_bounds(parsed.ym)
            ym_out = parsed.ym
        elif cycle_day and int(cycle_day) > 1:
            active_cycle_ym, start_d, end_d = active_cycle_bounds(
                int(cycle_day), current_iso_date()
            )
            ym_out = None
        else:
            ym_out = current_year_month()
            start_d, end_d = month_date_bounds(ym_out)

        rows, prior_rows, stored_accounts, stored_cards, stored_loans = await asyncio.gather(
            store.list_movements(
                auth.user_id,
                space_id=space["id"],
                from_date=start_d,
                to_date=end_d,
                limit=None,
            ),
            store.list_movements(
                auth.user_id,
                space_id=space["id"],
                before_date=start_d,
                status="paid",
                limit=None,
            )
            if start_d
            else asyncio.sleep(0, result=[]),
            store.list_accounts(auth.user_id, space["id"]),
            store.list_credit_cards(auth.user_id, space["id"]),
            store.list_loans(auth.user_id, space["id"]),
        )
        active = [m for m in rows if m.get("status") != "cancelled" and not m.get("deleted_at")]

        opening_balance = 0
        for pm in prior_rows:
            if pm.get("deleted_at") or pm.get("status") != "paid":
                continue
            pamt = int(pm.get("amount", 0))
            ptype = pm.get("type")
            if ptype == "income":
                opening_balance += pamt
            elif ptype in {"expense", "saving", "card_payment", "loan_payment"}:
                opening_balance -= pamt

        income = 0
        expense = 0
        saving = 0
        debt_payments = 0
        pending_income_count = 0
        pending_income_total = 0
        pending_expense_count = 0
        pending_expense_total = 0
        by_cat_map: dict[str, int] = {}
        by_account: dict[str, int] = {}
        by_credit_card: dict[str, int] = {}

        for m in active:
            amt = int(m.get("amount", 0))
            mtype = m.get("type")
            mstatus = m.get("status")

            if mstatus in {"pending", "planned"}:
                if mtype == "income":
                    pending_income_count += 1
                    pending_income_total += amt
                elif mtype in {"expense", "saving"}:
                    pending_expense_count += 1
                    pending_expense_total += amt
                continue

            if mstatus != "paid":
                continue
            if mtype == "income":
                income += amt
            elif mtype == "saving":
                saving += amt
            elif mtype == "expense":
                expense += amt
                cat = m.get("category") or "Otros"
                by_cat_map[cat] = by_cat_map.get(cat, 0) + amt
            elif mtype in {"card_payment", "loan_payment"}:
                debt_payments += amt
                continue
            else:
                continue

            if mtype in {"expense", "saving"}:
                if m.get("payment_method") == "credit_card":
                    card = m.get("account") or "Tarjeta de crédito"
                    by_credit_card[card] = by_credit_card.get(card, 0) + amt
                else:
                    acc = m.get("account") or "Sin cuenta"
                    by_account[acc] = by_account.get(acc, 0) + amt

        budgets = space.get("budgets") or {}
        by_category = []
        for cat, spent in sorted(by_cat_map.items(), key=lambda kv: kv[1], reverse=True):
            raw_cap = budgets.get(cat)
            cap = int(raw_cap) if isinstance(raw_cap, (int, float)) and raw_cap > 0 else None
            by_category.append(
                {
                    "category": cat,
                    "spent": spent,
                    "budget": cap,
                    "budget_pct": round((spent / cap) * 100) if cap else None,
                }
            )

        has_usd = any(
            (item.get("currency") or "COP").upper() == "USD"
            for item in [*stored_accounts, *stored_cards, *stored_loans]
        )
        fx_rate_used = (
            await _resolve_usd_cop_rate(store, auth.user_id, current_iso_date())
            if has_usd
            else None
        )

        def in_cop(amount: float, currency: str | None) -> float:
            if (currency or "COP").upper() == "USD" and fx_rate_used:
                return round(amount * fx_rate_used, 2)
            return round(amount, 2)

        debt_by_card = {
            c["name"]: in_cop(float(c.get("current_balance", 0)), c.get("currency"))
            for c in stored_cards
            if float(c.get("current_balance", 0)) > 0
        }
        debt_by_loan = {
            ln["name"]: in_cop(float(ln.get("balance", 0)), ln.get("currency"))
            for ln in stored_loans
            if float(ln.get("balance", 0)) > 0
        }
        scheduled_loan_payments: list[dict[str, Any]] = []
        for ln in stored_loans:
            if float(ln.get("balance", 0)) <= 0:
                continue
            for row in build_loan_schedule(ln):
                due_d = row.get("due_date")
                if row.get("status") != "pending" or not due_d:
                    continue
                if start_d and due_d < start_d:
                    continue
                if end_d and due_d > end_d:
                    continue
                scheduled_loan_payments.append(
                    {
                        "loan_id": ln["id"],
                        "loan_name": ln["name"],
                        "installment": row["installment"],
                        "due_date": due_d,
                        "amount": in_cop(float(row["amount"]), ln.get("currency")),
                    }
                )
        scheduled_loan_payments_total = round(
            sum(float(item["amount"]) for item in scheduled_loan_payments), 2
        )

        def _acct_balance_cop_raw(acct: AccountRecord) -> float:
            bal = float(acct.get("balance", 0))
            if str(acct.get("currency", "COP")).upper() == "USD" and fx_rate_used is not None:
                return bal * fx_rate_used
            return bal

        liquid_balance_by_currency: dict[str, float] = {}
        for acct in stored_accounts:
            cur = str(acct.get("currency", "COP")).upper()
            liquid_balance_by_currency[cur] = round(
                liquid_balance_by_currency.get(cur, 0.0) + float(acct.get("balance", 0)), 2
            )

        total_debt = round(sum(debt_by_card.values()) + sum(debt_by_loan.values()), 2)
        pockets_balance = round(
            sum(_acct_balance_cop_raw(a) for a in stored_accounts if a.get("type") == "pocket"),
            2,
        )
        savings_balance = round(
            sum(
                _acct_balance_cop_raw(a)
                for a in stored_accounts
                if a.get("type") in {"savings", "pocket"}
            ),
            2,
        )
        total_liquid_balance = round(sum(_acct_balance_cop_raw(a) for a in stored_accounts), 2)
        paid_committed = expense + saving + debt_payments
        committed = round(paid_committed + scheduled_loan_payments_total, 2)
        free_cash = round(income - committed, 2)
        projected_committed = round(committed + pending_expense_total, 2)
        projected_free_cash = round((income + pending_income_total) - projected_committed, 2)
        pending_count = pending_income_count + pending_expense_count
        pending_total = pending_expense_total

        summary = {
            "ym": ym_out,
            "cycle": active_cycle_ym,
            "cycle_start_day": cycle_day,
            "from": start_d,
            "to": end_d,
            "space_id": space["id"],
            "space_name": space["name"],
            "currency": "COP",
            "opening_balance": opening_balance,
            "income": income,
            "expense": expense,
            "saving": saving,
            "debt_payments": debt_payments,
            "paid_committed": paid_committed,
            "committed": committed,
            "available": income - expense - saving,
            "free_cash": free_cash,
            "closing_balance": round(opening_balance + (income - paid_committed), 2),
            "scheduled_loan_payments_count": len(scheduled_loan_payments),
            "scheduled_loan_payments_total": scheduled_loan_payments_total,
            "scheduled_loan_payments": scheduled_loan_payments,
            "projected_committed": projected_committed,
            "projected_free_cash": projected_free_cash,
            "movement_count": len(active),
            "pending_count": pending_count,
            "pending_total": pending_total,
            "pending_income_count": pending_income_count,
            "pending_income_total": pending_income_total,
            "pending_expense_count": pending_expense_count,
            "pending_expense_total": pending_expense_total,
            "by_category": by_category,
            "by_account": by_account,
            "by_credit_card": by_credit_card,
            "debt_by_card": debt_by_card,
            "debt_by_loan": debt_by_loan,
            "total_debt": total_debt,
            "savings_balance": savings_balance,
            "pockets_balance": pockets_balance,
            "total_liquid_balance": total_liquid_balance,
            "liquid_balance_by_currency": liquid_balance_by_currency,
            "fx_rate_used": fx_rate_used,
        }
        return json_response({"ok": True, "summary": summary}, 200, rate)

    # ── Movements Routes (with Idempotency, Batch & Incremental Sync) ──────────

    @router.get("/movements")
    async def list_movements(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        try:
            filters = ListMovementsQuery.model_validate(dict(request.query_params))
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Invalid query parameters",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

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
                m for m in rows if (m.get("payment_method") or "account") == filters.payment_method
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

        return json_response({"ok": True, "count": len(rows), "movements": rows}, 200, rate)

    @router.post("/movements/batch")
    async def batch_create_movements(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            batch = BatchMovementsInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        # Pre-validate every item in dry_run mode so invalid batches write zero rows.
        if not dry_run:
            for item in batch.items:
                pre_st, _, _, _, pre_err = await _create_single_movement_internal(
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
                st, mv, inst_list, deduped, err_msg = await _create_single_movement_internal(
                    store, auth.user_id, spaces, item, dry_run=dry_run
                )
                if err_msg:
                    for row in reversed(created_rows_for_rollback):
                        space = resolve_default_space(spaces, row.get("space_id"))
                        if space:
                            with contextlib.suppress(Exception):
                                await _apply_movement_balance_effect(
                                    store, auth.user_id, space, row, sign=-1
                                )
                        await _safe_hard_delete_movement(store, auth.user_id, row["id"])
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
                        await _apply_movement_balance_effect(
                            store, auth.user_id, space, row, sign=-1
                        )
                await _safe_hard_delete_movement(store, auth.user_id, row["id"])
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            inp = CreateMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )

        spaces = await store.list_spaces(auth.user_id)
        header_idem = request.headers.get("idempotency-key")
        mv_status, created, inst_list, deduped, mv_err = await _create_single_movement_internal(
            store, auth.user_id, spaces, inp, header_idempotency_key=header_idem, dry_run=dry_run
        )
        if mv_err:
            return json_response({"ok": False, "error": mv_err}, mv_status, rate)
        if not deduped and not dry_run:
            background_tasks.add_task(
                dispatch_webhooks, store, auth.user_id, "movement.created", dict(created)
            )
        payload: dict[str, Any] = {"ok": True, "movement": created}
        if dry_run:
            payload["dry_run"] = True
            payload["persisted"] = deduped
            payload["would_create"] = not deduped
        if deduped:
            payload["idempotent"] = True
        if inst_list is not None:
            plan = [
                {
                    "movement_id": m["id"],
                    "installment": (m.get("installments") or {}).get("index"),
                    "due_date": m.get("due_date"),
                    "amount": m.get("amount"),
                    "status": m.get("status"),
                }
                for m in inst_list
            ]
            payload["movement"] = {**created, "installment_plan": plan}
            payload["movements"] = inst_list
            payload["installment_plan"] = plan
        else:
            payload["movement"] = {**created, "installment_plan": None}
        return json_response(payload, mv_status, rate)

    @router.get("/movements/{movement_id}")
    async def get_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
        return json_response(
            {
                "ok": True,
                "movement": {**mv, "installment_plan": installment_plan},
                "installment_plan": installment_plan,
            },
            200,
            rate,
        )

    @router.put("/movements/{movement_id}")
    async def upsert_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            d = UpsertMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        spaces = await store.list_spaces(auth.user_id)
        space = resolve_default_space(spaces, d.space_id)
        if not space:
            return json_response({"ok": False, "error": "Space not found."}, 404, rate)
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
            "source": d.source,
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
        balance_fields = (
            "amount",
            "account",
            "payment_method",
            "type",
            "status",
            "orig_currency",
            "orig_amount",
            "fx_rate",
            "date",
        )
        if not before or before.get("deleted_at"):
            await _apply_movement_balance_effect(store, auth.user_id, space, saved)
        elif any(before.get(field) != saved.get(field) for field in balance_fields):
            await _apply_movement_balance_effect(store, auth.user_id, space, before, sign=-1)
            await _apply_movement_balance_effect(store, auth.user_id, space, saved)
        background_tasks.add_task(
            dispatch_webhooks, store, auth.user_id, "movement.updated", dict(saved)
        )
        return json_response({"ok": True, "movement": saved}, 200, rate)

    @router.patch("/movements/{movement_id}")
    async def patch_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(movement_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid movement identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpdateMovementInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
        before_mv = await store.get_movement(auth.user_id, clean_id)
        if not before_mv or before_mv.get("deleted_at"):
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        patch_data = parsed.model_dump(exclude_unset=True)
        effective_type = patch_data.get("type", before_mv.get("type"))
        if (
            effective_type == "expense"
            and "account" in patch_data
            and not str(patch_data.get("account") or "").strip()
        ):
            return json_response(
                {
                    "ok": False,
                    "error": ("Origin is required for expenses: account cannot be empty or null."),
                },
                400,
                rate,
            )
        if "amount" in patch_data and patch_data["amount"] != before_mv.get("amount"):
            # PATCH amounts are COP. Never reuse an old USD amount after an edit.
            patch_data.update(orig_currency=None, orig_amount=None)
        updated = await store.update_movement(auth.user_id, clean_id, patch_data)
        if not updated:
            return json_response({"ok": False, "error": "Movement not found."}, 404, rate)
        # Reconcile tracked account / credit card balances when status, amount, or account changes
        if any(
            before_mv.get(k) != updated.get(k)
            for k in ("status", "amount", "account", "payment_method", "type", "date")
        ):
            spaces = await store.list_spaces(auth.user_id)
            space = resolve_default_space(spaces, before_mv.get("space_id"))
            if space:
                await _apply_movement_balance_effect(store, auth.user_id, space, before_mv, sign=-1)
                await _apply_movement_balance_effect(store, auth.user_id, space, updated, sign=1)
        background_tasks.add_task(
            dispatch_webhooks, store, auth.user_id, "movement.updated", dict(updated)
        )
        return json_response({"ok": True, "movement": updated}, 200, rate)

    @router.delete("/movements/{movement_id}")
    async def delete_movement(
        movement_id: str, request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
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
                await _apply_movement_balance_effect(store, auth.user_id, space, before_mv, sign=-1)
        background_tasks.add_task(
            dispatch_webhooks, store, auth.user_id, "movement.deleted", {"id": clean_id}
        )
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    # ── Goals Routes ────────────────────────────────────────────────────────────

    @router.get("/goals")
    async def list_goals(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks)
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)

        goals = await store.list_goals(auth.user_id, raw_space)
        saving_movs = await store.list_movements(
            auth.user_id, space_id=raw_space, movement_type="saving", limit=None
        )
        saved_by_goal: dict[str, int] = {}
        pending_by_goal: dict[str, int] = {}
        for m in saving_movs:
            gid = m.get("goal_id")
            if not gid:
                continue
            st = m.get("status")
            if st == "paid":
                saved_by_goal[gid] = saved_by_goal.get(gid, 0) + int(m.get("amount", 0))
            elif st in {"pending", "planned"}:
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = CreateGoalInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        ok, body, status, msg = await read_bounded_json_body(request)
        if not ok:
            return json_response({"ok": False, "error": msg}, status, rate)
        try:
            parsed = UpsertGoalInput.model_validate(body)
        except ValidationError as exc:
            return json_response(
                {
                    "ok": False,
                    "error": "Validation failed",
                    "details": format_validation_errors(exc),
                },
                400,
                rate,
            )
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
        rate = _get_rate(request)
        auth, store, err = await _auth(request, background_tasks, required_scope="write")
        if err or not auth or not store:
            return err or _store_unavailable(rate)
        clean_id = unquote(goal_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid goal identifier."}, 400, rate)
        deleted = await store.delete_goal(auth.user_id, clean_id)
        if not deleted:
            return json_response({"ok": False, "error": "Goal not found."}, 404, rate)
        return json_response({"ok": True, "deleted_id": clean_id}, 200, rate)

    return router
