from __future__ import annotations

import contextlib
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from app.api.dependencies import auth_guard, get_rate, parse_json_body, store_unavailable, today_iso
from app.api.finance_helpers import build_loan_schedule, enrich_loan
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
    resolve_default_space,
    restore_account_snapshot,
    safe_hard_delete_movement,
)
from app.types import AccountRecord, LoanRecord, MovementRecord
from app.validation.schemas import (
    CreateLoanInput,
    PayLoanInput,
    UpdateLoanInput,
    is_safe_id,
)


def create_loans_router() -> APIRouter:
    router = APIRouter()

    @router.get("/loans")
    async def list_loans(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
        raw_space = request.query_params.get("space_id")
        if raw_space and not is_safe_id(raw_space):
            return json_response({"ok": False, "error": "Invalid space_id parameter."}, 400, rate)
        loans = await store.list_loans(auth.user_id, raw_space)
        return json_response({"ok": True, "loans": [enrich_loan(ln) for ln in loans]}, 200, rate)

    @router.post("/loans")
    async def create_loan(request: Request, background_tasks: BackgroundTasks) -> Response:
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        parsed, parse_err = await parse_json_body(request, CreateLoanInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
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
            "disbursement_date": parsed.disbursement_date,
            "interest_basis": parsed.interest_basis,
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, UpdateLoanInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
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
        if "disbursement_date" in fields:
            updated["disbursement_date"] = parsed.disbursement_date
        if "interest_basis" in fields and parsed.interest_basis is not None:
            updated["interest_basis"] = parsed.interest_basis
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(request, background_tasks)
        if err or not auth or not store:
            return err or store_unavailable(rate)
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
        rate = get_rate(request)
        auth, store, err = await auth_guard(
            request, background_tasks, required_scope=ApiScope.WRITE
        )
        if err or not auth or not store:
            return err or store_unavailable(rate)
        clean_id = unquote(loan_id)
        if not is_safe_id(clean_id):
            return json_response({"ok": False, "error": "Invalid loan identifier."}, 400, rate)
        parsed, parse_err = await parse_json_body(request, PayLoanInput, rate)
        if parse_err or parsed is None:
            return parse_err or store_unavailable(rate)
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
        pay_date = parsed.date or today_iso()
        usd_loan = (loan.get("currency") or CurrencyCode.COP).upper() == CurrencyCode.USD
        loan_fx = await resolve_usd_cop_rate(store, auth.user_id, pay_date) if usd_loan else None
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
            "type": MovementType.LOAN_PAYMENT,
            "desc": f"{'Abono extra' if parsed.extra else 'Cuota'} préstamo {loan['name']}",
            "amount": amount_cop,
            "orig_currency": CurrencyCode.USD if usd_loan else None,
            "orig_amount": parsed.amount if usd_loan else None,
            "fx_rate": loan_fx,
            "category": None,
            "account": parsed.account,
            "payment_method": PaymentMethod.ACCOUNT,
            "status": MovementStatus.PAID,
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
            prev_acct, saved_acct = await adjust_or_materialize_account_balance(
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
                await restore_account_snapshot(store, auth.user_id, prev_acct, saved_acct["id"])
            if saved_loan is not None:
                with contextlib.suppress(Exception):
                    await store.upsert_loan(prev_loan)
            await safe_hard_delete_movement(store, auth.user_id, created_mv["id"])
            raise
        return json_response(
            {"ok": True, "loan": enrich_loan(saved_loan), "movement": created_mv}, 201, rate
        )

    return router
