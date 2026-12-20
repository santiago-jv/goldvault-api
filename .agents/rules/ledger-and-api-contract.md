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

2. **Savings Pockets (`AccountType.POCKET`)**:
   - Pockets support `annual_rate` (% E.A., alias `yield_rate`) and expose `estimated_monthly_yield` computed via monthly effective rate `(1 + EA/100)^(1/12) - 1`.
   - `/summary` reports `pockets_balance` (pockets only) AND includes both `savings` and `pocket` accounts in `savings_balance`.

3. **Atomic Movement-First Persistence & Rollback**:
   - On `/transfers`, `/credit-cards/{id}/payments`, `/loans/{id}/payments`, `/accounts/{id}/adjustments`, `/movements`, and `/movements/batch`, ALWAYS persist the movement record FIRST before updating account/card/loan balances.
   - Wrap downstream balance mutations in `try / except` with compensating rollbacks (`restore_account_snapshot`, card/loan snapshot restore, `safe_hard_delete_movement`) so failures leave zero partial mutations.
   - On `/movements/batch`, pre-validate every item in `dry_run=True` mode before writing any row.

4. **Accounting Invariants**:
   - `transfer`, `adjustment`, `card_payment`, and `loan_payment` are NEVER added to `income` or `expense`.
   - Non-`paid` movements (`pending`, `planned`, `cancelled`) MUST NEVER mutate tracked account or credit card balances.
   - Retrying a request with the same `Idempotency-Key` header, `idempotency_key`, or `external_ref` returns HTTP `200` with the existing movement and `idempotent: true`.

5. **Zero-Downtime Legacy DB Compatibility**:
   - `app/data/supabase_store.py` contains `_pack_legacy_movement` / `_unpack_movement` to gracefully survive Supabase schemas whose `CHECK` constraint has not yet been migrated. Never remove it without explicit migration verification.

6. **REST / MCP / OpenAPI / Flutter Parity**:
   - Any contract change to `/bootstrap`, `/summary`, `/accounts`, `/credit-cards`, `/loans`, or `/movements` must be mirrored in `app/mcp/server.py`, `app/ui/docs_page.py`, `skills/goldvault-agent/SKILL.md`, and the sibling Flutter app (`../goldvault`).
