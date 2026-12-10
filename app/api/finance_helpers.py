from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any

import httpx

from app.types import (
    AccountRecord,
    CreditCardRecord,
    GoldVaultStore,
    LoanRecord,
    RecurringRecord,
    SpaceRecord,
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
    term = max(1, int(loan.get("term_months", 1)))
    cuota = float(loan.get("cuota", 0))
    annual_rate = loan.get("annual_rate")
    monthly_rate = (float(annual_rate) / 100.0 / 12.0) if annual_rate else 0.0
    first_due = str(loan.get("first_due_date", "2026-01-01"))
    pay_day = int(loan.get("payment_day", 1))
    paid_count = int(loan.get("paid_count", 0))

    remaining = principal
    schedule: list[dict[str, Any]] = []
    for idx in range(term):
        due_date = add_months_date(first_due, idx, preferred_day=pay_day)
        interest = round(remaining * monthly_rate, 2) if monthly_rate > 0 else 0.0
        principal_part = round(min(remaining, max(0.0, cuota - interest)), 2)
        if idx == term - 1 and remaining > 0:
            principal_part = round(remaining, 2)
        payment_total = round(principal_part + interest, 2)
        remaining = round(max(0.0, remaining - principal_part), 2)
        schedule.append(
            {
                "installment": idx + 1,
                "due_date": due_date,
                "amount": payment_total,
                "interest": interest,
                "principal": principal_part,
                "balance": remaining,
                "status": "paid" if idx < paid_count else "pending",
            }
        )
    return schedule


def enrich_loan(loan: LoanRecord) -> dict[str, Any]:
    paid_count = int(loan.get("paid_count", 0))
    term = int(loan.get("term_months", 1))
    balance = float(loan.get("balance", 0))
    remaining_installments = max(0, term - paid_count) if balance > 0 else 0
    next_due: str | None = None
    if balance > 0 and paid_count < term:
        next_due = add_months_date(
            str(loan.get("first_due_date", "2026-01-01")),
            paid_count,
            preferred_day=int(loan.get("payment_day", 1)),
        )
    return {
        "id": loan["id"],
        "space_id": loan.get("space_id"),
        "name": loan["name"],
        "principal": float(loan.get("principal", 0)),
        "balance": balance,
        "outstanding": balance,
        "currency": loan.get("currency", "COP"),
        "annual_rate": loan.get("annual_rate"),
        "cuota": float(loan.get("cuota", 0)),
        "next_due_date": next_due,
        "next_due": next_due,
        "paid_count": paid_count,
        "remaining_installments": remaining_installments,
        "term_months": term,
        "payment_day": int(loan.get("payment_day", 1)),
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
                    "type": "bank",
                    "currency": "COP",
                    "balance": 0.0,
                    "balance_as_of": None,
                }
            )

    for rec in stored:
        key = normalize_text(rec["name"])
        if key not in seen:
            merged.append(format_account(rec))
    return merged


def format_account(rec: AccountRecord) -> dict[str, Any]:
    return {
        "id": rec["id"],
        "space_id": rec.get("space_id"),
        "name": rec["name"],
        "type": rec.get("type", "bank"),
        "currency": rec.get("currency", "COP"),
        "balance": float(rec.get("balance", 0)),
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
                    "currency": "COP",
                }
            )

    for rec in stored:
        key = normalize_text(rec["name"])
        if key not in seen:
            merged.append(format_credit_card(rec))
    return merged


def format_credit_card(rec: CreditCardRecord) -> dict[str, Any]:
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
        "currency": rec.get("currency", "COP"),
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
        "category": rec.get("category", "Otros"),
        "account": rec.get("account"),
        "credit_card": rec.get("credit_card"),
        "day": int(rec.get("day", 1)),
        "active": bool(rec.get("active", True)),
        "last_paid_date": rec.get("last_paid_date"),
        "next_due_date": next_due,
        "skipped_yms": sorted(skipped_yms) if skipped_yms else [],
    }


async def dispatch_webhooks(
    store: GoldVaultStore, user_id: str, event: str, payload: dict[str, Any]
) -> None:
    try:
        hooks = await store.list_webhooks(user_id)
    except Exception:
        return
    matching = [h for h in hooks if h.get("active", True) and event in (h.get("events") or [])]
    if not matching:
        return
    body = {"event": event, "timestamp": datetime.now(UTC).isoformat(), "data": payload}
    async with httpx.AsyncClient(timeout=5.0) as client:
        for hook in matching:
            try:
                await client.post(hook["url"], json=body)
            except Exception:
                continue
