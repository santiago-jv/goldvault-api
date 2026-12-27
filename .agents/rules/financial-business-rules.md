---
trigger: always_on
---

# GoldVault Canonical Financial Business Rules

These 12 invariants define how GoldVault models personal finance. Both `goldvault` (Flutter) and `goldvault-api` (FastAPI + MCP) MUST preserve exact parity on every rule below.

1. **Primary Hero Headline — `Disponible real` (`real_available`)**
   - When the user has non-excluded accounts with non-zero balances AND is viewing the **current active cycle**, the headline figure is real spendable money right now:
     `real_available = round(liquid_non_savings_cop - all_open_pending_expenses_cop - scheduled_cycle_loan_installments_cop - active_credit_card_debt_cop)`
   - It deducts savings (`savings` + `pocket`), in-cycle open pending expenses (`pending` + `planned`), upcoming open pending expenses dated after the cycle cutoff (`upcoming_pending_expense_total`), scheduled loan installments due in the active cycle, and positive credit card `current_balance`s.
   - When no tracked account balances exist (or when browsing a historical/future cycle in the client), fall back to cycle cash-flow projection (`projected_free_cash`).

2. **Custom Financial Cycles (`cycle_start_day` 1–28) & Carryover**
   - Cycle `YYYY-MM` with `cycle_start_day > 1` spans `YYYY-MM-<day>` through next month `<day - 1>`.
   - `opening_balance` of cycle `N` equals `closing_balance` of cycle `N-1` (cumulative paid `income - expense - saving` prior to `cycle_from`).

3. **Mandatory Expense Origin**
   - Every `expense` movement and every `recurring` expense template MUST specify its origin: `account` (`bank`, `savings`, `pocket`, `wallet`, `cash`) or `credit_card`. Missing origin is rejected (`HTTP 400` in API, inline validation in UI).
   - Non-expense movements without an origin remain `account: null` (never default silently to an arbitrary bank).

4. **Strict Separation of Non-Expense Ledger Types**
   - `transfer`, `adjustment`, `card_payment`, and `loan_payment` are specialized ledger types and NEVER count toward `income` or `expense`.
   - `card_payment` and `loan_payment` aggregate into `debt_payments`.
   - Internal transfers (`POST /api/v1/transfers`) atomically debit `from_account` and credit `to_account` (`source`).

5. **Paid-Only Balance Mutation & Exact Reversal**
   - Only `status == "paid"` movements mutate `account.balance` or `credit_card.current_balance`. `pending`, `planned`, and `cancelled` movements leave balances untouched.
   - Credit card payments clamp `current_balance` at `0` while storing the exact applied delta (`_gv_card_delta`) so deleting an overpayment never creates phantom debt.

6. **Balance Reconciliations & Signed Centavo Adjustments**
   - Direct balance changes via `PATCH /api/v1/accounts/{id}` record an auditable `adjustment` movement by default (`record_adjustment: true`).
   - Exact signed centavos are stored in `_gv_adj_delta`, stripped before client responses (`GET /movements`, `GET /bootstrap`), exposed as `signed_amount`, and reversed identically on `DELETE`.

7. **Excluded Accounts (`excluded: true`) & Custody Notes**
   - Accounts holding third-party or ring-fenced funds can set `excluded: true` and `notes` (max 500 chars).
   - Excluded accounts are omitted from `total_liquid_balance`, `savings_balance`, `pockets_balance`, and `real_available`, and reported separately in `excluded_balance`.

8. **Savings Pockets (`pocket`) & Yield (`annual_rate` % E.A.)**
   - `pocket` and `savings` accounts support `annual_rate` (% E.A.) with monthly effective yield `balance * ((1 + EA/100)^(1/12) - 1)`.
   - Both `savings` and `pocket` roll into `savings_balance` (and are subtracted from spendable `real_available`); `pockets_balance` isolates `pocket` accounts.

9. **Three Savings Goal Tracking Modes (`tracking_mode`)**
   - Priority order:
     1. `account` — linked to `linked_account_id` (uses live balance converted to COP).
     2. `manual` — explicit `saved` override (`saved_override`).
     3. `movements` — sum of `paid` `saving` movements with `goal_id` (`pending`/`planned` tracked separately as `pending_saved`).

10. **Loans & Dual Amortization Basis**
    - Supports `equal_months` (uniform 30-day periods) and `calendar_days` (exact days between `disbursement_date` / payment dates using `(1 + monthly_rate)^(days/30) - 1`, matching Colombian bank schedules like Nu).

11. **Multi-Currency (`COP` Base + `USD` TRM Conversion)**
    - Space summaries normalize `USD` balances, debts, and movements into `COP` using pinned `fx_rates` for the date or historical/live TRM.
    - Original currency metadata (`orig_currency`, `orig_amount`, `fx_rate`) is preserved for display and exact reversal.

12. **Atomic Persistence, Idempotency & Multi-Tenant Isolation**
    - Persist the movement record FIRST, mutate balances SECOND, and execute compensating rollbacks on failure.
    - Support `Idempotency-Key` / `external_ref` and `?dry_run=true` on writes.
    - Scope every database query, API response, and local client cache strictly by verified `user_id` (and `space_id`).
