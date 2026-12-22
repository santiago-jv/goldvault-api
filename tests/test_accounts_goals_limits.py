from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from tests.test_api_mcp_security import KEY_USER_A, create_seeded_store


def test_six_instinct_accounts_and_goals_limits() -> None:
    store = create_seeded_store()
    # Ensure ARQ is the first account in space_main to test #6 rigorously
    store.spaces[0]["accounts"] = ["ARQ", "Nu Bank", "Morse"]
    app = create_app(store_override=store)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {KEY_USER_A}"}

    # Seed ARQ at 0, Nu Bank at 1_000_000, Morse at 1470.12 USD
    assert (
        client.post(
            "/api/v1/accounts",
            headers=headers,
            json={"name": "ARQ", "type": "bank", "currency": "COP", "balance": 0},
        ).status_code
        in {200, 201}
    )
    assert (
        client.post(
            "/api/v1/accounts",
            headers=headers,
            json={"name": "Nu Bank", "type": "bank", "currency": "COP", "balance": 1000000},
        ).status_code
        in {200, 201}
    )
    assert (
        client.post(
            "/api/v1/accounts",
            headers=headers,
            json={"name": "Morse", "type": "bank", "currency": "USD", "balance": 1470.12},
        ).status_code
        in {200, 201}
    )

    # #1 & #4: Create excluded savings account with notes
    viena = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={
            "name": "Cajita Viena",
            "type": "savings",
            "currency": "COP",
            "balance": 510000,
            "excluded": True,
            "notes": "Plata de Viena (no es mía)",
        },
    )
    assert viena.status_code == 201
    v_acct = viena.json()["account"]
    assert v_acct["excluded"] is True
    assert v_acct["notes"] == "Plata de Viena (no es mía)"

    # Summary must exclude Cajita Viena from total_liquid_balance and savings_balance
    summary = client.get("/api/v1/summary", headers=headers).json()["summary"]
    assert summary["savings_balance"] == 0.0
    assert summary["excluded_balance"] == 510000.0

    # PATCH notes and excluded toggle
    patched = client.patch(
        f"/api/v1/accounts/{v_acct['id']}",
        headers=headers,
        json={"notes": "Actualizada", "excluded": False},
    )
    assert patched.status_code == 200
    assert patched.json()["account"]["notes"] == "Actualizada"
    assert patched.json()["account"]["excluded"] is False

    # Re-exclude Cajita Viena
    assert (
        client.patch(
            f"/api/v1/accounts/{v_acct['id']}",
            headers=headers,
            json={"excluded": True},
        ).status_code
        == 200
    )

    # #2 & #3: Create goal with manual saved progress (no movement needed)
    g_manual = client.post(
        "/api/v1/goals",
        headers=headers,
        json={"name": "Viaje", "target": 1000000, "saved": 500000},
    )
    assert g_manual.status_code == 201
    gm = g_manual.json()["goal"]
    assert gm["saved"] == 500000
    assert gm["progress_pct"] == 50
    assert gm["tracking_mode"] == "manual"

    # PATCH goal saved progress directly
    g_patch = client.patch(
        f"/api/v1/goals/{gm['id']}",
        headers=headers,
        json={"saved": 750000},
    )
    assert g_patch.status_code == 200
    assert g_patch.json()["goal"]["saved"] == 750000
    assert g_patch.json()["goal"]["progress_pct"] == 75

    # #3: Create goal linked to Cajita Viena (auto-synced balance, zero double counting)
    g_linked = client.post(
        "/api/v1/goals",
        headers=headers,
        json={"name": "Plata Viena", "target": 510000, "account": "Cajita Viena"},
    )
    assert g_linked.status_code == 201
    gl = g_linked.json()["goal"]
    assert gl["saved"] == 510000
    assert gl["progress_pct"] == 100
    assert gl["tracking_mode"] == "account"

    # #5: Adjustment preserves centavos in both balance and movement.amount
    adj = client.post(
        "/api/v1/accounts/acc_morse/adjustments",
        headers=headers,
        json={"amount": -311.12, "reason": "Saldo real 20 dic"},
    )
    assert adj.status_code == 201
    adj_body = adj.json()
    assert adj_body["account"]["balance"] == 1159.0
    assert adj_body["movement"]["amount"] == 311.12
    assert adj_body["movement"]["orig_amount"] == 311.12

    # #6: Saving movement without account MUST keep account=null and MUST NOT touch ARQ
    sav = client.post(
        "/api/v1/movements",
        headers=headers,
        json={
            "type": "saving",
            "amount": 500000,
            "date": "2026-12-21",
            "status": "paid",
            "goal_id": gm["id"],
        },
    )
    assert sav.status_code == 201
    assert sav.json()["movement"]["account"] is None

    accts = client.get("/api/v1/accounts", headers=headers).json()["accounts"]
    arq = next(a for a in accts if a["name"] == "ARQ")
    assert arq["balance"] == 0.0
