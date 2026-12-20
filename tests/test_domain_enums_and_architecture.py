from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from app.data.supabase_store import SupabaseStore, _pack_legacy_loan, _unpack_loan
from app.domain.enums import (
    APP_VERSION,
    LEGACY_DB_STATUSES,
    LEGACY_DB_TYPES,
    NON_EXPENSE_TYPES,
    OPEN_PENDING_STATUSES,
    SAVINGS_ACCOUNT_TYPES,
    SPECIALIZED_MOVEMENT_TYPES,
    AccountType,
    ApiScope,
    AuthMethod,
    BudgetPeriod,
    CurrencyCode,
    InterestBasis,
    MovementStatus,
    MovementType,
    PaymentMethod,
    WebhookEvent,
)
from app.main import create_app
from app.mcp.server import MCP_TOOL_NAMES, _tool_definitions
from app.services.fx_service import fetch_historical_fx_rate, fetch_live_fx_rate
from app.services.ledger_service import resolve_default_space
from app.types import (
    AccountStore,
    AuthStore,
    CreditCardStore,
    FxStore,
    GoalStore,
    GoldVaultStore,
    LoanStore,
    MovementStore,
    ProfileStore,
    RecurringStore,
    SpaceStore,
    WebhookStore,
)
from tests.test_api_mcp_security import (
    KEY_USER_A,
    InMemoryGoldVaultStore,
    create_seeded_store,
    make_client,
)


def test_app_version_single_source_of_truth() -> None:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == APP_VERSION

    app = create_app(store_override=create_seeded_store())
    assert app.version == APP_VERSION
    assert app.openapi()["info"]["version"] == APP_VERSION


def test_domain_enums_wire_values_and_groupings() -> None:
    assert {e.value for e in MovementType} == {
        "expense",
        "income",
        "saving",
        "adjustment",
        "transfer",
        "card_payment",
        "loan_payment",
    }
    assert {e.value for e in MovementStatus} == {"paid", "pending", "planned", "cancelled"}
    assert {e.value for e in PaymentMethod} == {"account", "credit_card"}
    assert {e.value for e in AccountType} == {"bank", "savings", "pocket", "wallet", "cash"}
    assert {e.value for e in CurrencyCode} == {"COP", "USD"}
    assert {e.value for e in BudgetPeriod} == {"cycle", "month"}
    assert {e.value for e in WebhookEvent} == {
        "movement.created",
        "movement.updated",
        "movement.deleted",
    }
    assert {e.value for e in ApiScope} == {"read", "write"}
    assert {e.value for e in AuthMethod} == {"api-key", "jwt"}

    assert {MovementType.EXPENSE, MovementType.SAVING, MovementType.INCOME} == LEGACY_DB_TYPES
    assert {
        MovementStatus.PAID,
        MovementStatus.PENDING,
        MovementStatus.CANCELLED,
    } == LEGACY_DB_STATUSES
    assert MovementType.EXPENSE not in NON_EXPENSE_TYPES
    assert SPECIALIZED_MOVEMENT_TYPES.issubset(NON_EXPENSE_TYPES)
    assert {AccountType.SAVINGS, AccountType.POCKET} == SAVINGS_ACCOUNT_TYPES
    assert {MovementStatus.PENDING, MovementStatus.PLANNED} == OPEN_PENDING_STATUSES


def test_isp_store_protocols_implemented_by_concrete_stores() -> None:
    protocols = (
        AuthStore,
        ProfileStore,
        SpaceStore,
        MovementStore,
        GoalStore,
        AccountStore,
        CreditCardStore,
        LoanStore,
        RecurringStore,
        FxStore,
        WebhookStore,
        GoldVaultStore,
    )
    mem_store = InMemoryGoldVaultStore()
    sb_store = SupabaseStore("https://example.supabase.co", "service-role-test")

    for proto in protocols:
        assert isinstance(mem_store, proto), f"InMemoryGoldVaultStore missing {proto.__name__}"
        assert isinstance(sb_store, proto), f"SupabaseStore missing {proto.__name__}"


def test_openapi_schema_has_no_dangling_refs_and_matches_domain_enums() -> None:
    app = create_app(store_override=create_seeded_store())
    spec = app.openapi()
    schemas = spec["components"]["schemas"]

    # Every $ref in paths must resolve to a defined schema in components.schemas
    def _collect_refs(node: object) -> list[str]:
        refs: list[str] = []
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                refs.append(ref)
            for v in node.values():
                refs.extend(_collect_refs(v))
        elif isinstance(node, list):
            for item in node:
                refs.extend(_collect_refs(item))
        return refs

    all_refs = _collect_refs(spec["paths"]) + _collect_refs(schemas)
    for ref in all_refs:
        assert ref.startswith("#/components/schemas/")
        name = ref.removeprefix("#/components/schemas/")
        assert name in schemas, f"Dangling OpenAPI schema ref: {ref}"

    assert set(schemas["MovementType"]["enum"]) == {e.value for e in MovementType}
    assert set(schemas["MovementStatus"]["enum"]) == {e.value for e in MovementStatus}
    assert set(schemas["PaymentMethod"]["enum"]) == {e.value for e in PaymentMethod}
    assert set(schemas["AccountType"]["enum"]) == {e.value for e in AccountType}
    assert set(schemas["CurrencyCode"]["enum"]) == {e.value for e in CurrencyCode}
    assert set(schemas["BudgetPeriod"]["enum"]) == {e.value for e in BudgetPeriod}
    assert set(schemas["WebhookEvent"]["enum"]) == {e.value for e in WebhookEvent}
    assert set(schemas["ApiScope"]["enum"]) == {e.value for e in ApiScope}


def test_mcp_tool_schemas_stay_in_sync_with_domain_enums() -> None:
    tools = {t["name"]: t for t in _tool_definitions()}
    assert tools["update_movement"]["inputSchema"]["properties"]["payment_method"]["enum"] == [
        m.value for m in PaymentMethod
    ]
    assert tools["update_movement"]["inputSchema"]["properties"]["status"]["enum"] == [
        s.value for s in MovementStatus
    ]
    assert tools["update_account_balance"]["inputSchema"]["properties"]["type"]["enum"] == [
        t.value for t in AccountType
    ]
    assert tools["update_credit_card"]["inputSchema"]["properties"]["currency"]["enum"] == [
        c.value for c in CurrencyCode
    ]
    assert tools["pay_credit_card"]["inputSchema"]["properties"]["currency"]["enum"] == [
        c.value for c in CurrencyCode
    ]


def test_modular_router_mounts_all_expected_v1_routes() -> None:
    app = create_app(store_override=create_seeded_store())
    paths = set(app.openapi()["paths"].keys())
    expected = {
        "/api/v1/bootstrap",
        "/api/v1/profile",
        "/api/v1/api-keys",
        "/api/v1/spaces",
        "/api/v1/spaces/{space_id}",
        "/api/v1/accounts",
        "/api/v1/accounts/{account_id}",
        "/api/v1/accounts/{account_id}/adjustments",
        "/api/v1/credit-cards",
        "/api/v1/credit-cards/{card_id}",
        "/api/v1/credit-cards/{card_id}/payments",
        "/api/v1/loans",
        "/api/v1/loans/{loan_id}",
        "/api/v1/loans/{loan_id}/schedule",
        "/api/v1/loans/{loan_id}/payments",
        "/api/v1/transfers",
        "/api/v1/budgets",
        "/api/v1/budgets/{budget_id}",
        "/api/v1/recurring",
        "/api/v1/recurring/{rec_id}/skip",
        "/api/v1/recurring/{rec_id}/pay",
        "/api/v1/fx",
        "/api/v1/webhooks",
        "/api/v1/webhooks/{webhook_id}",
        "/api/v1/summary",
        "/api/v1/movements",
        "/api/v1/movements/batch",
        "/api/v1/movements/{movement_id}",
        "/api/v1/goals",
        "/api/v1/goals/{goal_id}",
    }
    assert expected.issubset(paths)


@pytest.mark.asyncio
async def test_service_layer_fx_identity_and_space_resolution() -> None:
    assert await fetch_live_fx_rate(CurrencyCode.COP, CurrencyCode.COP) == (1.0, "identity")
    assert await fetch_historical_fx_rate("2026-01-01", CurrencyCode.USD, CurrencyCode.USD) == (
        1.0,
        "identity",
    )
    spaces = [{"id": "space_a", "name": "Personal"}, {"id": "space_b", "name": "Work"}]
    assert resolve_default_space(spaces) == spaces[0]  # type: ignore[arg-type]
    assert resolve_default_space(spaces, "space_b") == spaces[1]  # type: ignore[arg-type]
    assert resolve_default_space(spaces, "missing") is None  # type: ignore[arg-type]
    assert resolve_default_space([]) is None

    store = create_seeded_store()
    async with make_client(store) as client:
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["version"] == APP_VERSION


@pytest.mark.asyncio
async def test_audit_defect_21_calendar_days_loan_schedule_matches_bank_table() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        create = await client.post(
            "/api/v1/loans",
            headers=auth,
            json={
                "name": "Libre inversion Nu",
                "principal": 10831905,
                "annual_rate": 28.93,
                "term_months": 12,
                "cuota": 1036514.46,
                "disbursement_date": "2026-12-03",
                "first_due_date": "2027-01-08",
                "payment_day": 8,
                "interest_basis": InterestBasis.CALENDAR_DAYS,
            },
        )
        assert create.status_code == 201
        loan_id = create.json()["loan"]["id"]
        assert create.json()["loan"]["interest_basis"] == InterestBasis.CALENDAR_DAYS
        assert create.json()["loan"]["disbursement_date"] == "2026-12-03"

        sched_res = await client.get(f"/api/v1/loans/{loan_id}/schedule", headers=auth)
        assert sched_res.status_code == 200
        rows = sched_res.json()["schedule"]
        assert len(rows) == 12
        assert rows[0]["days"] == 36
        # Matches Nu Colombia calendar-day interest (~274,839) vs 30-day estimate (~231,810)
        assert 274000 <= rows[0]["interest"] <= 276000
        assert rows[1]["days"] == 31
        assert rows[2]["days"] == 28
        assert rows[-1]["balance"] == 0.0
        total_principal = round(sum(r["principal"] for r in rows), 2)
        total_interest = round(sum(r["interest"] for r in rows), 2)
        assert total_principal == 10831905.0
        assert total_interest > 1_600_000.0

    # Zero-downtime legacy codec round-trip for loans table without new columns
    packed = _pack_legacy_loan(
        {
            "id": "ln_1",
            "notes": "Personal loan",
            "disbursement_date": "2026-12-03",
            "interest_basis": InterestBasis.CALENDAR_DAYS,
        }
    )
    assert "disbursement_date" not in packed
    unpacked = _unpack_loan(packed)  # type: ignore[arg-type]
    assert unpacked["notes"] == "Personal loan"
    assert unpacked["disbursement_date"] == "2026-12-03"
    assert unpacked["interest_basis"] == InterestBasis.CALENDAR_DAYS


@pytest.mark.asyncio
async def test_audit_defect_29_deleting_zero_balance_or_overpaid_card_payment_creates_no_phantom_debt() -> (
    None
):
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # Card with 0 current_balance and 0 statement_balance
        cc_res = await client.post(
            "/api/v1/credit-cards",
            headers=auth,
            json={"name": "Nu Cero"},
        )
        assert cc_res.status_code == 201
        card_id = cc_res.json()["credit_card"]["id"]

        # 1) Pay via POST /movements type=card_payment on 0-balance card, then delete
        mv_pay = await client.post(
            "/api/v1/movements",
            headers=auth,
            json={
                "type": "card_payment",
                "amount": 50000,
                "credit_card": "Nu Cero",
                "account": "Nequi",
                "date": "2026-12-19",
            },
        )
        assert mv_pay.status_code == 201
        assert mv_pay.json()["movement"].get("installments") is None
        mv_id = mv_pay.json()["movement"]["id"]

        cards_after_pay = {
            c["name"]: c
            for c in (await client.get("/api/v1/credit-cards", headers=auth)).json()["credit_cards"]
        }
        assert cards_after_pay["Nu Cero"]["current_balance"] == 0.0
        assert cards_after_pay["Nu Cero"]["statement_balance"] == 0.0

        assert (await client.delete(f"/api/v1/movements/{mv_id}", headers=auth)).status_code == 200
        cards_after_del = {
            c["name"]: c
            for c in (await client.get("/api/v1/credit-cards", headers=auth)).json()["credit_cards"]
        }
        assert cards_after_del["Nu Cero"]["current_balance"] == 0.0
        assert cards_after_del["Nu Cero"]["statement_balance"] == 0.0

        # 2) Overpay via POST /credit-cards/{id}/payments (debt 1000, pay 5000) then delete -> exact 1000
        assert (
            await client.patch(
                f"/api/v1/credit-cards/{card_id}",
                headers=auth,
                json={"current_balance": 1000, "statement_balance": 400},
            )
        ).status_code == 200
        direct_pay = await client.post(
            f"/api/v1/credit-cards/{card_id}/payments",
            headers=auth,
            json={"amount": 5000, "account": "Nequi", "date": "2026-12-19"},
        )
        assert direct_pay.status_code == 201
        assert direct_pay.json()["movement"].get("installments") is None
        direct_mv_id = direct_pay.json()["movement"]["id"]
        assert direct_pay.json()["credit_card"]["current_balance"] == 0.0
        assert direct_pay.json()["credit_card"]["statement_balance"] == 0.0

        assert (
            await client.delete(f"/api/v1/movements/{direct_mv_id}", headers=auth)
        ).status_code == 200
        cards_final = {
            c["name"]: c
            for c in (await client.get("/api/v1/credit-cards", headers=auth)).json()["credit_cards"]
        }
        assert cards_final["Nu Cero"]["current_balance"] == 1000.0
        assert cards_final["Nu Cero"]["statement_balance"] == 400.0


@pytest.mark.asyncio
async def test_audit_defects_19_22_23_24_27_28_openapi_servers_and_docs_parity() -> None:
    store = create_seeded_store()
    async with make_client(store) as client:
        openapi_res = await client.get("/openapi.json")
        assert openapi_res.status_code == 200
        spec = openapi_res.json()
        assert spec["info"]["version"] == APP_VERSION
        assert (
            spec.get("servers") and spec["servers"][0]["url"] == "https://goldvault-api.vercel.app"
        )

        summary_params = {p["name"] for p in spec["paths"]["/api/v1/summary"]["get"]["parameters"]}
        assert {"from", "to", "cycle", "ym"}.issubset(summary_params)
        assert "requestBody" in spec["paths"]["/api/v1/movements"]["post"]

        health = (await client.get("/health")).json()
        status = (await client.get("/status")).json()
        assert health["version"] == status["version"] == APP_VERSION
        assert set(health["mcp_tools"]) == set(MCP_TOOL_NAMES)
        assert set(status["mcp_tools"]) == set(MCP_TOOL_NAMES)

        docs_html = (await client.get("/docs")).text
        assert f"FastAPI v{APP_VERSION}" in docs_html
        for tool_name in MCP_TOOL_NAMES:
            assert tool_name in docs_html, f"/docs missing MCP tool {tool_name}"
        for expected_doc_token in (
            "/api-keys",
            "/bootstrap",
            "/profile",
            "/webhooks",
            "/budgets/:budget_id",
            "card_payment",
            "calendar_days",
            "/health",
        ):
            assert expected_doc_token in docs_html, f"/docs missing {expected_doc_token}"


@pytest.mark.asyncio
async def test_audit_defect_5_delete_space_via_rest_and_mcp_with_safety_guards() -> None:
    store = create_seeded_store()
    auth = {"Authorization": f"Bearer {KEY_USER_A}"}
    async with make_client(store) as client:
        # Cannot delete user's only space
        only_del = await client.delete("/api/v1/spaces/space_a", headers=auth)
        assert only_del.status_code == 400

        # Create a second empty space ("ejemplo") and delete it cleanly
        put_res = await client.put(
            "/api/v1/spaces/sp_ejemplo",
            headers=auth,
            json={
                "name": "ejemplo",
                "emoji": "💼",
                "categories": [{"name": "Otros", "icon": "✨"}],
                "accounts": ["Efectivo"],
                "credit_cards": [],
                "sources": ["Ingreso"],
            },
        )
        assert put_res.status_code == 200
        del_empty = await client.delete("/api/v1/spaces/sp_ejemplo", headers=auth)
        assert del_empty.status_code == 200
        assert del_empty.json()["deleted_id"] == "sp_ejemplo"

        # Non-empty space requires ?force=true (409 without it, 200 with force=true via MCP)
        assert (
            await client.put(
                "/api/v1/spaces/sp_temp",
                headers=auth,
                json={
                    "name": "Temporal",
                    "emoji": "💼",
                    "categories": [{"name": "Otros", "icon": "✨"}],
                    "accounts": ["Efectivo"],
                    "credit_cards": [],
                    "sources": ["Ingreso"],
                },
            )
        ).status_code == 200
        assert (
            await client.post(
                "/api/v1/movements",
                headers=auth,
                json={
                    "space_id": "sp_temp",
                    "type": "expense",
                    "amount": 5000,
                    "account": "Efectivo",
                    "desc": "Cafe",
                },
            )
        ).status_code == 201

        blocked = await client.delete("/api/v1/spaces/sp_temp", headers=auth)
        assert blocked.status_code == 409

        mcp_del = await client.post(
            "/mcp",
            headers=auth,
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "delete_space",
                    "arguments": {"space_id": "sp_temp", "force": True},
                },
            },
        )
        assert mcp_del.status_code == 200
        assert not mcp_del.json()["result"].get("isError")
        remaining_ids = [
            s["id"] for s in (await client.get("/api/v1/spaces", headers=auth)).json()["spaces"]
        ]
        assert remaining_ids == ["space_a"]
