from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, quote

import httpx
import pytest

from app.data.supabase_store import SupabaseStore, month_date_bounds
from app.domain.enums import APP_VERSION
from app.main import create_app
from app.security.guardrails import reset_rate_limiter_for_tests, sha256_hex
from app.types import (
    AccountRecord,
    ApiKeyRecord,
    CreditCardRecord,
    FxRateRecord,
    GoalRecord,
    LoanRecord,
    MovementRecord,
    MovementStatus,
    MovementType,
    ProfileRecord,
    PublicApiKeyRecord,
    RecurringRecord,
    SpaceRecord,
    WebhookRecord,
)

JWT_USER_A = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyX2EifQ.sigA"
KEY_USER_A = "gv_live_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1111"
KEY_USER_B = "gv_live_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb2222"
KEY_EXPIRED = "gv_live_cccccccccccccccccccccccccccccccccccc3333"
KEY_REVOKED = "gv_live_dddddddddddddddddddddddddddddddddddd4444"
KEY_READONLY = "gv_live_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee5555"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _to_public_key(rec: ApiKeyRecord) -> PublicApiKeyRecord:
    return {
        "id": rec["id"],
        "name": rec["name"],
        "key_prefix": rec["key_prefix"],
        "scopes": rec["scopes"],
        "expires_at": rec["expires_at"],
        "revoked_at": rec["revoked_at"],
        "last_used_at": rec["last_used_at"],
        "created_at": rec["created_at"],
    }


class InMemoryGoldVaultStore:
    def __init__(self) -> None:
        self.api_keys: list[ApiKeyRecord] = []
        self.profiles: list[ProfileRecord] = []
        self.spaces: list[SpaceRecord] = []
        self.movements: list[MovementRecord] = []
        self.goals: list[GoalRecord] = []
        self.accounts: list[AccountRecord] = []
        self.credit_cards: list[CreditCardRecord] = []
        self.loans: list[LoanRecord] = []
        self.recurring: list[RecurringRecord] = []
        self.fx_rates: list[FxRateRecord] = []
        self.webhooks: list[WebhookRecord] = []
        self.touched_key_ids: list[str] = []

    async def verify_supabase_jwt(self, access_token: str) -> dict[str, str] | None:
        if access_token == JWT_USER_A:
            return {"user_id": "user_a"}
        return None

    async def find_api_key_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        return next((k for k in self.api_keys if k["key_hash"] == key_hash), None)

    async def touch_api_key_last_used(self, key_id: str) -> None:
        self.touched_key_ids.append(key_id)

    async def list_api_keys(self, user_id: str) -> list[PublicApiKeyRecord]:
        return [_to_public_key(k) for k in self.api_keys if k["user_id"] == user_id]

    async def insert_api_key(self, record: dict[str, Any]) -> PublicApiKeyRecord:
        full: ApiKeyRecord = {
            "id": f"key_{len(self.api_keys) + 1}",
            "user_id": record["user_id"],
            "name": record["name"],
            "key_prefix": record["key_prefix"],
            "key_hash": record["key_hash"],
            "scopes": record["scopes"],
            "expires_at": record["expires_at"],
            "revoked_at": record["revoked_at"],
            "last_used_at": None,
            "created_at": _now_iso(),
        }
        self.api_keys.append(full)
        return _to_public_key(full)

    async def rotate_api_key(
        self, user_id: str, key_id: str, new_prefix: str, new_hash: str
    ) -> PublicApiKeyRecord | None:
        for i, k in enumerate(self.api_keys):
            if k["user_id"] == user_id and k["id"] == key_id:
                updated: ApiKeyRecord = {
                    **k,
                    "key_prefix": new_prefix,
                    "key_hash": new_hash,
                    "revoked_at": None,
                }
                self.api_keys[i] = updated
                return _to_public_key(updated)
        return None

    async def revoke_api_key(self, user_id: str, key_id: str) -> bool:
        for i, k in enumerate(self.api_keys):
            if k["user_id"] == user_id and k["id"] == key_id:
                self.api_keys[i] = {**k, "revoked_at": _now_iso()}
                return True
        return False

    async def delete_api_key(self, user_id: str, key_id: str) -> bool:
        before = len(self.api_keys)
        self.api_keys = [
            k for k in self.api_keys if not (k["user_id"] == user_id and k["id"] == key_id)
        ]
        return len(self.api_keys) < before

    async def get_profile(self, user_id: str) -> ProfileRecord | None:
        return next((p for p in self.profiles if p.get("user_id") == user_id), None)

    async def upsert_profile(self, profile: ProfileRecord) -> ProfileRecord:
        self.profiles = [p for p in self.profiles if p.get("user_id") != profile.get("user_id")]
        self.profiles.append(profile)
        return profile

    async def list_spaces(self, user_id: str) -> list[SpaceRecord]:
        return [s for s in self.spaces if s.get("user_id") == user_id]

    async def upsert_space(self, space: SpaceRecord) -> SpaceRecord:
        self.spaces = [
            s
            for s in self.spaces
            if not (s.get("user_id") == space.get("user_id") and s.get("id") == space.get("id"))
        ]
        self.spaces.append(space)
        return space

    async def delete_space(self, user_id: str, space_id: str) -> bool:
        before = len(self.spaces)
        self.spaces = [
            s for s in self.spaces if not (s.get("user_id") == user_id and s.get("id") == space_id)
        ]
        if len(self.spaces) == before:
            return False
        self.movements = [
            m
            for m in self.movements
            if not (m.get("user_id") == user_id and m.get("space_id") == space_id)
        ]
        self.goals = [
            g
            for g in self.goals
            if not (g.get("user_id") == user_id and g.get("space_id") == space_id)
        ]
        self.accounts = [
            a
            for a in self.accounts
            if not (a.get("user_id") == user_id and a.get("space_id") == space_id)
        ]
        self.credit_cards = [
            c
            for c in self.credit_cards
            if not (c.get("user_id") == user_id and c.get("space_id") == space_id)
        ]
        self.loans = [
            ln
            for ln in self.loans
            if not (ln.get("user_id") == user_id and ln.get("space_id") == space_id)
        ]
        self.recurring = [
            r
            for r in self.recurring
            if not (r.get("user_id") == user_id and r.get("space_id") == space_id)
        ]
        return True

    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        before_date: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        external_ref: str | None = None,
        updated_since: str | None = None,
        include_deleted: bool = False,
        limit: int | None = 200,
    ) -> list[MovementRecord]:
        rows = [m for m in self.movements if m.get("user_id") == user_id]
        if not include_deleted:
            rows = [m for m in rows if not m.get("deleted_at")]
        if space_id:
            rows = [m for m in rows if m.get("space_id") == space_id]
        if from_date:
            rows = [m for m in rows if str(m.get("date", "")) >= from_date]
        if to_date:
            rows = [m for m in rows if str(m.get("date", "")) <= to_date]
        if before_date:
            rows = [m for m in rows if str(m.get("date", "")) < before_date]
        if ym and not from_date and not to_date and not before_date:
            start_d, end_d = month_date_bounds(ym)
            rows = [m for m in rows if start_d <= str(m.get("date", "")) <= end_d]
        if movement_type:
            rows = [m for m in rows if m.get("type") == movement_type]
        if status:
            rows = [m for m in rows if m.get("status") == status]
        if external_ref:
            rows = [m for m in rows if m.get("external_ref") == external_ref]
        if updated_since:
            rows = [
                m
                for m in rows
                if str(m.get("updated_at") or m.get("created_at") or "") >= updated_since
            ]
        return rows[:limit]

    async def get_movement(self, user_id: str, movement_id: str) -> MovementRecord | None:
        return next(
            (
                m
                for m in self.movements
                if m.get("user_id") == user_id and m.get("id") == movement_id
            ),
            None,
        )

    async def find_movement_by_idempotency(
        self,
        user_id: str,
        *,
        idempotency_key: str | None = None,
        external_ref: str | None = None,
    ) -> MovementRecord | None:
        for m in self.movements:
            if m.get("user_id") != user_id:
                continue
            if idempotency_key and m.get("idempotency_key") == idempotency_key:
                return m
            if external_ref and m.get("external_ref") == external_ref:
                return m
        return None

    async def create_movement(self, movement: MovementRecord) -> MovementRecord:
        now = _now_iso()
        stored: MovementRecord = {
            **movement,
            "created_at": movement.get("created_at", now),
            "updated_at": movement.get("updated_at", now),
            "deleted_at": movement.get("deleted_at"),
        }
        self.movements.append(stored)
        return stored

    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord:
        self.movements = [
            m
            for m in self.movements
            if not (
                m.get("user_id") == movement.get("user_id") and m.get("id") == movement.get("id")
            )
        ]
        stored: MovementRecord = {**movement, "updated_at": _now_iso()}
        self.movements.append(stored)
        return stored

    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None:
        for i, m in enumerate(self.movements):
            if m.get("user_id") == user_id and m.get("id") == movement_id:
                updated: MovementRecord = {**m, **patch, "updated_at": _now_iso()}  # type: ignore[typeddict-item]
                self.movements[i] = updated
                return updated
        return None

    async def delete_movement(self, user_id: str, movement_id: str) -> bool:
        for i, m in enumerate(self.movements):
            if (
                m.get("user_id") == user_id
                and m.get("id") == movement_id
                and not m.get("deleted_at")
            ):
                now = _now_iso()
                self.movements[i] = {**m, "deleted_at": now, "updated_at": now}
                return True
        return False

    async def hard_delete_movement(self, user_id: str, movement_id: str) -> bool:
        before = len(self.movements)
        self.movements = [
            m
            for m in self.movements
            if not (m.get("user_id") == user_id and m.get("id") == movement_id)
        ]
        return len(self.movements) < before

    async def list_goals(self, user_id: str, space_id: str | None = None) -> list[GoalRecord]:
        return [
            g
            for g in self.goals
            if g.get("user_id") == user_id and (not space_id or g.get("space_id") == space_id)
        ]

    async def create_goal(self, goal: GoalRecord) -> GoalRecord:
        self.goals.append(dict(goal))  # type: ignore[arg-type]
        return goal

    async def upsert_goal(self, goal: GoalRecord) -> GoalRecord:
        self.goals = [
            g
            for g in self.goals
            if not (g.get("user_id") == goal.get("user_id") and g.get("id") == goal.get("id"))
        ]
        self.goals.append(dict(goal))  # type: ignore[arg-type]
        return goal

    async def delete_goal(self, user_id: str, goal_id: str) -> bool:
        before = len(self.goals)
        self.goals = [
            g for g in self.goals if not (g.get("user_id") == user_id and g.get("id") == goal_id)
        ]
        return len(self.goals) < before

    async def list_accounts(self, user_id: str, space_id: str | None = None) -> list[AccountRecord]:
        return [
            a
            for a in self.accounts
            if a.get("user_id") == user_id and (not space_id or a.get("space_id") == space_id)
        ]

    async def upsert_account(self, account: AccountRecord) -> AccountRecord:
        self.accounts = [
            a
            for a in self.accounts
            if not (a.get("user_id") == account.get("user_id") and a.get("id") == account.get("id"))
        ]
        self.accounts.append(account)
        return account

    async def delete_account_record(self, user_id: str, account_id: str) -> bool:
        before = len(self.accounts)
        self.accounts = [
            a
            for a in self.accounts
            if not (a.get("user_id") == user_id and a.get("id") == account_id)
        ]
        return len(self.accounts) < before

    async def list_credit_cards(
        self, user_id: str, space_id: str | None = None
    ) -> list[CreditCardRecord]:
        return [
            c
            for c in self.credit_cards
            if c.get("user_id") == user_id and (not space_id or c.get("space_id") == space_id)
        ]

    async def upsert_credit_card(self, card: CreditCardRecord) -> CreditCardRecord:
        self.credit_cards = [
            c
            for c in self.credit_cards
            if not (c.get("user_id") == card.get("user_id") and c.get("id") == card.get("id"))
        ]
        self.credit_cards.append(card)
        return card

    async def delete_credit_card_record(self, user_id: str, card_id_or_name: str) -> bool:
        before = len(self.credit_cards)
        self.credit_cards = [
            c
            for c in self.credit_cards
            if not (c.get("user_id") == user_id and c.get("id") == card_id_or_name)
        ]
        return len(self.credit_cards) < before

    async def list_loans(self, user_id: str, space_id: str | None = None) -> list[LoanRecord]:
        return [
            ln
            for ln in self.loans
            if ln.get("user_id") == user_id and (not space_id or ln.get("space_id") == space_id)
        ]

    async def get_loan(self, user_id: str, loan_id: str) -> LoanRecord | None:
        return next(
            (ln for ln in self.loans if ln.get("user_id") == user_id and ln.get("id") == loan_id),
            None,
        )

    async def upsert_loan(self, loan: LoanRecord) -> LoanRecord:
        self.loans = [
            ln
            for ln in self.loans
            if not (ln.get("user_id") == loan.get("user_id") and ln.get("id") == loan.get("id"))
        ]
        self.loans.append(loan)
        return loan

    async def delete_loan(self, user_id: str, loan_id: str) -> bool:
        before = len(self.loans)
        self.loans = [
            ln
            for ln in self.loans
            if not (ln.get("user_id") == user_id and ln.get("id") == loan_id)
        ]
        return len(self.loans) < before

    async def list_recurring(
        self, user_id: str, space_id: str | None = None
    ) -> list[RecurringRecord]:
        return [
            r
            for r in self.recurring
            if r.get("user_id") == user_id and (not space_id or r.get("space_id") == space_id)
        ]

    async def get_recurring(self, user_id: str, rec_id: str) -> RecurringRecord | None:
        return next(
            (r for r in self.recurring if r.get("user_id") == user_id and r.get("id") == rec_id),
            None,
        )

    async def upsert_recurring(self, item: RecurringRecord) -> RecurringRecord:
        self.recurring = [
            r
            for r in self.recurring
            if not (r.get("user_id") == item.get("user_id") and r.get("id") == item.get("id"))
        ]
        self.recurring.append(item)
        return item

    async def delete_recurring(self, user_id: str, rec_id: str) -> bool:
        before = len(self.recurring)
        self.recurring = [
            r for r in self.recurring if not (r.get("user_id") == user_id and r.get("id") == rec_id)
        ]
        return len(self.recurring) < before

    async def get_fx_rate(
        self, user_id: str, rate_date: str, base: str, quote_ccy: str
    ) -> FxRateRecord | None:
        return next(
            (
                fx
                for fx in self.fx_rates
                if fx.get("user_id") == user_id
                and fx.get("rate_date") == rate_date
                and fx.get("base") == base
                and fx.get("quote") == quote_ccy
            ),
            None,
        )

    async def upsert_fx_rate(self, fx: FxRateRecord) -> FxRateRecord:
        self.fx_rates = [
            r
            for r in self.fx_rates
            if not (
                r.get("user_id") == fx.get("user_id")
                and r.get("rate_date") == fx.get("rate_date")
                and r.get("base") == fx.get("base")
                and r.get("quote") == fx.get("quote")
            )
        ]
        self.fx_rates.append(fx)
        return fx

    async def list_webhooks(self, user_id: str) -> list[WebhookRecord]:
        return [w for w in self.webhooks if w.get("user_id") == user_id]

    async def insert_webhook(self, webhook: WebhookRecord) -> WebhookRecord:
        self.webhooks.append(webhook)
        return webhook

    async def delete_webhook(self, user_id: str, webhook_id: str) -> bool:
        before = len(self.webhooks)
        self.webhooks = [
            w
            for w in self.webhooks
            if not (w.get("user_id") == user_id and w.get("id") == webhook_id)
        ]
        return len(self.webhooks) < before

    async def create_feedback(self, feedback: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self, "feedback_items"):
            self.feedback_items: list[dict[str, Any]] = []
        row = {"id": f"fb_{len(self.feedback_items) + 1}", **feedback}
        self.feedback_items.append(row)
        return row

    async def list_retention_candidates(self) -> list[ProfileRecord]:
        return list(self.profiles)

    async def was_retention_email_sent(
        self, user_id: str, email_kind: str, period_key: str
    ) -> bool:
        log: set[tuple[str, str, str]] = getattr(self, "_retention_log", set())
        return (user_id, email_kind, period_key) in log

    async def log_retention_email(self, user_id: str, email_kind: str, period_key: str) -> None:
        if not hasattr(self, "_retention_log"):
            self._retention_log: set[tuple[str, str, str]] = set()
        self._retention_log.add((user_id, email_kind, period_key))

    async def list_push_subscriptions(self, user_id: str) -> list[dict[str, Any]]:
        subs: list[dict[str, Any]] = getattr(self, "_push_subs", [])
        return [s for s in subs if s.get("user_id") == user_id]

    async def upsert_push_subscription(self, sub: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(self, "_push_subs"):
            self._push_subs: list[dict[str, Any]] = []
        self._push_subs = [
            s
            for s in self._push_subs
            if not (
                s.get("user_id") == sub.get("user_id") and s.get("endpoint") == sub.get("endpoint")
            )
        ]
        row = {"id": f"ps_{len(self._push_subs) + 1}", **sub}
        self._push_subs.append(row)
        return row

    async def delete_push_subscription(self, user_id: str, endpoint: str | None = None) -> int:
        subs: list[dict[str, Any]] = getattr(self, "_push_subs", [])
        before = len(subs)
        self._push_subs = [
            s
            for s in subs
            if not (
                s.get("user_id") == user_id and (endpoint is None or s.get("endpoint") == endpoint)
            )
        ]
        return before - len(self._push_subs)


def create_seeded_store() -> InMemoryGoldVaultStore:
    store = InMemoryGoldVaultStore()
    store.api_keys = [
        {
            "id": "key_a",
            "user_id": "user_a",
            "name": "User A Primary",
            "key_prefix": KEY_USER_A[:16],
            "key_hash": sha256_hex(KEY_USER_A),
            "scopes": ["read", "write"],
            "expires_at": None,
            "revoked_at": None,
            "last_used_at": None,
            "created_at": "2026-11-01T00:00:00Z",
        },
        {
            "id": "key_b",
            "user_id": "user_b",
            "name": "User B Primary",
            "key_prefix": KEY_USER_B[:16],
            "key_hash": sha256_hex(KEY_USER_B),
            "scopes": ["read", "write"],
            "expires_at": None,
            "revoked_at": None,
            "last_used_at": None,
            "created_at": "2026-11-01T00:00:00Z",
        },
        {
            "id": "key_exp",
            "user_id": "user_a",
            "name": "Expired Key",
            "key_prefix": KEY_EXPIRED[:16],
            "key_hash": sha256_hex(KEY_EXPIRED),
            "scopes": ["read", "write"],
            "expires_at": "2020-01-01T00:00:00Z",
            "revoked_at": None,
            "last_used_at": None,
            "created_at": "2020-01-01T00:00:00Z",
        },
        {
            "id": "key_rev",
            "user_id": "user_a",
            "name": "Revoked Key",
            "key_prefix": KEY_REVOKED[:16],
            "key_hash": sha256_hex(KEY_REVOKED),
            "scopes": ["read", "write"],
            "expires_at": None,
            "revoked_at": "2026-11-10T00:00:00Z",
            "last_used_at": None,
            "created_at": "2026-11-01T00:00:00Z",
        },
        {
            "id": "key_ro",
            "user_id": "user_a",
            "name": "Read Only Key",
            "key_prefix": KEY_READONLY[:16],
            "key_hash": sha256_hex(KEY_READONLY),
            "scopes": ["read"],
            "expires_at": None,
            "revoked_at": None,
            "last_used_at": None,
            "created_at": "2026-11-01T00:00:00Z",
        },
    ]
    store.spaces = [
        {
            "id": "space_a",
            "user_id": "user_a",
            "name": "Personal",
            "emoji": "💰",
            "categories": [{"name": "Mercado", "icon": "🛒"}],
            "accounts": ["Nequi", "Nu Bank", "ARQ", "Morse"],
            "credit_cards": [],
            "sources": ["Salario"],
            "budgets": {"Mercado": 800000},
        },
        {
            "id": "space_b",
            "user_id": "user_b",
            "name": "Private B",
            "emoji": "🔒",
            "categories": [{"name": "Otros", "icon": "✨"}],
            "accounts": ["Efectivo"],
            "credit_cards": [],
            "sources": ["Negocio"],
            "budgets": {},
        },
    ]
    store.movements = [
        {
            "id": "mv_user_b_secret",
            "user_id": "user_b",
            "space_id": "space_b",
            "date": "2026-11-15",
            "type": "income",
            "desc": "User B Confidential Salary",
            "amount": 9999999,
            "category": None,
            "account": "Efectivo",
            "payment_method": "account",
            "status": "paid",
            "goal_id": None,
            "source": "Negocio",
            "orig_currency": None,
            "orig_amount": None,
            "fx_rate": None,
        }
    ]
    store.goals = [
        {
            "id": "goal_user_b_secret",
            "user_id": "user_b",
            "space_id": "space_b",
            "name": "User B Secret Goal",
            "target": 50000000,
            "achieved_at": None,
        }
    ]
    return store


def make_client(
    store: InMemoryGoldVaultStore, env: dict[str, str] | None = None
) -> httpx.AsyncClient:
    app = create_app(store_override=store, env_override=env or {})
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="https://api.goldvault.test")


@pytest.fixture(autouse=True)
def _reset_rl() -> None:
    reset_rate_limiter_for_tests()


async def test_public_docs_and_health_with_owasp_headers() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        docs_res = await client.get("/docs")
        assert docs_res.status_code == 200
        assert "text/html" in docs_res.headers["content-type"]
        assert docs_res.headers["x-content-type-options"] == "nosniff"
        assert docs_res.headers["x-frame-options"] == "DENY"
        assert "GoldVault API &amp; MCP" in docs_res.text
        assert "Connect your AI agent to GoldVault" in docs_res.text
        assert "/skill.md" in docs_res.text

        skill_res = await client.get("/skill.md")
        assert skill_res.status_code == 200
        assert "goldvault-agent" in skill_res.text

        health_res = await client.get("/health")
        assert health_res.status_code == 200
        health = health_res.json()
        assert health["ok"] is True
        assert health["runtime"] == "python-fastapi"
        assert health["auth"] == "api-key"
        assert len(health["mcp_tools"]) == 37


async def test_blocks_unauthenticated_and_invalid_api_keys() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        assert (await client.get("/api/v1/spaces")).status_code == 401
        assert (await client.get(f"/api/v1/spaces?api_key={KEY_USER_A}")).status_code == 401
        assert (
            await client.get("/api/v1/spaces", headers={"Authorization": "Bearer not_a_valid_key"})
        ).status_code == 401
        assert (
            await client.get("/api/v1/spaces", headers={"Authorization": f"Bearer {KEY_EXPIRED}"})
        ).status_code == 401
        assert (
            await client.get("/api/v1/spaces", headers={"X-API-Key": KEY_REVOKED})
        ).status_code == 401
        assert (
            await client.post(
                "/api/v1/movements",
                headers={"Authorization": f"Bearer {KEY_READONLY}"},
                json={"type": "expense", "amount": 10000},
            )
        ).status_code == 403


async def test_defends_sqli_postgrest_injection_mass_assignment_and_oversized_payloads() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        sqli_ym_val = quote("2026-11'; DROP TABLE movements;--")
        assert (
            await client.get(f"/api/v1/summary?ym={sqli_ym_val}", headers=auth)
        ).status_code == 400
        assert (
            await client.get(
                f"/api/v1/movements?space_id={quote('space_a,user_id.neq.null')}", headers=auth
            )
        ).status_code == 400
        sqli_path_val = quote("mv_1' OR '1'='1")
        assert (
            await client.delete(f"/api/v1/movements/{sqli_path_val}", headers=auth)
        ).status_code == 400
        assert (
            await client.post(
                "/api/v1/movements",
                headers=auth,
                json={"type": "expense", "amount": 15000, "user_id": "user_b"},
            )
        ).status_code == 400
        assert (
            await client.post(
                "/api/v1/movements",
                headers={**auth, "Content-Type": "application/json"},
                content=json.dumps({"type": "expense", "amount": 1000, "desc": "A" * 40_000}),
            )
        ).status_code == 413


async def test_enforces_strict_multi_tenant_idor_isolation() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        listed = (await client.get("/api/v1/movements?ym=2026-11", headers=auth)).json()
        assert listed["count"] == 0
        assert (
            await client.patch(
                "/api/v1/movements/mv_user_b_secret", headers=auth, json={"amount": 1}
            )
        ).status_code == 404
        assert (
            await client.delete("/api/v1/movements/mv_user_b_secret", headers=auth)
        ).status_code == 404
        assert (
            await client.delete("/api/v1/goals/goal_user_b_secret", headers=auth)
        ).status_code == 404


async def test_p1_account_balances_adjustments_and_transfers_do_not_inflate_summary() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # Create a new savings account ("Cajita") directly via POST /accounts
        cajita = await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Cajita", "type": "savings", "balance": 183159, "currency": "COP"},
        )
        assert cajita.status_code == 201
        assert cajita.json()["account"]["balance"] == 183159
        assert cajita.json()["account"]["type"] == "savings"

        accts = (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
        assert any(a["name"] == "Cajita" and a["balance"] == 183159 for a in accts)
        morse = next(a for a in accts if a["name"] == "Morse")
        nu = next(a for a in accts if a["name"] == "Nu Bank")

        # Set initial balances
        upd_morse = await client.patch(
            f"/api/v1/accounts/{morse['id']}",
            headers=auth,
            json={"balance": 1000000, "balance_as_of": "2026-12-01", "type": "wallet"},
        )
        assert upd_morse.status_code == 200
        assert upd_morse.json()["account"]["balance"] == 1000000

        await client.patch(
            f"/api/v1/accounts/{nu['id']}",
            headers=auth,
            json={"balance": 500000, "balance_as_of": "2026-12-01", "type": "savings"},
        )

        # Adjustment updates balance without inflating expense/income
        adj = await client.post(
            f"/api/v1/accounts/{morse['id']}/adjustments",
            headers=auth,
            json={"amount": -25000, "date": "2026-12-02", "reason": "Ajuste cuadre balanza"},
        )
        assert adj.status_code == 201
        assert adj.json()["account"]["balance"] == 975000
        assert adj.json()["movement"]["type"] == "adjustment"

        # Transfer moves balance between accounts without inflating expense/income
        tx = await client.post(
            "/api/v1/transfers",
            headers=auth,
            json={
                "from_account": "Morse",
                "to_account": "Nu Bank",
                "amount": 200000,
                "currency": "COP",
                "date": "2026-12-03",
                "note": "Pase a cajita",
            },
        )
        assert tx.status_code == 201
        assert tx.json()["from_account"]["balance"] == 775000
        assert tx.json()["to_account"]["balance"] == 700000

        summary = (await client.get("/api/v1/summary?ym=2026-12", headers=auth)).json()["summary"]
        assert summary["income"] == 0
        assert summary["expense"] == 0


async def test_p1_idempotency_external_ref_and_batch_deduplication() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # First POST with Idempotency-Key + external_ref -> 201
        first = await client.post(
            "/api/v1/movements",
            headers={**auth, "Idempotency-Key": "idem-001"},
            json={
                "type": "expense",
                "amount": 42000,
                "desc": "Rappi",
                "category": "Comida",
                "account": "Nequi",
                "source": "instinct",
                "external_ref": "gmail:msg_123",
                "date": "2026-12-05",
            },
        )
        assert first.status_code == 201
        first_id = first.json()["movement"]["id"]
        assert first.json()["movement"]["source"] == "instinct"
        assert first.json()["movement"]["external_ref"] == "gmail:msg_123"

        # Retry with same Idempotency-Key -> 200 and same movement ID
        retry = await client.post(
            "/api/v1/movements",
            headers={**auth, "Idempotency-Key": "idem-001"},
            json={
                "type": "expense",
                "amount": 42000,
                "desc": "Rappi",
                "account": "Nequi",
                "date": "2026-12-05",
            },
        )
        assert retry.status_code == 200
        assert retry.json()["idempotent"] is True
        assert retry.json()["movement"]["id"] == first_id

        # Query by external_ref
        lookup = (
            await client.get("/api/v1/movements?external_ref=gmail:msg_123", headers=auth)
        ).json()
        assert lookup["count"] == 1
        assert lookup["movements"][0]["id"] == first_id

        # Batch with 1 duplicate external_ref + 1 new item
        batch = await client.post(
            "/api/v1/movements/batch",
            headers=auth,
            json={
                "items": [
                    {
                        "type": "expense",
                        "amount": 42000,
                        "desc": "Rappi dup",
                        "account": "Nequi",
                        "external_ref": "gmail:msg_123",
                        "date": "2026-12-05",
                    },
                    {
                        "type": "expense",
                        "amount": 18000,
                        "desc": "Uber",
                        "account": "Nequi",
                        "external_ref": "gmail:msg_124",
                        "date": "2026-12-05",
                    },
                ]
            },
        )
        assert batch.status_code == 201
        assert batch.json()["created_count"] == 1
        assert batch.json()["deduplicated_count"] == 1


async def test_p1_credit_cards_installments_and_debt_payment() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # Create card with limit, cut_day, due_day
        created = await client.post(
            "/api/v1/credit-cards",
            headers=auth,
            json={"name": "RappiCard", "limit": 4000000, "cut_day": 15, "due_day": 5},
        )
        assert created.status_code == 201
        card_id = created.json()["credit_card"]["id"]

        # Purchase in 2 installments of 300,000 total -> 150,000 each
        buy = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 300000,
                "desc": "Audífonos",
                "category": "Ocio",
                "credit_card": "RappiCard",
                "date": "2026-12-04",
                "installments": {"count": 2, "first_due_ym": "2026-12"},
            },
        )
        assert buy.status_code == 201
        assert len(buy.json()["movements"]) == 2
        assert buy.json()["movements"][0]["amount"] == 150000
        assert buy.json()["movements"][1]["due_date"] == "2027-01-01"

        # Verify card balance increased to 300,000
        cards = (await client.get("/api/v1/credit-cards", headers=auth)).json()["credit_cards"]
        assert cards[0]["current_balance"] == 300000

        # Pay 150,000 towards RappiCard -> lowers debt, NOT a new expense in /summary
        pay = await client.post(
            f"/api/v1/credit-cards/{card_id}/payments",
            headers=auth,
            json={"amount": 150000, "date": "2026-12-10", "account": "Nequi", "currency": "COP"},
        )
        assert pay.status_code == 201
        assert pay.json()["credit_card"]["current_balance"] == 150000
        assert pay.json()["movement"]["type"] == "card_payment"

        summary = (await client.get("/api/v1/summary?ym=2026-12", headers=auth)).json()["summary"]
        assert summary["expense"] == 150000  # Only installment 1/2, NOT the card_payment!


async def test_p2_loans_schedule_and_payments() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        loan_res = await client.post(
            "/api/v1/loans",
            headers=auth,
            json={
                "name": "Moto",
                "principal": 1200000,
                "currency": "COP",
                "annual_rate": 12.0,
                "term_months": 6,
                "cuota": 207000,
                "first_due_date": "2026-12-15",
                "payment_day": 15,
                "account": "Nequi",
            },
        )
        assert loan_res.status_code == 201
        loan_id = loan_res.json()["loan"]["id"]

        sched = (await client.get(f"/api/v1/loans/{loan_id}/schedule", headers=auth)).json()
        assert len(sched["schedule"]) == 6

        # Normal installment payment
        pay = await client.post(
            f"/api/v1/loans/{loan_id}/payments",
            headers=auth,
            json={"amount": 200000, "date": "2026-12-15", "account": "Nequi"},
        )
        assert pay.status_code == 201
        assert pay.json()["loan"]["balance"] == 1000000
        assert pay.json()["loan"]["paid_count"] == 1

        # Extra principal prepayment does not increment paid_count
        extra = await client.post(
            f"/api/v1/loans/{loan_id}/payments",
            headers=auth,
            json={"amount": 300000, "date": "2026-12-20", "account": "Nequi", "extra": True},
        )
        assert extra.status_code == 201
        assert extra.json()["loan"]["balance"] == 700000
        assert extra.json()["loan"]["paid_count"] == 1

        # Minimal loan creation (only name + principal) + PATCH later
        min_loan = await client.post(
            "/api/v1/loans",
            headers=auth,
            json={"name": "Saldo Moto", "principal": 850000},
        )
        assert min_loan.status_code == 201
        min_id = min_loan.json()["loan"]["id"]
        patched_loan = await client.patch(
            f"/api/v1/loans/{min_id}",
            headers=auth,
            json={"term_months": 4, "cuota": 212500, "payment_day": 10},
        )
        assert patched_loan.status_code == 200
        assert patched_loan.json()["loan"]["term_months"] == 4

        summary = (await client.get("/api/v1/summary?ym=2026-12", headers=auth)).json()["summary"]
        assert summary["expense"] == 0


async def test_p3_budgets_recurring_fx_webhooks_and_soft_delete_sync() -> None:
    assert month_date_bounds("2026-11") == ("2026-11-01", "2026-11-30")
    assert month_date_bounds("2026-02") == ("2026-02-01", "2026-02-28")
    assert month_date_bounds("2024-02") == ("2024-02-01", "2024-02-29")

    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # Budgets POST (rejects unknown category unless create_category=true) + PATCH
        b_bad = await client.post(
            "/api/v1/budgets",
            headers=auth,
            json={"category": "zzz_inventada", "amount": 100, "period": "month"},
        )
        assert b_bad.status_code == 400

        b_post = await client.post(
            "/api/v1/budgets",
            headers=auth,
            json={
                "category": "Ocio",
                "amount": 400000,
                "currency": "COP",
                "period": "cycle",
                "create_category": True,
            },
        )
        assert b_post.status_code == 200
        b_id = b_post.json()["budget"]["id"]
        b_patch = await client.patch(
            f"/api/v1/budgets/{b_id}", headers=auth, json={"amount": 500000}
        )
        assert b_patch.status_code == 200
        assert b_patch.json()["limit"] == 500000

        # Recurring create + pay (idempotent per month)
        rec = await client.post(
            "/api/v1/recurring",
            headers=auth,
            json={
                "desc": "Smart Fit",
                "amount": 110000,
                "category": "Salud",
                "account": "Nequi",
                "day": 10,
                "active": True,
            },
        )
        assert rec.status_code == 201
        rec_id = rec.json()["recurring"]["id"]
        paid = await client.post(
            f"/api/v1/recurring/{rec_id}/pay", headers=auth, json={"date": "2026-12-10"}
        )
        assert paid.status_code == 201
        mov_id = paid.json()["movement"]["id"]

        # Patch movement due_date + planned status, then soft-delete and verify updated_since returns deleted_at
        patched = await client.patch(
            f"/api/v1/movements/{mov_id}",
            headers=auth,
            json={"due_date": "2026-12-12", "status": "planned"},
        )
        assert patched.status_code == 200
        assert patched.json()["movement"]["status"] == "planned"
        assert patched.json()["movement"]["due_date"] == "2026-12-12"

        deleted = await client.delete(f"/api/v1/movements/{mov_id}", headers=auth)
        assert deleted.status_code == 200
        inc = (
            await client.get("/api/v1/movements?updated_since=2026-01-01T00:00:00Z", headers=auth)
        ).json()
        assert inc["count"] == 1
        assert inc["movements"][0]["deleted_at"] is not None

        # FX pin + read
        fx_set = await client.post(
            "/api/v1/fx",
            headers=auth,
            json={
                "date": "2026-12-10",
                "base": "USD",
                "quote": "COP",
                "rate": 4150.5,
                "source": "trm",
            },
        )
        assert fx_set.status_code == 201
        fx_get = (
            await client.get("/api/v1/fx?base=USD&quote=COP&date=2026-12-10", headers=auth)
        ).json()
        assert fx_get["rate"] == 4150.5
        assert fx_get["source"] == "trm"

        # Webhooks
        wh = await client.post(
            "/api/v1/webhooks",
            headers=auth,
            json={
                "url": "https://example.com/hook",
                "events": ["movement.created", "movement.updated"],
            },
        )
        assert wh.status_code == 201


async def test_mcp_exposes_all_23_tools_and_dispatches_new_tools() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        listed = await client.post(
            "/mcp",
            headers=auth,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert listed.status_code == 200
        names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert len(names) == 37
        for expected in (
            "get_accounts",
            "create_account",
            "update_account_balance",
            "adjust_account",
            "list_credit_cards",
            "update_credit_card",
            "pay_credit_card",
            "list_loans",
            "create_loan",
            "pay_loan",
            "create_transfer",
            "get_budgets",
            "upsert_budget",
            "list_recurring",
            "pay_recurring",
            "get_fx_rate",
        ):
            assert expected in names

        call_accts = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_accounts", "arguments": {}},
            },
        )
        assert call_accts.status_code == 200
        assert call_accts.json()["result"]["isError"] is False

        call_create_card = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "create_credit_card",
                    "arguments": {"name": "Visa Gold"},
                },
            },
        )
        assert call_create_card.status_code == 200
        assert call_create_card.json()["result"]["isError"] is False

        call_update_card = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "update_credit_card",
                    "arguments": {
                        "id": "Visa Gold",
                        "limit": 4500000,
                        "cut_day": 15,
                        "due_day": 28,
                        "minimum_payment": 180000,
                        "annual_rate": 27.5,
                    },
                },
            },
        )
        assert call_update_card.status_code == 200
        assert call_update_card.json()["result"]["isError"] is False
        cards_res = await client.get("/api/v1/credit-cards", headers=auth)
        visa = next(c for c in cards_res.json()["credit_cards"] if c["name"] == "Visa Gold")
        assert visa["limit"] == 4500000.0
        assert visa["cut_day"] == 15
        assert visa["due_day"] == 28
        assert visa["minimum_payment"] == 180000.0
        assert visa["annual_rate"] == 27.5


async def test_rate_limit_and_jwt_api_key_lifecycle() -> None:
    store = create_seeded_store()
    async with make_client(store, env={"RATE_LIMIT_PER_MINUTE": "3"}) as client:
        for _ in range(3):
            assert (
                await client.get("/health", headers={"CF-Connecting-IP": "203.0.113.55"})
            ).status_code == 200
        blocked = await client.get("/health", headers={"CF-Connecting-IP": "203.0.113.55"})
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers

    reset_rate_limiter_for_tests()
    async with make_client(store) as client:
        jwt_headers = {"Authorization": f"Bearer {JWT_USER_A}"}
        created = await client.post(
            "/api/v1/api-keys",
            headers=jwt_headers,
            json={"name": "Claude Desktop", "expires_in_days": 90},
        )
        assert created.status_code == 201
        secret = created.json()["secret"]
        assert (
            await client.get("/api/v1/spaces", headers={"Authorization": f"Bearer {secret}"})
        ).status_code == 200


async def test_cycle_ranges_single_movement_skip_recurring_delete_budget_and_debt_summary() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # 1. Create savings + cash accounts and credit card + loan
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Cajita", "type": "savings", "balance": 183159, "currency": "COP"},
        )
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Bolsillo", "type": "cash", "balance": 50000, "currency": "COP"},
        )
        cc_res = await client.post(
            "/api/v1/credit-cards", headers=auth, json={"name": "Nu Crédito", "limit": 3000000}
        )
        assert cc_res.status_code == 201
        await client.post(
            "/api/v1/loans", headers=auth, json={"name": "Libre Inversión", "principal": 8000000}
        )

        # 2. Record movements spanning cycle 2026-11-10 -> 2026-12-09 (plus 1 outside on 2026-12-10)
        m1 = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "income",
                "amount": 8000000,
                "desc": "Salario",
                "account": "Morse",
                "date": "2026-11-10",
            },
        )
        assert m1.status_code == 201

        m2 = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 300000,
                "desc": "Compra cuotas",
                "category": "Mercado",
                "credit_card": "Nu Crédito",
                "date": "2026-12-03",
                "installments": {"count": 2, "first_due_ym": "2026-12"},
            },
        )
        assert m2.status_code == 201
        m2_id = m2.json()["movement"]["id"]
        assert len(m2.json()["installment_plan"]) == 2

        # Outside cycle (Dec 10 belongs to next cycle)
        await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 99999,
                "desc": "Next cycle",
                "account": "Nequi",
                "date": "2026-12-10",
            },
        )

        # 3. GET /movements/{id} returns single movement + full installment_plan
        single = await client.get(f"/api/v1/movements/{m2_id}", headers=auth)
        assert single.status_code == 200
        assert single.json()["movement"]["id"] == m2_id
        assert len(single.json()["installment_plan"]) == 2

        # 4. GET /summary?from=2026-11-10&to=2026-12-09 captures exact 10-9 cycle + debt & savings
        cyc_sum = (
            await client.get("/api/v1/summary?from=2026-11-10&to=2026-12-09", headers=auth)
        ).json()["summary"]
        assert cyc_sum["from"] == "2026-11-10"
        assert cyc_sum["to"] == "2026-12-09"
        assert cyc_sum["income"] == 8000000
        assert cyc_sum["expense"] == 150000  # Dec 10 expense excluded!
        assert cyc_sum["debt_by_card"]["Nu Crédito"] == 300000
        assert cyc_sum["debt_by_loan"]["Libre Inversión"] == 8000000
        assert cyc_sum["total_debt"] == 8300000
        assert cyc_sum["savings_balance"] == 183159

        # 5. GET /movements?from=...&to=... filters exact range
        cyc_movs = (
            await client.get("/api/v1/movements?from=2026-11-10&to=2026-12-09", headers=auth)
        ).json()
        assert cyc_movs["count"] == 2

        # 6. GET /loans exposes outstanding, nullable fields (never invented), EA rate & DELETE /loans
        loans = (await client.get("/api/v1/loans", headers=auth)).json()["loans"]
        assert loans[0]["outstanding"] == 8000000
        assert loans[0]["first_due_date"] is None
        assert loans[0]["payment_day"] is None
        assert loans[0]["account"] is None

        # Set EA rate + clear fields back to null via PATCH /loans/{id}
        lid = loans[0]["id"]
        upd_ln = await client.patch(
            f"/api/v1/loans/{lid}",
            headers=auth,
            json={
                "rate": 28.5,
                "term_months": 12,
                "cuota": 1036514,
                "payment_day": None,
                "account": None,
                "first_due_date": None,
            },
        )
        assert upd_ln.status_code == 200
        assert upd_ln.json()["loan"]["annual_rate"] == 28.5
        assert upd_ln.json()["loan"]["monthly_rate_pct"] > 2.0
        assert upd_ln.json()["loan"]["payment_day"] is None

        sched = (await client.get(f"/api/v1/loans/{lid}/schedule", headers=auth)).json()["schedule"]
        assert len(sched) == 12
        assert sched[0]["interest"] > 0

        del_ln = await client.delete(f"/api/v1/loans/{lid}", headers=auth)
        assert del_ln.status_code == 200
        assert del_ln.json()["deleted_id"] == lid

        # 7. POST /recurring with due_date + skip + DELETE /recurring/{id}
        rec = await client.post(
            "/api/v1/recurring",
            headers=auth,
            json={
                "desc": "Internet",
                "amount": 105990,
                "category": "Vivienda",
                "account": "Nequi",
                "due_date": "2026-12-15",
            },
        )
        assert rec.status_code == 201
        rec_id = rec.json()["recurring"]["id"]
        skipped = await client.post(
            f"/api/v1/recurring/{rec_id}/skip", headers=auth, json={"ym": "2026-12"}
        )
        assert skipped.status_code == 200
        assert "2026-12" in skipped.json()["recurring"]["skipped_yms"]
        del_rec = await client.delete(f"/api/v1/recurring/{rec_id}", headers=auth)
        assert del_rec.status_code == 200
        assert del_rec.json()["deleted_id"] == rec_id
        # Verify orphan skip token was pruned from space.rec_skipped
        sp_after_del = (await client.get("/api/v1/spaces", headers=auth)).json()["spaces"][0]
        assert not any(s.startswith(f"{rec_id}:") for s in (sp_after_del.get("rec_skipped") or []))

        # 8. DELETE /budgets/{id}
        del_b = await client.delete("/api/v1/budgets/bdg_mercado", headers=auth)
        assert del_b.status_code == 200
        assert del_b.json()["deleted_category"] == "Mercado"


async def test_all_15_audit_defects_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def historical_rate(date: str, base: str, quote: str) -> tuple[float, str]:
        assert (base, quote) == ("USD", "COP")
        return {"2025-06-01": 4100.0, "2026-01-15": 3700.0}[date], "fixture"

    monkeypatch.setattr("app.api.router.fetch_historical_fx_rate", historical_rate)
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # #1 & #11: PUT /spaces accepts read-only fields from GET /spaces and persists cycle_start_day
        sp = (await client.get("/api/v1/spaces", headers=auth)).json()["spaces"][0]
        put_sp = await client.put(
            f"/api/v1/spaces/{sp['id']}",
            headers=auth,
            json={**sp, "updated_at": "2026-12-10T00:00:00Z", "cycle_start_day": 10},
        )
        assert put_sp.status_code == 200
        assert put_sp.json()["space"]["cycle_start_day"] == 10

        # #2: Carryover opening_balance & closing_balance across cycles (10-9)
        await client.post(
            "/api/v1/movements",
            headers=auth,
            json={"type": "income", "amount": 500000, "date": "2026-11-10", "status": "paid"},
        )
        await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 389907,
                "category": "Mercado",
                "account": "Nequi",
                "date": "2026-11-20",
                "status": "paid",
            },
        )
        c1 = (await client.get("/api/v1/summary?cycle=2026-11", headers=auth)).json()["summary"]
        assert c1["from"] == "2026-11-10"
        assert c1["to"] == "2026-12-09"
        assert c1["free_cash"] == 110093
        assert c1["closing_balance"] == 110093

        # #3, #4 & #7: Pending USD income does NOT mutate Morse USD balance or count as received income
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Morse", "type": "wallet", "currency": "USD", "balance": 10.5},
        )
        pend_inc = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "income",
                "amount": 2350,
                "currency": "USD",
                "fx_rate": 3500,
                "status": "pending",
                "account": "Morse",
                "date": "2026-12-11",
            },
        )
        assert pend_inc.status_code == 201
        inc_id = pend_inc.json()["movement"]["id"]
        assert pend_inc.json()["movement"]["status"] == "pending"

        morse_after_pend = next(
            a
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
            if a["name"] == "Morse"
        )
        assert morse_after_pend["balance"] == 10.5  # untouched!

        c2 = (await client.get("/api/v1/summary?cycle=2026-12", headers=auth)).json()["summary"]
        assert c2["opening_balance"] == 110093
        assert c2["income"] == 0
        assert c2["pending_income_count"] == 1
        assert c2["pending_income_total"] == 2350 * 3500
        assert c2["pending_count"] == 1

        # Marking income as paid adds +2350 USD (NOT +8.2M COP!), and reverting back to pending restores 10.50 USD
        await client.patch(f"/api/v1/movements/{inc_id}", headers=auth, json={"status": "paid"})
        morse_paid = next(
            a
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
            if a["name"] == "Morse"
        )
        assert morse_paid["balance"] == 2360.5
        await client.patch(f"/api/v1/movements/{inc_id}", headers=auth, json={"status": "pending"})
        morse_reverted = next(
            a
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
            if a["name"] == "Morse"
        )
        assert morse_reverted["balance"] == 10.5

        # #5: ?dry_run=true previews without writing; unknown query params return 400
        dry = await client.post(
            "/api/v1/movements?dry_run=true",
            headers=auth,
            json={"type": "income", "amount": 1, "date": "2026-12-10", "desc": "probe"},
        )
        assert dry.status_code == 200
        assert dry.json()["dry_run"] is True
        assert dry.json()["persisted"] is False
        assert dry.json()["movement"]["id"] is None
        bad_qs = await client.post(
            "/api/v1/movements?preview=true",
            headers=auth,
            json={"type": "income", "amount": 1, "date": "2026-12-10"},
        )
        assert bad_qs.status_code == 400

        # #8 & #15: GET /movements/{id} includes installment_plan inside movement & top-level, 404 after DELETE
        single_ok = await client.get(f"/api/v1/movements/{inc_id}", headers=auth)
        assert single_ok.status_code == 200
        assert "installment_plan" in single_ok.json()
        assert "installment_plan" in single_ok.json()["movement"]
        assert single_ok.json()["movement"]["installment_plan"] is None
        await client.delete(f"/api/v1/movements/{inc_id}", headers=auth)
        assert (await client.get(f"/api/v1/movements/{inc_id}", headers=auth)).status_code == 404

        # #9: Loan schedule solves implied monthly rate + /summary includes scheduled loan cuota inside committed
        ln = await client.post(
            "/api/v1/loans",
            headers=auth,
            json={
                "name": "Libre inversion Nu",
                "principal": 10884808,
                "cuota": 1036514,
                "term_months": 12,
                "first_due_date": "2027-01-08",
                "payment_day": 8,
            },
        )
        assert ln.status_code == 201
        sched = (
            await client.get(f"/api/v1/loans/{ln.json()['loan']['id']}/schedule", headers=auth)
        ).json()["schedule"]
        assert len(sched) == 12
        assert sched[0]["interest"] > 0
        assert sched[-1]["balance"] == 0.0
        assert sched[-1]["amount"] > 0

        # Jan 8 cuota falls inside cycle 2026-12 (2026-12-10 -> 2027-01-09) and counts in committed
        cyc_with_loan = (await client.get("/api/v1/summary?cycle=2026-12", headers=auth)).json()[
            "summary"
        ]
        assert cyc_with_loan["scheduled_loan_payments_count"] == 1
        assert cyc_with_loan["scheduled_loan_payments_total"] == 1036514.0
        assert cyc_with_loan["committed"] == 1036514.0
        assert cyc_with_loan["scheduled_loan_payments"][0]["due_date"] == "2027-01-08"

        # Historical requests preserve the requested date and provider rate.
        fx_2025 = (await client.get("/api/v1/fx?date=2025-06-01", headers=auth)).json()
        fx_2026 = (await client.get("/api/v1/fx?date=2026-01-15", headers=auth)).json()
        assert fx_2025["as_of"] == "2025-06-01"
        assert fx_2025["is_live_fallback"] is False
        assert fx_2025["rate"] != fx_2026["rate"]

        # #16: /openapi.json reflects APP_VERSION and declares parameters & requestBody schemas
        spec = (await client.get("/openapi.json")).json()
        assert spec["info"]["version"] == APP_VERSION
        assert "CreateMovementInput" in spec["components"]["schemas"]
        assert "SummaryQuery" in spec["components"]["schemas"]
        summary_params = {
            p["name"] for p in spec["paths"]["/api/v1/summary"]["get"].get("parameters", [])
        }
        assert {"from", "to", "cycle", "ym", "space_id"}.issubset(summary_params)
        mov_post = spec["paths"]["/api/v1/movements"]["post"]
        assert (
            mov_post["requestBody"]["content"]["application/json"]["schema"]["$ref"]
            == "#/components/schemas/CreateMovementInput"
        )

        # #17: total_liquid_balance converts USD accounts to COP using FX rate
        await client.post(
            "/api/v1/fx",
            headers=auth,
            json={
                "date": "2026-12-11",
                "base": "USD",
                "quote": "COP",
                "rate": 4000.0,
                "source": "test",
            },
        )
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Nu Bank", "type": "bank", "currency": "COP", "balance": 50000},
        )
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Morse USD", "type": "wallet", "currency": "USD", "balance": 10.0},
        )
        liq_sum = (await client.get("/api/v1/summary?cycle=2026-12", headers=auth)).json()[
            "summary"
        ]
        assert liq_sum["liquid_balance_by_currency"]["COP"] >= 50000
        assert liq_sum["liquid_balance_by_currency"]["USD"] == 20.5
        assert liq_sum["fx_rate_used"] is not None
        expected_cop = round(
            liq_sum["liquid_balance_by_currency"]["COP"]
            + liq_sum["liquid_balance_by_currency"]["USD"] * liq_sum["fx_rate_used"],
            2,
        )
        assert liq_sum["total_liquid_balance"] == expected_cop

        # Regression: marking a COP movement paid on a USD account converts COP -> USD via FX rate
        cop_inc = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "income",
                "amount": 400000,
                "currency": "COP",
                "status": "pending",
                "account": "Morse USD",
                "date": "2026-12-11",
            },
        )
        assert cop_inc.status_code == 201
        cop_inc_id = cop_inc.json()["movement"]["id"]
        # Mark paid -> should add 400,000 / 4,000 = 100.0 USD (total 110.0 USD), NOT 400,010.0!
        patch_paid = await client.patch(
            f"/api/v1/movements/{cop_inc_id}",
            headers=auth,
            json={"status": "paid"},
        )
        assert patch_paid.status_code == 200
        morse_usd = next(
            a
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
            if a["name"] == "Morse USD"
        )
        assert morse_usd["balance"] == 110.0
        # Revert to pending -> back to 10.0 USD cleanly
        await client.patch(
            f"/api/v1/movements/{cop_inc_id}",
            headers=auth,
            json={"status": "pending"},
        )
        morse_reverted = next(
            a
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
            if a["name"] == "Morse USD"
        )
        assert morse_reverted["balance"] == 10.0

        # Regression (Hallazgo 6): PUT /movements/{id} and PUT /goals/{id} accept updated_at from mobile sync queues
        put_mov = await client.put(
            f"/api/v1/movements/{cop_inc_id}",
            headers=auth,
            json={
                "space_id": sp["id"],
                "date": "2026-12-11",
                "type": "income",
                "amount": 400000,
                "status": "pending",
                "account": "Morse USD",
                "updated_at": "2026-12-16T00:00:00Z",
            },
        )
        assert put_mov.status_code == 200

        goal_res = await client.post(
            "/api/v1/goals",
            headers=auth,
            json={"space_id": sp["id"], "name": "Emergencia", "target": 10000000},
        )
        assert goal_res.status_code == 201
        goal_id = goal_res.json()["goal"]["id"]
        put_goal = await client.put(
            f"/api/v1/goals/{goal_id}",
            headers=auth,
            json={
                "space_id": sp["id"],
                "name": "Emergencia",
                "target": 11700000,
                "updated_at": "2026-12-16T00:00:00Z",
            },
        )
        assert put_goal.status_code == 200

        # Regression (Hallazgo 3): GET /goals counts ONLY paid savings in `saved` and separates pending in `pending_saved`
        await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "space_id": sp["id"],
                "type": "saving",
                "amount": 2000000,
                "goal_id": goal_id,
                "status": "pending",
                "date": "2026-12-16",
            },
        )
        await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "space_id": sp["id"],
                "type": "saving",
                "amount": 500000,
                "goal_id": goal_id,
                "status": "paid",
                "date": "2026-12-16",
            },
        )
        goals_list = (await client.get("/api/v1/goals", headers=auth)).json()["goals"]
        emerg = next(g for g in goals_list if g["id"] == goal_id)
        assert emerg["saved"] == 500000
        assert emerg["pending_saved"] == 2000000


async def test_mobile_put_reconciles_once_and_undo_restores_soft_deleted_rows() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    store.accounts = [
        {
            "id": "a",
            "user_id": "user_a",
            "space_id": "space_a",
            "name": "Morse",
            "currency": "USD",
            "balance": 100.0,
        }
    ]
    url = "/api/v1/movements/mv_mobile"
    body = {
        "space_id": "space_a",
        "type": "expense",
        "amount": 40000,
        "date": "2026-12-11",
        "account": "Morse",
        "fx_rate": 4000,
        "id": "other",
        "user_id": "user_b",
        "deleted_at": "2026-12-01",
    }
    async with make_client(store) as client:
        assert (
            await client.put(url, headers=auth, json={**body, "space_id": "space_b"})
        ).status_code == 404
        for status, balance in [
            ("planned", 100),
            ("pending", 100),
            ("paid", 90),
            ("paid", 90),
            ("cancelled", 100),
            ("paid", 90),
        ]:
            res = await client.put(url, headers=auth, json={**body, "status": status})
            assert res.status_code == 200
            saved = res.json()["movement"]
            assert saved["id"] == "mv_mobile" and saved["user_id"] == "user_a"
            assert saved["deleted_at"] is None
            assert store.accounts[0]["balance"] == balance
        assert (await client.patch(url, headers=auth, json={"status": None})).status_code == 400
        assert (
            await client.put(url, headers=auth, json={**body, "amount": 80000})
        ).status_code == 200
        assert store.accounts[0]["balance"] == 80
        assert (await client.delete(url, headers=auth)).status_code == 200
        assert store.accounts[0]["balance"] == 100
        assert (await client.put(url, headers=auth, json=body)).status_code == 200
        assert store.accounts[0]["balance"] == 90
        assert store.movements[-1]["deleted_at"] is None


async def test_usd_liabilities_and_cycle_are_reported_in_cop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.router.current_iso_date", lambda: "2026-12-15")
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    store.spaces[0]["cycle_start_day"] = 10
    store.credit_cards = [
        {
            "id": "cc",
            "user_id": "user_a",
            "space_id": "space_a",
            "name": "Travel",
            "currency": "USD",
            "current_balance": 50,
            "statement_balance": 50,
        }
    ]
    store.loans = [
        {
            "id": "ln",
            "user_id": "user_a",
            "space_id": "space_a",
            "name": "Study",
            "currency": "USD",
            "principal": 100,
            "balance": 100,
            "term_months": 2,
            "cuota": 50,
            "first_due_date": "2027-01-09",
        }
    ]
    store.accounts = [
        {
            "id": "a",
            "user_id": "user_a",
            "space_id": "space_a",
            "name": "Nequi",
            "currency": "COP",
            "balance": 500000,
        }
    ]
    async with make_client(store) as client:
        assert (
            await client.post(
                "/api/v1/fx",
                headers=auth,
                json={"date": "2026-12-15", "base": "USD", "quote": "COP", "rate": 4000},
            )
        ).is_success
        entries: list[tuple[MovementType, int, MovementStatus]] = [
            (MovementType.INCOME, 1000000, MovementStatus.PAID),
            (MovementType.SAVING, 50000, MovementStatus.PLANNED),
            (MovementType.LOAN_PAYMENT, 200000, MovementStatus.PENDING),
            (MovementType.EXPENSE, 30000, MovementStatus.PENDING),
        ]
        for kind, amount, status in entries:
            store.movements.append(
                {
                    "id": kind,
                    "space_id": "space_a",
                    "user_id": "user_a",
                    "date": "2027-01-09",
                    "type": kind,
                    "amount": amount,
                    "status": status,
                }
            )
        summary = (await client.get("/api/v1/summary", headers=auth)).json()["summary"]
        assert summary["total_debt"] == 600000
        assert summary["scheduled_loan_payments_total"] == 200000
        assert summary["projected_free_cash"] == 720000
        assert summary["expense"] == 0 and summary["saving"] == 0
        for path, amount in [("credit-cards/cc", 40000), ("loans/ln", 10)]:
            pay = await client.post(
                f"/api/v1/{path}/payments",
                headers=auth,
                json={"account": "Nequi", "amount": amount},
            )
            assert pay.status_code == 201 and pay.json()["movement"]["amount"] == 40000
        assert store.accounts[0]["balance"] == 420000
        assert store.loans[0]["balance"] == 90
        assert store.credit_cards[0]["current_balance"] == 40


async def test_card_preview_is_read_only() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        response = await client.post(
            "/api/v1/movements?dry_run=true",
            headers={"Authorization": f"Bearer {KEY_USER_A}"},
            json={"credit_card": "Preview", "amount": 1000, "type": "expense"},
        )
        assert response.status_code == 200
        assert not store.spaces[0]["credit_cards"] and not store.credit_cards


async def test_aggregates_include_all_pages_and_only_paid_expenses() -> None:
    store = create_seeded_store()
    store.goals.append(
        {"id": "g", "user_id": "user_a", "space_id": "space_a", "name": "Fund", "target": 5000}
    )
    for i in range(2100):
        store.movements.append(
            {
                "id": str(i),
                "user_id": "user_a",
                "space_id": "space_a",
                "type": "saving",
                "goal_id": "g",
                "date": "2026-12-10",
                "amount": 1,
                "status": "paid",
            }
        )
    store.movements.append(
        {
            "id": "later",
            "user_id": "user_a",
            "space_id": "space_a",
            "type": "expense",
            "category": "Mercado",
            "date": "2026-12-10",
            "amount": 500,
            "status": "planned",
        }
    )
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        goals = (await client.get("/api/v1/goals", headers=auth)).json()["goals"]
        assert goals[0]["saved"] == 2100
        summary = (await client.get("/api/v1/summary?ym=2026-12", headers=auth)).json()["summary"]
        assert summary["saving"] == 2100 and summary["pending_expense_total"] == 500
        following = (await client.get("/api/v1/summary?ym=2027-01", headers=auth)).json()["summary"]
        assert following["opening_balance"] == -2100
        budgets = (await client.get("/api/v1/budgets?ym=2026-12", headers=auth)).json()["budgets"]
        assert budgets[0]["spent"] == 0


async def test_supabase_paging_keeps_filters_and_respects_list_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SupabaseStore("https://example.test", "test")
    calls: list[tuple[int, int]] = []

    async def read_page(method: str, path: str) -> list[MovementRecord]:
        query = parse_qs(path.split("?")[1])
        assert method == "GET" and query["user_id"] == ["eq.user_a"]
        assert query["space_id"] == ["eq.space_a"] and query["deleted_at"] == ["is.null"]
        offset, size = int(query["offset"][0]), int(query["limit"][0])
        calls.append((offset, size))
        return [{"id": str(i)} for i in range(offset, min(offset + size, 1042))]

    monkeypatch.setattr(store, "_request", read_page)
    rows = await store.list_movements("user_a", space_id="space_a", limit=None)
    assert len(rows) == 1042 and rows[-1]["id"] == "1041"
    assert calls == [(0, 500), (500, 500), (1000, 500)]
    calls.clear()
    assert len(await store.list_movements("user_a", space_id="space_a", limit=510)) == 510
    assert calls == [(0, 500), (500, 10)]


@pytest.mark.asyncio
async def test_audit_ssrf_transfers_query_bootstrap_sanitization_and_docs() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        unsafe_urls = [
            "http://example.com/hook",
            "https://localhost/hook",
            "https://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://192.168.1.10/hook",
        ]
        for url in unsafe_urls:
            wh_res = await client.post(
                "/api/v1/webhooks",
                headers=auth,
                json={"url": url, "events": ["movement.created"]},
            )
            assert wh_res.status_code == 400, f"Expected 400 for webhook {url}, got {wh_res.text}"

            push_res = await client.post(
                "/api/v1/push/subscriptions",
                headers=auth,
                json={
                    "kind": "web_push",
                    "endpoint": url,
                    "p256dh": "test-p256dh-key",
                    "auth": "test-auth-secret",
                },
            )
            assert push_res.status_code == 400, f"Expected 400 for push {url}, got {push_res.text}"

        valid_wh = await client.post(
            "/api/v1/webhooks",
            headers=auth,
            json={"url": "https://hooks.example.com/goldvault", "events": ["movement.created"]},
        )
        assert valid_wh.status_code == 201

        valid_push = await client.post(
            "/api/v1/push/subscriptions",
            headers=auth,
            json={
                "kind": "web_push",
                "endpoint": "https://fcm.googleapis.com/fcm/send/sub123",
                "p256dh": "test-p256dh-key",
                "auth": "test-auth-secret",
            },
        )
        assert valid_push.status_code == 201

        # Strict query validation on GET /api/v1/transfers
        bad_param = await client.get("/api/v1/transfers?unknown_param=1", headers=auth)
        assert bad_param.status_code == 400
        bad_date = await client.get("/api/v1/transfers?from=bad-date", headers=auth)
        assert bad_date.status_code == 400

        # Bootstrap strips internal _gv_adj_delta bookkeeping key and exposes signed_amount
        await store.create_movement(
            {
                "id": "mv_adj_bootstrap_test",
                "user_id": "user_a",
                "space_id": "space_main",
                "date": "2026-12-20",
                "type": MovementType.ADJUSTMENT,
                "desc": "Ajuste centavos",
                "amount": 1251,
                "account": "Efectivo",
                "payment_method": "account",
                "status": MovementStatus.PAID,
                "orig_amount": 1250.5,
                "installments": {"_gv_adj_delta": -1250.5},
            }
        )
        boot = await client.get("/api/v1/bootstrap", headers=auth)
        assert boot.status_code == 200
        adj_rows = [m for m in boot.json()["movements"] if m["id"] == "mv_adj_bootstrap_test"]
        assert len(adj_rows) == 1
        assert adj_rows[0]["signed_amount"] == -1250.5
        assert adj_rows[0]["amount"] == 1250.5
        assert adj_rows[0].get("installments") is None

        # Docs page reflects APP_VERSION and all 37 MCP tools
        docs = await client.get("/docs")
        assert docs.status_code == 200
        assert "Available MCP Tools (37)" in docs.text
        assert f"FastAPI v{APP_VERSION}" in docs.text
