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

    # #7: Deleting an adjustment MUST revert the exact signed balance (including centavos)
    del_adj = client.delete(f"/api/v1/movements/{adj_body['movement']['id']}", headers=headers)
    assert del_adj.status_code == 200
    accts_after_del = client.get("/api/v1/accounts", headers=headers).json()["accounts"]
    morse_after = next(a for a in accts_after_del if a["name"] == "Morse")
    assert morse_after["balance"] == 1470.12

    # #8: PATCH /accounts/{id} balance creates an auditable adjustment movement, and DELETE reverts it
    patch_bal = client.patch(
        "/api/v1/accounts/acc_nu_bank",
        headers=headers,
        json={"balance": 850000, "reason": "Cuadre extracto"},
    )
    assert patch_bal.status_code == 200
    adj_mv = patch_bal.json()["adjustment_movement"]
    assert adj_mv["type"] == "adjustment"
    assert adj_mv["amount"] == 150000
    assert adj_mv["signed_amount"] == -150000

    assert client.delete(f"/api/v1/movements/{adj_mv['id']}", headers=headers).status_code == 200
    accts_reverted = client.get("/api/v1/accounts", headers=headers).json()["accounts"]
    nu_reverted = next(a for a in accts_reverted if a["name"] == "Nu Bank")
    assert nu_reverted["balance"] == 1000000.0

    # GET /api/v1/transfers lists transfers created via POST /api/v1/transfers
    tx = client.post(
        "/api/v1/transfers",
        headers=headers,
        json={
            "from_account": "Nu Bank",
            "to_account": "ARQ",
            "amount": 200000,
            "date": "2026-12-21",
            "note": "Pase a ARQ",
        },
    )
    assert tx.status_code == 201
    listed_tx = client.get("/api/v1/transfers", headers=headers)
    assert listed_tx.status_code == 200
    assert listed_tx.json()["count"] == 1
    assert listed_tx.json()["transfers"][0]["from_account"] == "Nu Bank"
    assert listed_tx.json()["transfers"][0]["to_account"] == "ARQ"

    # real_available subtracts savings, in-cycle pending expenses, upcoming pending expenses,
    # scheduled loan payments, and credit card debt
    cc_res = client.post(
        "/api/v1/credit-cards",
        headers=headers,
        json={"name": "RappiCard", "currency": "COP"},
    )
    assert cc_res.status_code in {200, 201}
    cc_id = cc_res.json()["credit_card"]["id"]
    assert (
        client.patch(
            f"/api/v1/credit-cards/{cc_id}",
            headers=headers,
            json={"current_balance": 150000},
        ).status_code
        == 200
    )
    # Pending expense inside current cycle + upcoming pending expense after cycle end
    assert (
        client.post(
            "/api/v1/movements",
            headers=headers,
            json={
                "type": "expense",
                "amount": 100000,
                "date": "2026-12-28",
                "desc": "Smart Fit",
                "account": "Nu Bank",
                "status": "pending",
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/movements",
            headers=headers,
            json={
                "type": "expense",
                "amount": 50000,
                "date": "2027-01-14",
                "desc": "Internet",
                "account": "Nu Bank",
                "status": "pending",
            },
        ).status_code
        == 201
    )
    # Pending saving must NOT be counted as pending expense
    assert (
        client.post(
            "/api/v1/movements",
            headers=headers,
            json={
                "type": "saving",
                "amount": 75000,
                "date": "2026-12-28",
                "desc": "Ahorro planeado",
                "status": "pending",
            },
        ).status_code
        == 201
    )

    s2 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()["summary"]
    assert s2["pending_expense_total"] == 100000
    assert s2["pending_saving_total"] == 75000
    assert s2["upcoming_pending_expense_total"] == 50000
    assert s2["all_pending_expense_total"] == 150000
    assert s2["credit_cards_debt_total"] == 150000.0
    expected_real = round(
        (s2["total_liquid_balance"] - s2["savings_balance"]) - 150000 - 150000.0, 2
    )
    assert s2["real_available"] == expected_real

