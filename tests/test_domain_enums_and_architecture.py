from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from app.data.supabase_store import SupabaseStore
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
    MovementStatus,
    MovementType,
    PaymentMethod,
    WebhookEvent,
)
from app.main import create_app
from app.mcp.server import _tool_definitions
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
from tests.test_api_mcp_security import InMemoryGoldVaultStore, create_seeded_store, make_client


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
