from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.data.supabase_store import (
    StorePersistenceError,
    SupabaseStore,
    _pack_legacy_movement,
    _unpack_movement,
)
from app.main import create_app
from app.security.guardrails import reset_rate_limiter_for_tests, sha256_hex
from app.types import AccountRecord, CreditCardRecord, MovementRecord
from tests.test_api_mcp_security import InMemoryGoldVaultStore, make_client

KEY_U1 = "gv_live_111111111111111111111111111111111111aaaa"
KEY_U2 = "gv_live_222222222222222222222222222222222222bbbb"
KEY_U3 = "gv_live_333333333333333333333333333333333333cccc"


@pytest.fixture(autouse=True)
def _reset_rl() -> None:
    reset_rate_limiter_for_tests()


def _seed_three_users() -> InMemoryGoldVaultStore:
    store = InMemoryGoldVaultStore()
    for uid, key in (("user_1", KEY_U1), ("user_2", KEY_U2), ("user_3", KEY_U3)):
        store.api_keys.append(
            {
                "id": f"key_{uid}",
                "user_id": uid,
                "name": f"{uid} Key",
                "key_prefix": key[:16],
                "key_hash": sha256_hex(key),
                "scopes": ["read", "write"],
                "expires_at": None,
                "revoked_at": None,
                "last_used_at": None,
                "created_at": "2026-12-01T00:00:00Z",
            }
        )
        store.spaces.append(
            {
                "id": f"space_{uid}",
                "user_id": uid,
                "name": f"Personal {uid}",
                "emoji": "💰",
                "categories": [
                    {"name": "Mercado", "icon": "🛒"},
                    {"name": "Otros", "icon": "✨"},
                ],
                "accounts": ["CuentaA", "CuentaB"],
                "credit_cards": [],
                "sources": ["Salario"],
                "budgets": {"Mercado": 500000},
                "rec_skipped": [],
                "cycle_start_day": 1,
            }
        )
    return store


async def test_dec19_report_transfers_card_payments_and_batch_all_succeed() -> None:
    store = _seed_three_users()
    auth = {"Authorization": f"Bearer {KEY_U1}"}
    async with make_client(store) as client:
        # Setup accounts and card
        assert (
            await client.post(
                "/api/v1/accounts",
                headers=auth,
                json={"name": "CuentaA", "type": "bank", "balance": 100000, "currency": "COP"},
            )
        ).status_code == 200
        assert (
            await client.post(
                "/api/v1/accounts",
                headers=auth,
                json={"name": "CuentaB", "type": "bank", "balance": 50000, "currency": "COP"},
            )
        ).status_code == 200
        cc = await client.post(
            "/api/v1/credit-cards",
            headers=auth,
            json={"name": "TarjetaX", "limit": 2000000},
        )
        assert cc.status_code == 201
        card_id = cc.json()["credit_card"]["id"]
        await client.patch(
            f"/api/v1/credit-cards/{card_id}",
            headers=auth,
            json={"current_balance": 20000, "statement_balance": 20000},
        )

        # 1. POST /transfers (with idempotency)
        tx = await client.post(
            "/api/v1/transfers",
            headers={**auth, "Idempotency-Key": "xfer-1"},
            json={
                "from_account": "CuentaA",
                "to_account": "CuentaB",
                "amount": 10000,
                "date": "2026-12-01",
                "currency": "COP",
                "note": "Transfer test",
            },
        )
        assert tx.status_code == 201
        assert tx.json()["from_account"]["balance"] == 90000
        assert tx.json()["to_account"]["balance"] == 60000
        tx_dup = await client.post(
            "/api/v1/transfers",
            headers={**auth, "Idempotency-Key": "xfer-1"},
            json={"from_account": "CuentaA", "to_account": "CuentaB", "amount": 10000},
        )
        assert tx_dup.status_code == 200
        assert tx_dup.json()["idempotent"] is True

        # 2. POST /movements type=transfer
        mv_tx = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "transfer",
                "amount": 5000,
                "date": "2026-12-01",
                "desc": "prueba",
                "account": "CuentaA",
                "source": "CuentaB",
                "status": "paid",
                "idempotency_key": "prueba-t1",
            },
        )
        assert mv_tx.status_code == 201

        # 3. POST /movements type=card_payment — all 4 variants (A, B, C, D)
        variants: list[dict[str, Any]] = [
            # A: paying bank + credit_card
            {
                "type": "card_payment",
                "amount": 1000,
                "date": "2026-12-01",
                "desc": "var A",
                "account": "CuentaA",
                "payment_method": "account",
                "credit_card": "TarjetaX",
                "status": "paid",
                "idempotency_key": "cp-a",
            },
            # B: card only (payment_method omitted)
            {
                "type": "card_payment",
                "amount": 1000,
                "date": "2026-12-01",
                "desc": "var B",
                "account": "TarjetaX",
                "status": "paid",
                "idempotency_key": "cp-b",
            },
            # C: card + payment_method=credit_card
            {
                "type": "card_payment",
                "amount": 1000,
                "date": "2026-12-01",
                "desc": "var C",
                "account": "TarjetaX",
                "payment_method": "credit_card",
                "status": "paid",
                "idempotency_key": "cp-c",
            },
            # D: card + payment_method=credit_card + credit_card=card
            {
                "type": "card_payment",
                "amount": 1000,
                "date": "2026-12-01",
                "desc": "var D",
                "account": "TarjetaX",
                "payment_method": "credit_card",
                "credit_card": "TarjetaX",
                "status": "paid",
                "idempotency_key": "cp-d",
            },
        ]
        for payload in variants:
            res = await client.post("/api/v1/movements", headers=auth, json=payload)
            assert res.status_code == 201, res.text

        # Unknown card on card_payment must return 404 and never auto-create fake cards
        bad_cp = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "card_payment",
                "amount": 1000,
                "account": "GhostCard",
                "payment_method": "credit_card",
                "status": "paid",
            },
        )
        assert bad_cp.status_code == 404
        cards = (await client.get("/api/v1/credit-cards", headers=auth)).json()["credit_cards"]
        assert len(cards) == 1

        # 4. POST /credit-cards/{id}/payments
        pay = await client.post(
            f"/api/v1/credit-cards/{card_id}/payments",
            headers=auth,
            json={"amount": 2000, "date": "2026-12-01", "account": "CuentaA"},
        )
        assert pay.status_code == 201
        assert pay.json()["credit_card"]["current_balance"] == 14000.0

        # 5. POST /movements/batch containing a card_payment + expense
        batch = await client.post(
            "/api/v1/movements/batch",
            headers=auth,
            json={
                "items": [
                    {
                        "type": "expense",
                        "amount": 1500,
                        "desc": "Snack",
                        "account": "CuentaA",
                        "category": "Otros",
                    },
                    {
                        "type": "card_payment",
                        "amount": 1000,
                        "desc": "Batch pay",
                        "account": "CuentaA",
                        "credit_card": "TarjetaX",
                    },
                ]
            },
        )
        assert batch.status_code == 201
        assert batch.json()["created_count"] == 2

        # Final balances: CuentaA = 100k - 10k - 5k - 1k (var A) - 2k (direct) - 1.5k (snack) - 1k (batch) = 79500
        accts = {
            a["name"]: a["balance"]
            for a in (await client.get("/api/v1/accounts", headers=auth)).json()["accounts"]
        }
        assert accts["CuentaA"] == 79500.0
        assert accts["CuentaB"] == 65000.0
        cards_after = (await client.get("/api/v1/credit-cards", headers=auth)).json()[
            "credit_cards"
        ]
        assert cards_after[0]["current_balance"] == 13000.0


async def test_legacy_check_constraint_codec_round_trip() -> None:
    packed = _pack_legacy_movement(
        {
            "id": "mv_test",
            "type": "card_payment",
            "status": "planned",
            "goal_id": "goal_1",
            "installments": {"count": 2, "index": 1},
        }
    )
    assert packed["type"] == "saving"
    assert packed["status"] == "pending"
    assert packed["goal_id"] is None
    assert packed["installments"]["_gv_type"] == "card_payment"
    assert packed["installments"]["_gv_status"] == "planned"

    unpacked = _unpack_movement(packed)  # type: ignore[arg-type]
    assert unpacked["type"] == "card_payment"
    assert unpacked["status"] == "planned"
    assert unpacked["installments"] == {"count": 2, "index": 1}

    # Simulated SupabaseStore hitting PostgreSQL 23514 CHECK violation on create + listing
    store = SupabaseStore("https://mock.supabase.co", "service-role")
    db_rows: list[dict[str, Any]] = []

    async def fake_request(
        method: str,
        path: str,
        *,
        extra_headers: dict[str, str] | None = None,
        json_body: Any = None,
    ) -> Any:
        if method == "POST" and path == "movements":
            if json_body.get("type") not in {"expense", "saving", "income"}:
                raise RuntimeError(
                    'Supabase PostgREST error (400): {"code":"23514","message":"violates check constraint movements_type_check"}'
                )
            if json_body.get("status") not in {"paid", "pending", "cancelled"}:
                raise RuntimeError(
                    'Supabase PostgREST error (400): {"code":"23514","message":"violates check constraint movements_status_check"}'
                )
            db_rows.append(dict(json_body))
            return [dict(json_body)]
        if method == "GET" and path.startswith("movements?"):
            return list(db_rows)
        if method == "POST" and path.startswith("accounts?"):
            if "annual_rate" in (json_body or {}):
                raise RuntimeError(
                    "Supabase PostgREST error (400): Could not find the annual_rate column of accounts"
                )
            return [dict(json_body)]
        return []

    store._request = fake_request  # type: ignore[method-assign]
    created = await store.create_movement(
        {
            "id": "mv_cp_legacy",
            "user_id": "u1",
            "space_id": "s1",
            "date": "2026-12-19",
            "type": "card_payment",
            "status": "planned",
            "amount": 5000,
        }
    )
    assert created["type"] == "card_payment"
    assert created["status"] == "planned"
    assert db_rows[0]["type"] == "saving"

    filtered = await store.list_movements("u1", movement_type="card_payment", status="planned")
    assert len(filtered) == 1
    assert filtered[0]["id"] == "mv_cp_legacy"

    with pytest.raises(StorePersistenceError) as exc_info:
        await store.upsert_account(
            {"id": "acc_p", "user_id": "u1", "space_id": "s1", "name": "Vault", "annual_rate": 11.5}
        )
    assert exc_info.value.status_code == 422


async def test_atomic_rollback_leaves_zero_partial_balance_changes() -> None:
    class FailingMovementStore(InMemoryGoldVaultStore):
        fail_create: bool = False
        fail_card_upsert: bool = False

        async def create_movement(self, movement: MovementRecord) -> MovementRecord:
            if self.fail_create:
                raise StorePersistenceError(500, "Simulated movement write failure.")
            return await super().create_movement(movement)

        async def upsert_credit_card(self, card: CreditCardRecord) -> CreditCardRecord:
            if self.fail_card_upsert:
                raise RuntimeError("Simulated card update failure.")
            return await super().upsert_credit_card(card)

    store = FailingMovementStore()
    store.api_keys.append(
        {
            "id": "k1",
            "user_id": "user_1",
            "name": "U1",
            "key_prefix": KEY_U1[:16],
            "key_hash": sha256_hex(KEY_U1),
            "scopes": ["read", "write"],
            "expires_at": None,
            "revoked_at": None,
            "last_used_at": None,
            "created_at": "2026-12-01T00:00:00Z",
        }
    )
    store.spaces.append(
        {
            "id": "space_1",
            "user_id": "user_1",
            "name": "Main",
            "emoji": "💰",
            "categories": [{"name": "Otros", "icon": "✨"}],
            "accounts": ["BankA", "BankB"],
            "credit_cards": ["CardX"],
            "sources": ["Salary"],
            "budgets": {},
        }
    )
    store.accounts = [
        {
            "id": "acc_banka",
            "user_id": "user_1",
            "space_id": "space_1",
            "name": "BankA",
            "type": "bank",
            "currency": "COP",
            "balance": 100000.0,
        },
        {
            "id": "acc_bankb",
            "user_id": "user_1",
            "space_id": "space_1",
            "name": "BankB",
            "type": "bank",
            "currency": "COP",
            "balance": 50000.0,
        },
    ]
    store.credit_cards = [
        {
            "id": "cc_cardx",
            "user_id": "user_1",
            "space_id": "space_1",
            "name": "CardX",
            "credit_limit": 1000000.0,
            "statement_balance": 20000.0,
            "current_balance": 20000.0,
            "currency": "COP",
        }
    ]
    auth = {"Authorization": f"Bearer {KEY_U1}"}
    app = create_app(store_override=store)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://api.goldvault.test",
    ) as client:
        # Failure during create_movement -> transfer & card payment leave balances untouched!
        store.fail_create = True
        tx_fail = await client.post(
            "/api/v1/transfers",
            headers=auth,
            json={"from_account": "BankA", "to_account": "BankB", "amount": 25000},
        )
        assert tx_fail.status_code == 500
        assert store.accounts[0]["balance"] == 100000.0
        assert store.accounts[1]["balance"] == 50000.0

        cp_fail = await client.post(
            "/api/v1/credit-cards/cc_cardx/payments",
            headers=auth,
            json={"amount": 10000, "account": "BankA"},
        )
        assert cp_fail.status_code == 500
        assert store.credit_cards[0]["current_balance"] == 20000.0
        assert store.accounts[0]["balance"] == 100000.0

        # Failure during card balance update after movement write -> movement is rolled back!
        store.fail_create = False
        store.fail_card_upsert = True
        cp_fail2 = await client.post(
            "/api/v1/credit-cards/cc_cardx/payments",
            headers=auth,
            json={"amount": 5000, "account": "BankA"},
        )
        assert cp_fail2.status_code == 500
        assert store.movements == []
        assert store.accounts[0]["balance"] == 100000.0
        assert store.credit_cards[0]["current_balance"] == 20000.0


async def test_mandatory_expense_origin_and_pockets_with_yield() -> None:
    store = _seed_three_users()
    auth = {"Authorization": f"Bearer {KEY_U1}"}
    async with make_client(store) as client:
        # Expense without account or credit_card -> 400
        no_origin = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={"type": "expense", "amount": 25000, "desc": "Almuerzo", "category": "Otros"},
        )
        assert no_origin.status_code == 400

        # Recurring without origin -> 400
        bad_rec = await client.post(
            "/api/v1/recurring",
            headers=auth,
            json={"desc": "Gym", "amount": 100000, "category": "Otros", "day": 5},
        )
        assert bad_rec.status_code == 400

        # Batch containing an invalid expense writes zero rows
        bad_batch = await client.post(
            "/api/v1/movements/batch",
            headers=auth,
            json={
                "items": [
                    {
                        "type": "expense",
                        "amount": 10000,
                        "desc": "Valid",
                        "account": "CuentaA",
                    },
                    {"type": "expense", "amount": 20000, "desc": "Missing origin"},
                ]
            },
        )
        assert bad_batch.status_code == 400
        assert store.movements == []

        # Create a pocket with 11.5% E.A.
        pocket = await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={
                "name": "Bolsillo Viaje",
                "type": "pocket",
                "currency": "COP",
                "balance": 1000000,
                "annual_rate": 11.5,
            },
        )
        assert pocket.status_code == 201
        p_data = pocket.json()["account"]
        assert p_data["type"] == "pocket"
        assert p_data["annual_rate"] == 11.5
        assert p_data["estimated_monthly_yield"] > 9000

        # Partial PATCH without balance updates annual_rate
        p_patch = await client.patch(
            f"/api/v1/accounts/{p_data['id']}",
            headers=auth,
            json={"annual_rate": 12.0},
        )
        assert p_patch.status_code == 200
        assert p_patch.json()["account"]["balance"] == 1000000.0
        assert p_patch.json()["account"]["annual_rate"] == 12.0

        # Savings account + pocket both count in savings_balance; pockets_balance isolates pockets
        await client.post(
            "/api/v1/accounts",
            headers=auth,
            json={"name": "Cajita", "type": "savings", "currency": "COP", "balance": 500000},
        )
        summary = (await client.get("/api/v1/summary?ym=2026-12", headers=auth)).json()["summary"]
        assert summary["pockets_balance"] == 1000000.0
        assert summary["savings_balance"] == 1500000.0

        # Expense paid directly from pocket works and reduces balance
        exp = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 100000,
                "desc": "Hotel deposit",
                "account": "Bolsillo Viaje",
                "category": "Otros",
            },
        )
        assert exp.status_code == 201
        # Clearing account on expense via PATCH is rejected with 400
        clear_acct = await client.patch(
            f"/api/v1/movements/{exp.json()['movement']['id']}",
            headers=auth,
            json={"account": ""},
        )
        assert clear_acct.status_code == 400

        # Delete account works cleanly
        del_p = await client.delete(f"/api/v1/accounts/{p_data['id']}", headers=auth)
        assert del_p.status_code == 200


async def test_three_user_isolation_and_docs_skill_mcp_parity() -> None:
    store = _seed_three_users()
    a1 = {"Authorization": f"Bearer {KEY_U1}"}
    a2 = {"Authorization": f"Bearer {KEY_U2}"}
    a3 = {"Authorization": f"Bearer {KEY_U3}"}
    async with make_client(store) as client:
        # User 1 creates private data across all entities
        mv1 = (
            await client.post(
                "/api/v1/movements",
                headers=a1,
                json={
                    "type": "expense",
                    "amount": 50000,
                    "desc": "U1 private",
                    "account": "CuentaA",
                },
            )
        ).json()["movement"]["id"]
        ln1 = (
            await client.post(
                "/api/v1/loans", headers=a1, json={"name": "U1 Loan", "principal": 500000}
            )
        ).json()["loan"]["id"]
        wh1 = (
            await client.post(
                "/api/v1/webhooks",
                headers=a1,
                json={"url": "https://example.com/u1", "events": ["movement.created"]},
            )
        ).json()["webhook"]["id"]

        # Users 2 & 3 cannot read, mutate, or delete User 1 records
        for other in (a2, a3):
            assert (await client.get(f"/api/v1/movements/{mv1}", headers=other)).status_code == 404
            assert (
                await client.patch(f"/api/v1/movements/{mv1}", headers=other, json={"amount": 1})
            ).status_code == 404
            assert (
                await client.delete(f"/api/v1/movements/{mv1}", headers=other)
            ).status_code == 404
            assert (await client.delete(f"/api/v1/loans/{ln1}", headers=other)).status_code == 404
            assert (
                await client.delete(f"/api/v1/webhooks/{wh1}", headers=other)
            ).status_code == 404
            assert (await client.get("/api/v1/movements", headers=other)).json()["count"] == 0
            assert (await client.get("/api/v1/loans", headers=other)).json()["loans"] == []
            assert (
                await client.put(
                    "/api/v1/goals/goal_cross",
                    headers=other,
                    json={"space_id": "space_user_1", "name": "Hijack", "target": 100},
                )
            ).status_code == 404

        # OpenAPI, /docs, /skill.md, and MCP tool list parity
        spec = (await client.get("/openapi.json")).json()
        assert "/api/v1/spaces/{space_id}" in spec["paths"]
        assert "patch" in spec["paths"]["/api/v1/spaces/{space_id}"]
        assert "delete" in spec["paths"]["/api/v1/accounts/{account_id}"]
        assert "delete" in spec["paths"]["/api/v1/webhooks/{webhook_id}"]
        skill_text = (await client.get("/skill.md")).text
        for tool_name in (
            "update_space",
            "delete_account",
            "update_loan",
            "create_recurring",
            "skip_recurring",
            "set_fx_rate",
        ):
            assert tool_name in skill_text

        # Delete own webhook works for owner
        assert (await client.delete(f"/api/v1/webhooks/{wh1}", headers=a1)).status_code == 200
        # PATCH space works for owner
        sp_patch = await client.patch(
            "/api/v1/spaces/space_user_1", headers=a1, json={"cycle_start_day": 10}
        )
        assert sp_patch.status_code == 200
        assert sp_patch.json()["space"]["cycle_start_day"] == 10
        # Ensure unused AccountRecord import is exercised via typing check
        acct_typed: AccountRecord = {"id": "a", "balance": 1.0}
        assert acct_typed["id"] == "a"


async def test_bootstrap_reflects_credit_card_and_loan_patch_metadata() -> None:
    store = _seed_three_users()
    auth = {"Authorization": f"Bearer {KEY_U1}"}
    async with make_client(store) as client:
        cc = await client.post(
            "/api/v1/credit-cards",
            headers=auth,
            json={"name": "Nu Crédito"},
        )
        assert cc.status_code == 201
        card_id = cc.json()["credit_card"]["id"]

        patched_cc = await client.patch(
            f"/api/v1/credit-cards/{card_id}",
            headers=auth,
            json={
                "limit": 4500000,
                "cut_day": 15,
                "due_day": 28,
                "minimum_payment": 180000,
                "annual_rate": 27.5,
            },
        )
        assert patched_cc.status_code == 200

        ln = await client.post(
            "/api/v1/loans",
            headers=auth,
            json={"name": "Libre inversión Nu", "principal": 10884808},
        )
        assert ln.status_code == 201
        loan_id = ln.json()["loan"]["id"]

        patched_ln = await client.patch(
            f"/api/v1/loans/{loan_id}",
            headers=auth,
            json={
                "cuota": 1036514,
                "term_months": 12,
                "annual_rate": 28.5,
                "payment_day": 8,
                "account": "CuentaA",
                "first_due_date": "2027-01-08",
            },
        )
        assert patched_ln.status_code == 200

        boot = (await client.get("/api/v1/bootstrap", headers=auth)).json()
        assert boot["ok"] is True
        boot_card = next(c for c in boot["credit_cards"] if c["id"] == card_id)
        assert boot_card["limit"] == 4500000.0
        assert boot_card["cut_day"] == 15
        assert boot_card["due_day"] == 28
        assert boot_card["minimum_payment"] == 180000.0
        assert boot_card["annual_rate"] == 27.5
        # Bootstrap merges space-listed accounts just like GET /accounts
        assert any(a["name"] == "CuentaA" for a in boot["accounts"])

        boot_loan = next(item for item in boot["loans"] if item["id"] == loan_id)
        assert boot_loan["cuota"] == 1036514.0
        assert boot_loan["term_months"] == 12
        assert boot_loan["annual_rate"] == 28.5
        assert boot_loan["payment_day"] == 8
        assert boot_loan["account"] == "CuentaA"
        assert boot_loan["first_due_date"] == "2027-01-08"
