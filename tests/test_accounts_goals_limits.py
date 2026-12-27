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
    assert client.post(
        "/api/v1/accounts",
        headers=headers,
        json={"name": "ARQ", "type": "bank", "currency": "COP", "balance": 0},
    ).status_code in {200, 201}
    assert client.post(
        "/api/v1/accounts",
        headers=headers,
        json={"name": "Nu Bank", "type": "bank", "currency": "COP", "balance": 1000000},
    ).status_code in {200, 201}
    assert client.post(
        "/api/v1/accounts",
        headers=headers,
        json={"name": "Morse", "type": "bank", "currency": "USD", "balance": 1470.12},
    ).status_code in {200, 201}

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

    s2 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s2["pending_expense_total"] == 100000
    assert s2["pending_saving_total"] == 75000
    assert s2["upcoming_pending_expense_total"] == 50000
    assert s2["all_pending_expense_total"] == 150000
    assert s2["credit_cards_debt_total"] == 150000.0
    # Headline only subtracts pending expenses dated inside the cycle (not upcoming ones)
    expected_real = round(
        (s2["total_liquid_balance"] - s2["savings_balance"]) - 100000 - 150000.0, 2
    )
    assert s2["real_available"] == expected_real

    # A loan installment inside the cycle is subtracted once; a pocket that backs it covers it
    loan_res = client.post(
        "/api/v1/loans",
        headers=headers,
        json={
            "name": "Libre Nu",
            "principal": 1000000,
            "cuota": 100000,
            "term_months": 12,
            "first_due_date": "2027-01-08",
            "payment_day": 8,
        },
    )
    assert loan_res.status_code == 201
    s3 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s3["scheduled_loan_payments_total"] == 100000
    assert s3["savings_earmarked_for_loans"] == 0
    assert s3["uncovered_loan_payments_total"] == 100000
    assert s3["real_available"] == round(s2["real_available"] - 100000, 2)

    pocket = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={
            "name": "Cajita cuota",
            "type": "savings",
            "balance": 100000,
            "earmarked_loan_id": "Libre Nu",
        },
    )
    assert pocket.status_code in {200, 201}
    assert pocket.json()["account"]["earmarked_loan_id"] == "Libre Nu"
    s4 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s4["savings_earmarked_for_loans"] == 100000
    assert s4["uncovered_loan_payments_total"] == 0
    # Moving money into the earmarked pocket must not move the headline
    assert s4["real_available"] == s2["real_available"]

    # Case 1a: Paying the loan installment from the earmarked pocket leaves real_available unchanged
    loan_id = loan_res.json()["loan"]["id"]
    pay_res = client.post(
        f"/api/v1/loans/{loan_id}/payments",
        headers=headers,
        json={"amount": 100000, "date": "2027-01-08", "account": "Cajita cuota"},
    )
    assert pay_res.status_code == 201
    s_after_pay = client.get(
        "/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers
    ).json()["summary"]
    assert s_after_pay["real_available"] == s4["real_available"]

    # Case 1b: Name-based "cuota" pocket fallback (without explicit earmarked_loan_id)
    loan2_res = client.post(
        "/api/v1/loans",
        headers=headers,
        json={
            "name": "Libre Casa",
            "principal": 2000000,
            "cuota": 200000,
            "term_months": 12,
            "first_due_date": "2027-01-08",
            "payment_day": 8,
        },
    )
    assert loan2_res.status_code == 201
    cuota_pocket = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={
            "name": "Cajita cuota casa - 8 enero",
            "type": "savings",
            "balance": 200000,
        },
    )
    assert cuota_pocket.status_code in {200, 201}
    s_named = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_named["savings_earmarked_for_loans"] == 200000
    assert s_named["uncovered_loan_payments_total"] == 0
    assert s_named["real_available"] == s_after_pay["real_available"]

    # Case 2: Adding/deleting an upcoming pending expense after cutoff does NOT move real_available
    up_mv = client.post(
        "/api/v1/movements",
        headers=headers,
        json={
            "type": "expense",
            "amount": 90000,
            "date": "2027-01-15",
            "desc": "Post-cutoff bill",
            "account": "Nu Bank",
            "status": "pending",
        },
    )
    assert up_mv.status_code == 201
    s_up = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_up["real_available"] == s_named["real_available"]
    assert (
        client.delete(
            f"/api/v1/movements/{up_mv.json()['movement']['id']}", headers=headers
        ).status_code
        == 200
    )

    # Case 3: In-cycle pending expense lowers real_available by exact amount
    in_mv = client.post(
        "/api/v1/movements",
        headers=headers,
        json={
            "type": "expense",
            "amount": 40000,
            "date": "2026-12-29",
            "desc": "In-cycle bill",
            "account": "Nu Bank",
            "status": "pending",
        },
    )
    assert in_mv.status_code == 201
    s_in = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_in["real_available"] == round(s_named["real_available"] - 40000, 2)

    # Case 4: Reducing credit card debt raises real_available by exact amount
    assert (
        client.patch(
            f"/api/v1/credit-cards/{cc_id}",
            headers=headers,
            json={"current_balance": 100000},
        ).status_code
        == 200
    )
    s_cc = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_cc["real_available"] == round(s_in["real_available"] + 50000, 2)

    # Case 5: Recording a saving movement keeps total_liquid_balance unchanged and raises savings_balance
    cajita = client.post(
        "/api/v1/accounts",
        headers=headers,
        json={"name": "Cajita General", "type": "savings", "balance": 0},
    )
    assert cajita.status_code in {200, 201}
    sav_explicit = client.post(
        "/api/v1/movements",
        headers=headers,
        json={
            "type": "saving",
            "amount": 50000,
            "date": "2026-12-27",
            "desc": "Ahorro explicito",
            "account": "Nu Bank",
            "destination": "Cajita General",
            "status": "paid",
        },
    )
    assert sav_explicit.status_code == 201
    assert sav_explicit.json()["movement"]["destination"] == "Cajita General"
    s_sav1 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_sav1["total_liquid_balance"] == s_cc["total_liquid_balance"]
    assert s_sav1["savings_balance"] == round(s_cc["savings_balance"] + 50000, 2)

    # Auto-routed saving (no explicit destination) routes to non-cuota savings pocket
    sav_auto = client.post(
        "/api/v1/movements",
        headers=headers,
        json={
            "type": "saving",
            "amount": 25000,
            "date": "2026-12-27",
            "desc": "Ahorro auto",
            "account": "Nu Bank",
            "status": "paid",
        },
    )
    assert sav_auto.status_code == 201
    assert sav_auto.json()["movement"]["destination"] == "Cajita General"
    s_sav2 = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_sav2["total_liquid_balance"] == s_cc["total_liquid_balance"]
    assert s_sav2["savings_balance"] == round(s_cc["savings_balance"] + 75000, 2)

    # Deleting both saving movements reverses origin AND destination cleanly
    assert (
        client.delete(
            f"/api/v1/movements/{sav_explicit.json()['movement']['id']}", headers=headers
        ).status_code
        == 200
    )
    assert (
        client.delete(
            f"/api/v1/movements/{sav_auto.json()['movement']['id']}", headers=headers
        ).status_code
        == 200
    )
    s_sav_rev = client.get("/api/v1/summary?from=2026-12-10&to=2027-01-09", headers=headers).json()[
        "summary"
    ]
    assert s_sav_rev["total_liquid_balance"] == s_cc["total_liquid_balance"]
    assert s_sav_rev["savings_balance"] == s_cc["savings_balance"]
