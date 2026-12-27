from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import (
    auth_guard,
    get_rate,
    parse_query_model,
    store_unavailable,
    today_iso,
)
from app.api.finance_helpers import (
    active_cycle_bounds,
    build_loan_schedule,
    cycle_date_bounds,
    normalize_text,
)
from app.data.supabase_store import month_date_bounds
from app.domain.enums import (
    DEFAULT_CATEGORY_NAME,
    DEFAULT_FALLBACK_CREDIT_CARD,
    OPEN_PENDING_STATUSES,
    SAVINGS_ACCOUNT_TYPES,
    AccountType,
    CurrencyCode,
    MovementStatus,
    MovementType,
    PaymentMethod,
)
from app.security.guardrails import json_response
from app.services.fx_service import resolve_usd_cop_rate
from app.services.ledger_service import resolve_default_space
from app.types import AccountRecord
from app.validation.schemas import SummaryQuery, current_year_month


def create_summary_router() -> APIRouter:
    router = APIRouter()

    @router.get("/summary")
    async def monthly_summary(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = parse_query_model(request, SummaryQuery, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)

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
            active_cycle_ym, start_d, end_d = active_cycle_bounds(int(cycle_day), today_iso())
            ym_out = None
        else:
            ym_out = current_year_month()
            start_d, end_d = month_date_bounds(ym_out)

        (
            rows,
            prior_rows,
            all_space_pending_rows,
            stored_accounts,
            stored_cards,
            stored_loans,
        ) = await asyncio.gather(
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
                status=MovementStatus.PAID,
                limit=None,
            )
            if start_d
            else asyncio.sleep(0, result=[]),
            store.list_movements(
                auth.user_id,
                space_id=space["id"],
                status=MovementStatus.PENDING,
                limit=None,
            ),
            store.list_accounts(auth.user_id, space["id"]),
            store.list_credit_cards(auth.user_id, space["id"]),
            store.list_loans(auth.user_id, space["id"]),
        )
        active = [
            m
            for m in rows
            if m.get("status") != MovementStatus.CANCELLED and not m.get("deleted_at")
        ]

        opening_balance = 0
        for pm in prior_rows:
            if pm.get("deleted_at") or pm.get("status") != MovementStatus.PAID:
                continue
            pamt = int(pm.get("amount", 0))
            ptype = pm.get("type")
            if ptype == MovementType.INCOME:
                opening_balance += pamt
            elif ptype in {
                MovementType.EXPENSE,
                MovementType.SAVING,
                MovementType.CARD_PAYMENT,
                MovementType.LOAN_PAYMENT,
            }:
                opening_balance -= pamt

        income = 0
        expense = 0
        saving = 0
        debt_payments = 0
        adjustments_net = 0.0
        pending_income_count = 0
        pending_income_total = 0
        pending_expense_count = 0
        pending_expense_total = 0
        pending_saving_total = 0
        by_cat_map: dict[str, int] = {}
        by_account: dict[str, int] = {}
        by_credit_card: dict[str, int] = {}

        for m in active:
            amt = int(m.get("amount", 0))
            mtype = m.get("type")
            mstatus = m.get("status")

            if mstatus in OPEN_PENDING_STATUSES:
                if mtype == MovementType.INCOME:
                    pending_income_count += 1
                    pending_income_total += amt
                elif mtype == MovementType.EXPENSE:
                    pending_expense_count += 1
                    pending_expense_total += amt
                elif mtype == MovementType.SAVING:
                    pending_saving_total += amt
                continue

            if mstatus != MovementStatus.PAID:
                continue
            if mtype == MovementType.INCOME:
                income += amt
            elif mtype == MovementType.SAVING:
                saving += amt
            elif mtype == MovementType.EXPENSE:
                expense += amt
                cat = m.get("category") or DEFAULT_CATEGORY_NAME
                by_cat_map[cat] = by_cat_map.get(cat, 0) + amt
            elif mtype in {MovementType.CARD_PAYMENT, MovementType.LOAN_PAYMENT}:
                debt_payments += amt
                continue
            elif mtype == MovementType.ADJUSTMENT:
                inst = m.get("installments")
                signed_adj = (
                    float(inst["_gv_adj_delta"])
                    if isinstance(inst, dict) and "_gv_adj_delta" in inst
                    else float(amt)
                )
                adjustments_net += signed_adj
                continue
            else:
                continue

            if mtype in {MovementType.EXPENSE, MovementType.SAVING}:
                if m.get("payment_method") == PaymentMethod.CREDIT_CARD:
                    card = m.get("account") or DEFAULT_FALLBACK_CREDIT_CARD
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
            (item.get("currency") or CurrencyCode.COP).upper() == CurrencyCode.USD
            for item in [*stored_accounts, *stored_cards, *stored_loans]
        )
        fx_rate_used = (
            await resolve_usd_cop_rate(store, auth.user_id, today_iso()) if has_usd else None
        )

        def in_cop(amount: float, currency: str | None) -> float:
            if (currency or CurrencyCode.COP).upper() == CurrencyCode.USD and fx_rate_used:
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
                if row.get("status") != MovementStatus.PENDING or not due_d:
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
            if (
                str(acct.get("currency", CurrencyCode.COP)).upper() == CurrencyCode.USD
                and fx_rate_used is not None
            ):
                return bal * fx_rate_used
            return bal

        included_accounts = [a for a in stored_accounts if not a.get("excluded")]
        excluded_accounts = [a for a in stored_accounts if a.get("excluded")]

        liquid_balance_by_currency: dict[str, float] = {}
        for acct in included_accounts:
            cur = str(acct.get("currency", CurrencyCode.COP)).upper()
            liquid_balance_by_currency[cur] = round(
                liquid_balance_by_currency.get(cur, 0.0) + float(acct.get("balance", 0)), 2
            )

        total_debt = round(sum(debt_by_card.values()) + sum(debt_by_loan.values()), 2)
        pockets_balance = round(
            sum(
                _acct_balance_cop_raw(a)
                for a in included_accounts
                if a.get("type") == AccountType.POCKET
            ),
            2,
        )
        savings_balance = round(
            sum(
                _acct_balance_cop_raw(a)
                for a in included_accounts
                if a.get("type") in SAVINGS_ACCOUNT_TYPES
            ),
            2,
        )
        total_liquid_balance = round(sum(_acct_balance_cop_raw(a) for a in included_accounts), 2)
        excluded_balance = round(sum(_acct_balance_cop_raw(a) for a in excluded_accounts), 2)
        credit_cards_debt_total = round(sum(debt_by_card.values()), 2)

        # Open pending expenses outside the current cycle (e.g. dated after cycle end)
        upcoming_pending_expense_total = 0
        for pm in all_space_pending_rows:
            if pm.get("deleted_at") or pm.get("type") != MovementType.EXPENSE:
                continue
            if pm.get("status") not in OPEN_PENDING_STATUSES:
                continue
            pdate = str(pm.get("date") or "")[:10]
            if end_d and pdate > end_d:
                upcoming_pending_expense_total += int(pm.get("amount", 0))
        all_pending_expense_total = pending_expense_total + upcoming_pending_expense_total

        # Savings pockets that back a specific loan installment already left the spendable
        # pool via savings_balance, so that installment must not be subtracted a second time.
        loan_ref_to_id: dict[str, str] = {}
        for ln in stored_loans:
            loan_ref_to_id[str(ln["id"])] = str(ln["id"])
            loan_ref_to_id[normalize_text(str(ln["name"]))] = str(ln["id"])
        earmarked_by_loan: dict[str, float] = {}
        unassigned_cuota_pool = 0.0
        for acct in included_accounts:
            if acct.get("type") not in SAVINGS_ACCOUNT_TYPES:
                continue
            bal_cop = max(0.0, _acct_balance_cop_raw(acct))
            ref = str(acct.get("earmarked_loan_id") or "").strip()
            if ref:
                if normalize_text(ref) in {"none", "__none__"}:
                    continue
                target_loan = loan_ref_to_id.get(ref) or loan_ref_to_id.get(normalize_text(ref))
                if target_loan:
                    earmarked_by_loan[target_loan] = (
                        earmarked_by_loan.get(target_loan, 0.0) + bal_cop
                    )
            else:
                tokens = re.split(r"[^a-z0-9]+", normalize_text(str(acct.get("name") or "")))
                if "cuota" in tokens:
                    unassigned_cuota_pool += bal_cop

        due_by_loan: dict[str, float] = {}
        for item in scheduled_loan_payments:
            lid = str(item["loan_id"])
            due_by_loan[lid] = due_by_loan.get(lid, 0.0) + float(item["amount"])

        covered_total = 0.0
        remaining_pool = unassigned_cuota_pool
        for lid, due in due_by_loan.items():
            explicit_cov = min(due, earmarked_by_loan.get(lid, 0.0))
            still_due = max(0.0, due - explicit_cov)
            pool_cov = min(still_due, remaining_pool)
            remaining_pool -= pool_cov
            covered_total += explicit_cov + pool_cov

        savings_earmarked_for_loans = round(covered_total, 2)
        uncovered_loan_payments_total = round(
            max(0.0, scheduled_loan_payments_total - savings_earmarked_for_loans), 2
        )
        real_available = round(
            (total_liquid_balance - savings_balance)
            - pending_expense_total
            - uncovered_loan_payments_total
            - credit_cards_debt_total,
            2,
        )

        paid_committed = expense + saving + debt_payments
        committed = round(paid_committed + scheduled_loan_payments_total, 2)
        free_cash = round(income - committed, 2)
        projected_committed = round(committed + pending_expense_total + pending_saving_total, 2)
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
            "currency": CurrencyCode.COP,
            "opening_balance": opening_balance,
            "income": income,
            "expense": expense,
            "saving": saving,
            "debt_payments": debt_payments,
            "adjustments_net": round(adjustments_net, 2),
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
            "pending_saving_total": pending_saving_total,
            "upcoming_pending_expense_total": upcoming_pending_expense_total,
            "all_pending_expense_total": all_pending_expense_total,
            "credit_cards_debt_total": credit_cards_debt_total,
            "savings_earmarked_for_loans": savings_earmarked_for_loans,
            "uncovered_loan_payments_total": uncovered_loan_payments_total,
            "real_available": real_available,
            "by_category": by_category,
            "by_account": by_account,
            "by_credit_card": by_credit_card,
            "debt_by_card": debt_by_card,
            "debt_by_loan": debt_by_loan,
            "total_debt": total_debt,
            "savings_balance": savings_balance,
            "pockets_balance": pockets_balance,
            "total_liquid_balance": total_liquid_balance,
            "excluded_balance": excluded_balance,
            "liquid_balance_by_currency": liquid_balance_by_currency,
            "fx_rate_used": fx_rate_used,
        }
        return json_response({"ok": True, "summary": summary}, 200, rate)

    return router
