---
trigger: glob
globs:
  - "app/api/**"
  - "app/services/**"
  - "app/data/**"
  - "app/mcp/**"
  - "migrations/**"
---

# Financial Ledger, Multi-Tenancy & API Contract Rules

1. **Mandatory Expense Origin**:
   - Creating or upserting a `MovementType.EXPENSE` MUST require a non-empty `account` (bank, savings, pocket, wallet, or cash) or `credit_card`. Reject missing origin with HTTP `400`.
   - Same rule applies to `POST /api/v1/recurring` and `PATCH /api/v1/movements/{id}` (cannot clear `account` on an expense).

2. **Savings Pockets (`AccountType.POCKET`), Excluded Accounts & Custody Notes**:
   - Pockets support `annual_rate` (% E.A., alias `yield_rate`) and expose `estimated_monthly_yield` computed via monthly effective rate `(1 + EA/100)^(1/12) - 1`.
   - Accounts support `excluded: bool` and `notes` (max 500 chars). Excluded accounts are omitted from `total_liquid_balance`, `savings_balance`, `pockets_balance`, and `real_available`, and reported separately in `excluded_balance`.
   - `/summary` reports `real_available` (`liquid_non_savings - in_cycle_pending_expenses - uncovered_loan_payments - credit_cards_debt`, where covered loan payments come from savings/pocket accounts with `earmarked_loan_id`), `pockets_balance` (pockets only), and includes both `savings` and `pocket` accounts in `savings_balance`.

3. **Atomic Movement-First Persistence, Signed Adjustments & Rollback**:
   - On `/transfers`, `/credit-cards/{id}/payments`, `/loans/{id}/payments`, `/accounts/{id}/adjustments`, `/movements`, and `/movements/batch`, ALWAYS persist the movement record FIRST before updating account/card/loan balances.
   - `PATCH /api/v1/accounts/{id}` balance changes record an auditable `adjustment` movement by default (`record_adjustment: true`), storing exact signed centavos in `_gv_adj_delta` (stripped before client responses and surfaced as `signed_amount`) and reversing identically on `DELETE`.
   - Wrap downstream balance mutations in `try / except` with compensating rollbacks (`restore_account_snapshot`, card/loan snapshot restore, `safe_hard_delete_movement`) so failures leave zero partial mutations.
   - On `/movements/batch`, pre-validate every item in `dry_run=True` mode before writing any row.

4. **Goal Tracking Modes, Accounting Invariants & SSRF Safety**:
   - Goals resolve saved progress by priority: (1) `account` (`linked_account_id` live balance in COP), (2) `manual` (`saved` override / `saved_override`), (3) `movements` (paid `saving` movements with `goal_id`).
   - `transfer`, `adjustment`, `card_payment`, and `loan_payment` are NEVER added to `income` or `expense`.
   - Non-`paid` movements (`pending`, `planned`, `cancelled`) MUST NEVER mutate tracked account or credit card balances.
   - Retrying a request with the same `Idempotency-Key` header, `idempotency_key`, or `external_ref` returns HTTP `200` with the existing movement and `idempotent: true`.
   - All outbound URLs (webhooks, Web Push endpoints) MUST pass `validate_public_https_url` (HTTPS port 443, public non-private host, redirects disabled on webhooks).

5. **Zero-Downtime Legacy DB Compatibility**:
   - `app/data/supabase_store.py` contains `_pack_legacy_movement` / `_unpack_movement` to gracefully survive Supabase schemas whose `CHECK` constraint has not yet been migrated. Never remove it without explicit migration verification.

6. **REST / MCP / OpenAPI / Flutter Parity**:
   - Any contract change to `/bootstrap`, `/summary`, `/accounts`, `/credit-cards`, `/loans`, or `/movements` must be mirrored in `app/mcp/server.py`, `app/ui/docs_page.py`, `skills/goldvault-agent/SKILL.md`, and the sibling Flutter app (`../goldvault`).
