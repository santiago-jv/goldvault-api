from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from app.data.supabase_store import month_date_bounds
from app.main import create_app
from app.security.guardrails import reset_rate_limiter_for_tests, sha256_hex
from app.types import (
    ApiKeyRecord,
    GoalRecord,
    MovementRecord,
    ProfileRecord,
    PublicApiKeyRecord,
    SpaceRecord,
)

JWT_USER_A = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyX2EifQ.sigA"
KEY_USER_A = "gv_live_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1111"
KEY_USER_B = "gv_live_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb2222"
KEY_EXPIRED = "gv_live_cccccccccccccccccccccccccccccccccccc3333"
KEY_REVOKED = "gv_live_dddddddddddddddddddddddddddddddddddd4444"
KEY_READONLY = "gv_live_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee5555"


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
            "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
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
                self.api_keys[i] = {
                    **k,
                    "revoked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                }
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

    async def list_movements(
        self,
        user_id: str,
        *,
        space_id: str | None = None,
        ym: str | None = None,
        movement_type: str | None = None,
        status: str | None = None,
        updated_since: str | None = None,
        limit: int = 200,
    ) -> list[MovementRecord]:
        rows = [m for m in self.movements if m.get("user_id") == user_id]
        if space_id:
            rows = [m for m in rows if m.get("space_id") == space_id]
        if ym:
            start_d, end_d = month_date_bounds(ym)
            rows = [m for m in rows if start_d <= str(m.get("date", "")) <= end_d]
        if movement_type:
            rows = [m for m in rows if m.get("type") == movement_type]
        if status:
            rows = [m for m in rows if m.get("status") == status]
        if updated_since:
            rows = [
                m
                for m in rows
                if str(m.get("updated_at") or m.get("created_at") or "") >= updated_since
            ]
        return rows[:limit]

    async def create_movement(self, movement: MovementRecord) -> MovementRecord:
        self.movements.append(dict(movement))  # type: ignore[arg-type]
        return movement

    async def upsert_movement(self, movement: MovementRecord) -> MovementRecord:
        self.movements = [
            m
            for m in self.movements
            if not (
                m.get("user_id") == movement.get("user_id") and m.get("id") == movement.get("id")
            )
        ]
        self.movements.append(dict(movement))  # type: ignore[arg-type]
        return movement

    async def update_movement(
        self, user_id: str, movement_id: str, patch: dict[str, Any]
    ) -> MovementRecord | None:
        for i, m in enumerate(self.movements):
            if m.get("user_id") == user_id and m.get("id") == movement_id:
                updated: MovementRecord = {**m, **patch}  # type: ignore[typeddict-item]
                self.movements[i] = updated
                return updated
        return None

    async def delete_movement(self, user_id: str, movement_id: str) -> bool:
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

        health_res = await client.get("/health")
        assert health_res.status_code == 200
        health = health_res.json()
        assert health["ok"] is True
        assert health["runtime"] == "python-fastapi"
        assert health["auth"] == "api-key"
        assert len(health["mcp_tools"]) == 10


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
        sqli_ym = await client.get(f"/api/v1/summary?ym={sqli_ym_val}", headers=auth)
        assert sqli_ym.status_code == 400

        pg_filter = await client.get(
            f"/api/v1/movements?space_id={quote('space_a,user_id.neq.null')}", headers=auth
        )
        assert pg_filter.status_code == 400

        sqli_path_val = quote("mv_1' OR '1'='1")
        sqli_path = await client.delete(f"/api/v1/movements/{sqli_path_val}", headers=auth)
        assert sqli_path.status_code == 400

        mass_assign = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={"type": "expense", "amount": 15000, "user_id": "user_b"},
        )
        assert mass_assign.status_code == 400

        huge = await client.post(
            "/api/v1/movements",
            headers={**auth, "Content-Type": "application/json"},
            content=json.dumps({"type": "expense", "amount": 1000, "desc": "A" * 40_000}),
        )
        assert huge.status_code == 413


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


async def test_full_rest_crud_and_summary_calculations() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        inc = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "income",
                "amount": 3000000,
                "desc": "Nómina noviembre",
                "date": "2026-11-01",
            },
        )
        assert inc.status_code == 201

        exp = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 200000,
                "desc": "Supermercado",
                "category": "Mercado",
                "account": "Nequi",
                "date": "2026-11-05",
            },
        )
        assert exp.status_code == 201
        mov_id = exp.json()["movement"]["id"]

        summary = (await client.get("/api/v1/summary?ym=2026-11", headers=auth)).json()["summary"]
        assert summary["income"] == 3000000
        assert summary["expense"] == 200000
        assert summary["available"] == 2800000
        assert summary["by_category"][0]["budget_pct"] == 25

        assert (await client.delete(f"/api/v1/movements/{mov_id}", headers=auth)).status_code == 200


async def test_authenticated_mcp_streamable_http_tools() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        unauth = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        )
        assert unauth.status_code == 401

        auth = {"Authorization": f"Bearer {KEY_USER_A}"}
        listed = await client.post(
            "/mcp",
            headers=auth,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert listed.status_code == 200
        tool_names = [t["name"] for t in listed.json()["result"]["tools"]]
        assert "create_movement" in tool_names
        assert "create_credit_card" in tool_names
        assert len(tool_names) == 10

        called = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "create_movement",
                    "arguments": {
                        "type": "expense",
                        "amount": 45000,
                        "desc": "Cena con amigos",
                        "category": "Comida",
                        "account": "Nequi",
                        "date": "2026-11-28",
                    },
                },
            },
        )
        assert called.status_code == 200
        result = called.json()["result"]
        assert result["isError"] is False
        payload = json.loads(result["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["movement"]["amount"] == 45000
        assert payload["movement"]["user_id"] == "user_a"


async def test_enforces_rate_limiting_with_429_and_retry_after() -> None:
    store = create_seeded_store()
    async with make_client(store, env={"RATE_LIMIT_PER_MINUTE": "3"}) as client:
        for _ in range(3):
            ok_res = await client.get("/health", headers={"CF-Connecting-IP": "203.0.113.55"})
            assert ok_res.status_code == 200
        blocked = await client.get("/health", headers={"CF-Connecting-IP": "203.0.113.55"})
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers


async def test_supabase_jwt_bootstrap_and_jwt_only_api_key_lifecycle() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        # API key cannot create other API keys (403)
        esc = await client.post(
            "/api/v1/api-keys",
            headers={"Authorization": f"Bearer {KEY_USER_A}"},
            json={"name": "Escalated Key"},
        )
        assert esc.status_code == 403

        jwt_headers = {"Authorization": f"Bearer {JWT_USER_A}"}
        boot = await client.get("/api/v1/bootstrap", headers=jwt_headers)
        assert boot.status_code == 200
        assert len(boot.json()["spaces"]) == 1

        created = await client.post(
            "/api/v1/api-keys",
            headers=jwt_headers,
            json={"name": "Claude Desktop", "expires_in_days": 90},
        )
        assert created.status_code == 201
        created_data = created.json()
        assert created_data["secret"].startswith("gv_live_")

        rot = await client.post(
            f"/api/v1/api-keys/{created_data['api_key']['id']}/rotate", headers=jwt_headers
        )
        assert rot.status_code == 200
        new_secret = rot.json()["secret"]
        assert new_secret != created_data["secret"]

        assert (
            await client.get(
                "/api/v1/spaces", headers={"Authorization": f"Bearer {created_data['secret']}"}
            )
        ).status_code == 401
        assert (
            await client.get("/api/v1/spaces", headers={"Authorization": f"Bearer {new_secret}"})
        ).status_code == 200


async def test_usd_movements_auto_convert_to_cop() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        res = await client.post(
            "/api/v1/movements",
            headers={"Authorization": f"Bearer {KEY_USER_A}"},
            json={
                "type": "expense",
                "amount": 20.5,
                "currency": "USD",
                "fx_rate": 4000,
                "desc": "Claude Pro",
                "category": "Suscripciones",
                "account": "Morse",
                "date": "2026-11-28",
            },
        )
        assert res.status_code == 201
        mv = res.json()["movement"]
        assert mv["amount"] == 82000
        assert mv["orig_currency"] == "USD"
        assert mv["orig_amount"] == 20.5
        assert mv["fx_rate"] == 4000


async def test_credit_cards_management_shorthand_and_summary_breakdown() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        add_card = await client.post(
            "/api/v1/credit-cards", headers=auth, json={"name": "Nu Crédito"}
        )
        assert add_card.status_code == 201
        assert add_card.json()["credit_cards"] == ["Nu Crédito"]

        card_exp = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "expense",
                "amount": 150000,
                "desc": "Vuelo nacional",
                "category": "Transporte",
                "credit_card": "Visa Bancolombia",
                "date": "2026-11-20",
            },
        )
        assert card_exp.status_code == 201
        mv = card_exp.json()["movement"]
        assert mv["payment_method"] == "credit_card"
        assert mv["account"] == "Visa Bancolombia"

        summary = (await client.get("/api/v1/summary?ym=2026-11", headers=auth)).json()["summary"]
        assert summary["by_credit_card"]["Visa Bancolombia"] == 150000
        assert "Visa Bancolombia" not in summary["by_account"]

        del_card = await client.delete(f"/api/v1/credit-cards/{quote('Nu Crédito')}", headers=auth)
        assert del_card.status_code == 200
        assert del_card.json()["credit_cards"] == ["Visa Bancolombia"]


async def test_month_date_bounds_incremental_sync_and_collection_endpoints() -> None:
    assert month_date_bounds("2026-11") == ("2026-11-01", "2026-11-30")
    assert month_date_bounds("2026-02") == ("2026-02-01", "2026-02-28")
    assert month_date_bounds("2024-02") == ("2024-02-01", "2024-02-29")
    assert month_date_bounds("2026-12") == ("2026-12-01", "2026-12-31")

    store = create_seeded_store()
    store.movements.extend(
        [
            {
                "id": "mv_old",
                "user_id": "user_a",
                "space_id": "space_a",
                "date": "2026-11-02",
                "type": "expense",
                "desc": "Old expense",
                "amount": 50000,
                "category": "Mercado",
                "account": "Nequi",
                "payment_method": "account",
                "status": "paid",
                "updated_at": "2026-11-02T10:00:00Z",
            },
            {
                "id": "mv_new",
                "user_id": "user_a",
                "space_id": "space_a",
                "date": "2026-11-25",
                "type": "expense",
                "desc": "Recent expense",
                "amount": 150000,
                "category": "Mercado",
                "account": "Nu Crédito",
                "payment_method": "credit_card",
                "status": "paid",
                "updated_at": "2026-11-25T18:30:00Z",
            },
        ]
    )
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        inc = await client.get("/api/v1/movements?updated_since=2026-11-20T00:00:00Z", headers=auth)
        assert inc.status_code == 200
        inc_data = inc.json()
        assert inc_data["count"] == 1
        assert inc_data["movements"][0]["id"] == "mv_new"

        accts = await client.get("/api/v1/accounts", headers=auth)
        assert accts.status_code == 200
        assert "Morse" in accts.json()["accounts"]

        cards = await client.get("/api/v1/credit-cards", headers=auth)
        assert cards.status_code == 200
        assert cards.json()["credit_cards"] == []

        budgets = await client.get("/api/v1/budgets?ym=2026-11", headers=auth)
        assert budgets.status_code == 200
        b_item = budgets.json()["budgets"][0]
        assert b_item["category"] == "Mercado"
        assert b_item["spent"] == 200000
        assert b_item["remaining"] == 600000
        assert b_item["budget_pct"] == 25

        upd_budget = await client.put(
            "/api/v1/budgets",
            headers=auth,
            json={"category": "Transporte", "amount": 300000},
        )
        assert upd_budget.status_code == 200
        assert upd_budget.json()["budgets"]["Transporte"] == 300000
