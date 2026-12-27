from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from app.domain.enums import (
    DEFAULT_CATEGORY_NAME,
    AccountType,
    CurrencyCode,
    InterestBasis,
    MovementStatus,
    WebhookEvent,
)
from app.security.guardrails import validate_public_https_url
from app.types import (
    AccountRecord,
    CreditCardRecord,
    LoanRecord,
    RecurringRecord,
    SpaceRecord,
    WebhookStore,
)


def normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return stripped.lower().strip()


def slugify_id(prefix: str, name: str) -> str:
    norm = normalize_text(name)
    slug = re.sub(r"[^a-z0-9]+", "_", norm).strip("_") or "item"
    return f"{prefix}_{slug[:48]}"


def add_months_date(iso_date: str, months: int, preferred_day: int | None = None) -> str:
    y_str, m_str, d_str = iso_date.split("-")
    year, month, day = int(y_str), int(m_str), preferred_day or int(d_str)
    total_months = (year * 12 + (month - 1)) + months
    next_year = total_months // 12
    next_month = (total_months % 12) + 1
    max_day = calendar.monthrange(next_year, next_month)[1]
    clamped_day = min(day, max_day)
    return f"{next_year:04d}-{next_month:02d}-{clamped_day:02d}"


def add_months_ym(ym: str, months: int, day: int = 1) -> str:
    return add_months_date(f"{ym}-{day:02d}", months, preferred_day=day)


def cycle_date_bounds(cycle_ym: str, cycle_start_day: int) -> tuple[str, str]:
    """Returns inclusive (start, end) dates for a billing cycle starting on cycle_start_day of cycle_ym."""
    y_str, m_str = cycle_ym.split("-")
    year, month = int(y_str), int(m_str)
    clamped_start = min(cycle_start_day, calendar.monthrange(year, month)[1])
    start_iso = f"{year:04d}-{month:02d}-{clamped_start:02d}"
    if cycle_start_day <= 1:
        end_day = calendar.monthrange(year, month)[1]
        return start_iso, f"{year:04d}-{month:02d}-{end_day:02d}"
    next_start_iso = add_months_date(start_iso, 1, preferred_day=cycle_start_day)
    end_dt = datetime.fromisoformat(next_start_iso) - timedelta(days=1)
    return start_iso, end_dt.strftime("%Y-%m-%d")


def active_cycle_bounds(cycle_start_day: int, today_iso: str) -> tuple[str, str, str]:
    """Returns (cycle_ym, start_date, end_date) for the billing cycle containing today_iso."""
    y_str, m_str, d_str = today_iso.split("-")
    year, month, day = int(y_str), int(m_str), int(d_str)
    if day >= cycle_start_day:
        cycle_ym = f"{year:04d}-{month:02d}"
    else:
        prev_month_iso = add_months_date(f"{year:04d}-{month:02d}-01", -1, preferred_day=1)
        cycle_ym = prev_month_iso[:7]
    start_d, end_d = cycle_date_bounds(cycle_ym, cycle_start_day)
    return cycle_ym, start_d, end_d


def solve_implied_monthly_rate(principal: float, cuota: float, term: int) -> float:
    """Solves monthly interest rate r > 0 such that principal * r / (1 - (1+r)^-term) == cuota."""
    if principal <= 0 or cuota <= 0 or term <= 1 or cuota * term <= principal:
        return 0.0
    low, high = 0.0, 1.0  # 0% to 100% monthly
    for _ in range(50):
        mid = (low + high) / 2.0
        if mid <= 1e-12:
            low = mid
            continue
        est = principal * (mid * (1.0 + mid) ** term) / ((1.0 + mid) ** term - 1.0)
        if est < cuota:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def compute_next_recurring_due_date(
    day: int,
    last_paid_date: str | None,
    skipped_yms: set[str] | None = None,
) -> str:
    now = datetime.now(UTC)
    max_this = calendar.monthrange(now.year, now.month)[1]
    candidate = f"{now.year:04d}-{now.month:02d}-{min(day, max_this):02d}"
    skipped = skipped_yms or set()
    for _ in range(24):
        cand_ym = candidate[:7]
        already_paid = bool(last_paid_date and last_paid_date[:7] >= cand_ym)
        if not already_paid and cand_ym not in skipped:
            return candidate
        candidate = add_months_date(candidate, 1, preferred_day=day)
    return candidate


def build_loan_schedule(loan: LoanRecord) -> list[dict[str, Any]]:
    principal = float(loan.get("principal", 0))
    raw_term = loan.get("term_months")
    if raw_term is None or int(raw_term) <= 0:
        return []
    term = int(raw_term)
    annual_rate = loan.get("annual_rate")
    raw_cuota = loan.get("cuota")
    # Colombian EA -> monthly effective rate: (1 + EA)^(1/12) - 1; infer implied rate if omitted
    if annual_rate is not None and float(annual_rate) > 0:
        monthly_rate = (1.0 + float(annual_rate) / 100.0) ** (1.0 / 12.0) - 1.0
    elif raw_cuota is not None and float(raw_cuota) * term > principal:
        monthly_rate = solve_implied_monthly_rate(principal, float(raw_cuota), term)
    else:
        monthly_rate = 0.0

    if raw_cuota is not None and float(raw_cuota) > 0:
        cuota = float(raw_cuota)
    elif monthly_rate > 0:
        cuota = round(
            principal
            * (monthly_rate * (1 + monthly_rate) ** term)
            / ((1 + monthly_rate) ** term - 1),
            2,
        )
    else:
        cuota = round(principal / term, 2)

    first_due = loan.get("first_due_date")
    disbursement_date = loan.get("disbursement_date")
    interest_basis = str(loan.get("interest_basis") or InterestBasis.EQUAL_MONTHS)
    use_calendar_days = (
        interest_basis == InterestBasis.CALENDAR_DAYS
        and first_due is not None
        and annual_rate is not None
        and float(annual_rate) > 0
    )
    pay_day = loan.get("payment_day")
    paid_count = int(loan.get("paid_count", 0))

    remaining = principal
    schedule: list[dict[str, Any]] = []
    prev_due_iso: str | None = None
    for idx in range(term):
        due_date: str | None = (
            add_months_date(
                first_due,
                idx,
                preferred_day=int(pay_day) if pay_day is not None else None,
            )
            if first_due
            else None
        )
        period_days: int | None = None
        period_rate_val = monthly_rate
        if use_calendar_days and due_date is not None:
            if idx == 0:
                ref_start = (
                    disbursement_date
                    if disbursement_date
                    else add_months_date(
                        due_date, -1, preferred_day=int(pay_day) if pay_day is not None else None
                    )
                )
            else:
                ref_start = prev_due_iso or add_months_date(
                    due_date, -1, preferred_day=int(pay_day) if pay_day is not None else None
                )
            period_days = max(
                1, (date.fromisoformat(due_date) - date.fromisoformat(ref_start)).days
            )
            period_rate_val = (1.0 + float(annual_rate) / 100.0) ** (period_days / 365.0) - 1.0  # type: ignore[arg-type]
        interest = round(remaining * period_rate_val, 2) if period_rate_val > 0 else 0.0
        principal_part = round(min(remaining, max(0.0, cuota - interest)), 2)
        if idx == term - 1 and remaining > 0:
            principal_part = round(remaining, 2)
        payment_total = round(principal_part + interest, 2)
        remaining = round(max(0.0, remaining - principal_part), 2)
        row: dict[str, Any] = {
            "installment": idx + 1,
            "due_date": due_date,
            "amount": payment_total,
            "interest": interest,
            "principal": principal_part,
            "balance": remaining,
            "status": MovementStatus.PAID if idx < paid_count else MovementStatus.PENDING,
        }
        if period_days is not None:
            row["days"] = period_days
            row["rate_pct"] = round(period_rate_val * 100.0, 5)
        schedule.append(row)
        prev_due_iso = due_date
    return schedule


def enrich_loan(loan: LoanRecord) -> dict[str, Any]:
    paid_count = int(loan.get("paid_count", 0))
    raw_term = loan.get("term_months")
    term = int(raw_term) if raw_term is not None else None
    balance = float(loan.get("balance", 0))
    remaining_installments = (
        max(0, term - paid_count) if (term is not None and balance > 0) else None
    )
    first_due = loan.get("first_due_date")
    pay_day = loan.get("payment_day")
    next_due: str | None = None
    if first_due and balance > 0 and (term is None or paid_count < term):
        next_due = add_months_date(
            first_due,
            paid_count,
            preferred_day=int(pay_day) if pay_day is not None else None,
        )
    annual_rate = loan.get("annual_rate")
    monthly_rate_pct = (
        round(((1.0 + float(annual_rate) / 100.0) ** (1.0 / 12.0) - 1.0) * 100.0, 4)
        if annual_rate is not None
        else None
    )
    raw_cuota = loan.get("cuota")
    return {
        "id": loan["id"],
        "space_id": loan.get("space_id"),
        "name": loan["name"],
        "principal": float(loan.get("principal", 0)),
        "balance": balance,
        "outstanding": balance,
        "currency": loan.get("currency", CurrencyCode.COP),
        "annual_rate": float(annual_rate) if annual_rate is not None else None,
        "monthly_rate_pct": monthly_rate_pct,
        "cuota": float(raw_cuota) if raw_cuota is not None else None,
        "first_due_date": first_due,
        "disbursement_date": loan.get("disbursement_date"),
        "interest_basis": loan.get("interest_basis") or InterestBasis.EQUAL_MONTHS,
        "next_due_date": next_due,
        "next_due": next_due,
        "paid_count": paid_count,
        "remaining_installments": remaining_installments,
        "term_months": term,
        "payment_day": int(pay_day) if pay_day is not None else None,
        "account": loan.get("account"),
        "notes": loan.get("notes"),
    }


def merge_space_accounts(
    space: SpaceRecord, stored: list[AccountRecord], user_id: str
) -> list[dict[str, Any]]:
    by_norm: dict[str, AccountRecord] = {normalize_text(a["name"]): a for a in stored}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for name in space.get("accounts") or []:
        key = normalize_text(name)
        seen.add(key)
        rec = by_norm.get(key)
        if rec:
            merged.append(format_account(rec))
        else:
            merged.append(
                {
                    "id": slugify_id("acc", name),
                    "space_id": space["id"],
                    "name": name,
                    "type": AccountType.BANK,
                    "currency": CurrencyCode.COP,
                    "balance": 0.0,
                    "annual_rate": None,
                    "estimated_monthly_yield": None,
                    "balance_as_of": None,
                }
            )

    for rec in stored:
        key = normalize_text(rec["name"])
        if key not in seen:
            merged.append(format_account(rec))
    return merged


def _compute_monthly_yield(balance: float, annual_rate: float | None) -> float | None:
    if annual_rate is None:
        return None
    rate = float(annual_rate)
    if rate <= 0 or balance <= 0:
        return 0.0
    monthly_rate = (1.0 + rate / 100.0) ** (1.0 / 12.0) - 1.0
    return float(round(balance * monthly_rate, 2))


def format_account(rec: AccountRecord) -> dict[str, Any]:
    balance = float(rec.get("balance", 0))
    raw_rate = rec.get("annual_rate")
    annual_rate = float(raw_rate) if raw_rate is not None else None
    return {
        "id": rec["id"],
        "space_id": rec.get("space_id"),
        "name": rec["name"],
        "type": rec.get("type", AccountType.BANK),
        "currency": rec.get("currency", CurrencyCode.COP),
        "balance": balance,
        "annual_rate": annual_rate,
        "estimated_monthly_yield": _compute_monthly_yield(balance, annual_rate),
        "excluded": bool(rec.get("excluded", False)),
        "notes": rec.get("notes"),
        "earmarked_loan_id": rec.get("earmarked_loan_id"),
        "balance_as_of": rec.get("balance_as_of"),
    }


def merge_space_credit_cards(
    space: SpaceRecord, stored: list[CreditCardRecord]
) -> list[dict[str, Any]]:
    by_norm: dict[str, CreditCardRecord] = {normalize_text(c["name"]): c for c in stored}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for name in space.get("credit_cards") or []:
        key = normalize_text(name)
        seen.add(key)
        rec = by_norm.get(key)
        if rec:
            merged.append(format_credit_card(rec))
        else:
            merged.append(
                {
                    "id": slugify_id("cc", name),
                    "space_id": space["id"],
                    "name": name,
                    "limit": 0.0,
                    "statement_balance": 0.0,
                    "current_balance": 0.0,
                    "cut_day": None,
                    "due_day": None,
                    "minimum_payment": 0.0,
                    "annual_rate": None,
                    "currency": CurrencyCode.COP,
                }
            )

    for rec in stored:
        key = normalize_text(rec["name"])
        if key not in seen:
            merged.append(format_credit_card(rec))
    return merged


def format_credit_card(rec: CreditCardRecord) -> dict[str, Any]:
    raw_rate = rec.get("annual_rate")
    return {
        "id": rec["id"],
        "space_id": rec.get("space_id"),
        "name": rec["name"],
        "limit": float(rec.get("credit_limit", 0)),
        "statement_balance": float(rec.get("statement_balance", 0)),
        "current_balance": float(rec.get("current_balance", 0)),
        "cut_day": rec.get("cut_day"),
        "due_day": rec.get("due_day"),
        "minimum_payment": float(rec.get("minimum_payment", 0)),
        "annual_rate": float(raw_rate) if raw_rate is not None else None,
        "currency": rec.get("currency", CurrencyCode.COP),
    }


def format_recurring(rec: RecurringRecord, skipped_yms: set[str] | None = None) -> dict[str, Any]:
    next_due = compute_next_recurring_due_date(
        int(rec.get("day", 1)), rec.get("last_paid_date"), skipped_yms=skipped_yms
    )
    return {
        "id": rec["id"],
        "space_id": rec.get("space_id"),
        "desc": rec["desc"],
        "amount": float(rec.get("amount", 0)),
        "category": rec.get("category", DEFAULT_CATEGORY_NAME),
        "account": rec.get("account"),
        "credit_card": rec.get("credit_card"),
        "day": int(rec.get("day", 1)),
        "active": bool(rec.get("active", True)),
        "last_paid_date": rec.get("last_paid_date"),
        "next_due_date": next_due,
        "skipped_yms": sorted(skipped_yms) if skipped_yms else [],
    }


async def dispatch_webhooks(
    store: WebhookStore, user_id: str, event: WebhookEvent | str, payload: dict[str, Any]
) -> None:
    try:
        hooks = await store.list_webhooks(user_id)
    except Exception:
        return
    matching = [h for h in hooks if h.get("active", True) and event in (h.get("events") or [])]
    if not matching:
        return
    body = {"event": event, "timestamp": datetime.now(UTC).isoformat(), "data": payload}
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        for hook in matching:
            try:
                safe_url = validate_public_https_url(hook["url"])
                await client.post(safe_url, json=body)
            except Exception:
                continue
