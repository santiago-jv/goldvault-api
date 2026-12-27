---
name: goldvault-agent
description: Complete integration and onboarding guide for proactive AI agents connecting to GoldVault via REST API v1 or Streamable HTTP MCP. Includes bilingual (ES/EN) onboarding prompts, safe token storage guidance, mandatory expense origin rules, savings pockets (% E.A.), atomic writes, and a full endpoint/MCP tool decision matrix.
---

# GoldVault AI Agent Skill (`goldvault-agent`)

Use this skill whenever an AI agent needs to onboard a new user to GoldVault, read their financial status, record expenses/income/savings, manage savings pockets (`pocket`), credit cards, loans, transfers, budgets, recurring bills, or FX rates.

- **API Base URL:** `https://goldvault-api.vercel.app/api/v1`
- **MCP Endpoint (Streamable HTTP):** `https://goldvault-api.vercel.app/mcp`
- **Human Docs:** `https://goldvault-api.vercel.app/docs`
- **Swagger UI:** `https://goldvault-api.vercel.app/swagger`
- **OpenAPI Spec:** `https://goldvault-api.vercel.app/openapi.json`
- **Live App (Spanish UI):** `https://goldvault-app.vercel.app`

---

## 1. New User Onboarding Playbook

When a user says they downloaded GoldVault (or wants you to connect to their finances), follow these exact steps:

1. **Ask the user for their personal API key** (prefix `gv_live_...`). Never ask for their Supabase password or session JWT.
2. **Tell them exactly where to generate it inside the app:**
   `Ajustes → Agentes IA (API y MCP) → API Keys → Nueva llave`
3. **Offer safe storage options** (never paste the key into public repos, plain chat logs, or unencrypted shared docs):
   - **Recommended — MCP client secret/env var:** store as `GOLDVAULT_API_KEY` in the agent's secret manager or MCP server config.
   - **macOS Keychain:**
     ```bash
     security add-generic-password -a "$USER" -s "goldvault-api-key" -w "gv_live_..."
     ```
   - **Linux Secret Service (`secret-tool`):**
     ```bash
     secret-tool store --label="GoldVault API Key" service goldvault user "$USER"
     ```
   - **Fallback — User-only credentials file (`chmod 600`):**
     ```bash
     mkdir -p ~/.config/goldvault && chmod 700 ~/.config/goldvault
     printf 'GOLDVAULT_API_KEY=gv_live_...\n' > ~/.config/goldvault/credentials.env
     chmod 600 ~/.config/goldvault/credentials.env
     ```
4. **Verify connectivity (read-only first):** call `get_spaces` (or `GET /api/v1/spaces`) and `get_accounts` (or `GET /api/v1/accounts`). Confirm the user's space name, billing `cycle_start_day`, existing accounts/pockets, and credit cards.
5. **Never invent data:** if an account, credit card, pocket yield rate, or amount is missing, ask the user first.

### Ready-to-Send Onboarding Prompts

**Español (para usuarios de GoldVault):**
> Para conectar tu GoldVault necesito tu **API Key personal** (`gv_live_...`). Nunca te pediré tu contraseña.
>
> 1. Abre GoldVault → **Ajustes → Agentes IA (API y MCP) → API Keys → Nueva llave**.
> 2. Dale un nombre claro (ej. "Mi Agente") y copia la llave (solo se muestra una vez).
> 3. Guárdala de forma segura en tu gestor de secretos / variable de entorno `GOLDVAULT_API_KEY` (en macOS puedes usar Llavero / Keychain, en Linux `secret-tool`, o un archivo local `~/.config/goldvault/credentials.env` con `chmod 600`).
> 4. Cuando la configures, dime **"listo"** y verifico tus espacios, cuentas, bolsillos y tarjetas en modo lectura.

**English:**
> To connect your GoldVault account, I need your **personal API key** (`gv_live_...`). I will never ask for your password.
>
> 1. Open GoldVault → **Ajustes → Agentes IA (API y MCP) → API Keys → Nueva llave**.
> 2. Name it clearly (e.g. "My Agent") and copy the secret (it is shown only once).
> 3. Store it safely in your secret manager / `GOLDVAULT_API_KEY` environment variable (macOS Keychain, Linux `secret-tool`, or a `chmod 600` file at `~/.config/goldvault/credentials.env`).
> 4. Once stored, say **"ready"** and I will verify your spaces, accounts, pockets, and credit cards in read-only mode.

---

## 2. Authentication & MCP Configuration

Send the key via either header:
- `Authorization: Bearer gv_live_...`
- `X-API-Key: gv_live_...`

MCP Streamable HTTP client config:
```json
{
  "mcpServers": {
    "goldvault": {
      "url": "https://goldvault-api.vercel.app/mcp",
      "headers": {
        "Authorization": "Bearer ${GOLDVAULT_API_KEY}"
      }
    }
  }
}
```

---

## 3. Non-Negotiable Accounting Rules

1. **Mandatory Expense Origin:** Every `expense` MUST declare where the money came from (`account` for bank/savings/pocket/wallet/cash, or `credit_card` for card purchases). If the user doesn't specify the origin, **ask before saving**. The API rejects expenses without origin with HTTP `400`.
2. **Idempotency Always:** Include `Idempotency-Key` header (or `idempotency_key` / `external_ref` like `wa:<id>`, `gmail:<id>`) on every `POST /movements`, `POST /movements/batch`, and `POST /transfers`. Retrying with the same key returns HTTP `200` with the existing record.
3. **Use `dry_run=true` when uncertain:** `POST /api/v1/movements?dry_run=true` validates schema, origin, FX conversion, and target accounts/cards without persisting anything.
4. **Card Payments & Loan Payments are NOT Expenses:**
   - Paying a credit card → `pay_credit_card` / `POST /credit-cards/:id/payments` (or `POST /movements` with `type: "card_payment"`). Reduces card debt and paying account balance atomically.
   - Paying a loan → `pay_loan` / `POST /loans/:id/payments`. Reduces loan balance without inflating monthly expenses.
5. **Internal Transfers are Neither Income Nor Expense:**
   - Moving money between own accounts or into a savings pocket → `create_transfer` / `POST /transfers`. Debits origin and credits destination atomically.
6. **Balance Reconciliation Uses Adjustments:**
   - When real bank balance differs from ledger balance, use `adjust_account` / `POST /api/v1/accounts/:id/adjustments` (`type: "adjustment"` with a clear `reason`), never a fake expense. Direct balance edits via `PATCH /api/v1/accounts/:id` also create an auditable `adjustment` movement by default (`record_adjustment: true`) with exact signed centavo reversal (`signed_amount`).
7. **Savings Pockets (`type: "pocket"`), Excluded Accounts & `Disponible real`:**
   - Pockets/vaults ("Bolsillos") support `annual_rate` (% E.A., e.g. `11.5`). The API automatically returns `estimated_monthly_yield` and rolls pockets into both `pockets_balance` and `savings_balance` in `/summary`.
   - Accounts holding third-party or non-spendable funds can set `excluded: true` and `notes` (up to 500 chars); they are excluded from `total_liquid_balance`, `savings_balance`, `pockets_balance`, and `real_available` (reported separately in `excluded_balance`).
   - `/summary` returns `real_available` (`Disponible real`): liquid non-savings, non-excluded COP balance minus open pending expenses dated inside the cycle, loan installments NOT covered by an earmarked pocket (`uncovered_loan_payments_total`), and active credit card debt. Set `earmarked_loan_id` (loan id or name) on a savings/pocket account that backs an installment so it is not deducted twice (accounts named with `"cuota"` also match automatically when unset).
8. **Custom Billing Cycles:**
   - Respect the space's `cycle_start_day` (e.g. `10` = 10th to 9th). Prefer `cycle=YYYY-MM` or explicit `from`/`to` dates on `/summary` and `/movements`.
9. **Multi-Currency (COP/USD):**
   - Ledger totals are in COP. Pass `currency: "USD"` and the USD amount; the API pins/fetches the FX rate and records `orig_currency`, `orig_amount`, and `fx_rate`.
10. **Strict User Isolation:**
    - Every request operates strictly within the authenticated API key owner's data. Never reference IDs across users.

---

## 4. Operation Decision Matrix

| User Need | MCP Tool | REST Endpoint | Required / Key Fields |
|---|---|---|---|
| Read spaces, categories, cycle day | `get_spaces` | `GET /api/v1/spaces` | — |
| Set billing `cycle_start_day` or delete space | `update_space` / `delete_space` | `PATCH` / `DELETE /api/v1/spaces/{space_id}` | `space_id` (`?force=true` on delete) |
| Check cycle summary & `real_available` | `get_monthly_summary` | `GET /api/v1/summary` | `cycle`, `ym`, or `from`/`to` |
| Incremental sync of changes/deletions | `list_movements` | `GET /api/v1/movements` | `updated_since` (ISO) |
| Record an expense from a bank/pocket | `create_movement` | `POST /api/v1/movements` | `type="expense"`, `amount`, **`account`**, `category`, `idempotency_key` |
| Record a credit card purchase (or installments) | `create_movement` | `POST /api/v1/movements` | `type="expense"`, `amount`, **`credit_card`**, optional `installments: {count, first_due_ym}` |
| Record income or saving | `create_movement` | `POST /api/v1/movements` | `type="income"|"saving"`, `amount`, `account`, optional `destination`/`pocket_id` (for `saving` to credit pocket without reducing total liquidity) |
| Bulk import safely | — | `POST /api/v1/movements/batch` | `{items: [...]}` (pre-validated; supports `?dry_run=true`) |
| Edit movement / mark paid | `update_movement` | `PATCH /api/v1/movements/{id}` | `id`, fields (`status`, `due_date`, etc.) |
| Soft-delete movement | `delete_movement` | `DELETE /api/v1/movements/{id}` | `id` |
| List accounts & pockets (+ yields) | `get_accounts` | `GET /api/v1/accounts` | optional `space_id` |
| Create account or savings pocket | `create_account` | `POST /api/v1/accounts` | `name`, `type` (`bank`/`savings`/`pocket`/`wallet`/`cash`), `currency`, `balance`, optional `annual_rate`, `excluded`, `notes` |
| Update balance, type, name, exclusion, or pocket yield | `update_account_balance` | `PATCH /api/v1/accounts/{id}` | `id`, any subset of fields (records `adjustment` by default) |
| Delete account or pocket | `delete_account` | `DELETE /api/v1/accounts/{id}` | `id` |
| Reconcile real balance difference | `adjust_account` | `POST /api/v1/accounts/{id}/adjustments` | `id`, `amount`, `reason` |
| List transfers between own accounts | `list_transfers` | `GET /api/v1/transfers` | optional `space_id`, `from`, `to`, `limit` |
| Transfer between own accounts/pockets | `create_transfer` | `POST /api/v1/transfers` | `from_account`, `to_account`, `amount`, `idempotency_key` |
| List credit cards & debt | `list_credit_cards` | `GET /api/v1/credit-cards` | optional `space_id` |
| Create credit card | `create_credit_card` | `POST /api/v1/credit-cards` | `name`, optional `limit`, `cut_day`, `due_day`, `annual_rate` |
| Update credit card metadata / APR | `update_credit_card` | `PATCH /api/v1/credit-cards/{id}` | `id`, fields (`limit`, `cut_day`, `due_day`, `annual_rate`, etc.) |
| Pay credit card debt | `pay_credit_card` | `POST /api/v1/credit-cards/{id}/payments` | `id`, `amount`, `account`, `currency` |
| List / create / update / delete loans | `list_loans` / `create_loan` / `update_loan` / `delete_loan` | `/api/v1/loans` | `name`, `principal` (optional schedule fields) |
| Pay loan installment or extra principal | `pay_loan` | `POST /api/v1/loans/{id}/payments` | `id`, `amount`, `account`, optional `extra` |
| Read / set category budgets | `get_budgets` / `upsert_budget` | `/api/v1/budgets` | `category`, `amount` (`0` deletes), `period` |
| Manage recurring fixed expenses | `list_recurring` / `create_recurring` / `skip_recurring` / `pay_recurring` / `delete_recurring` | `/api/v1/recurring` | `desc`, `amount`, `category`, origin (`account`/`credit_card`), `day` or `due_date` |
| Manage savings goals (linked account, manual, movements) | `list_goals` / `create_goal` / `update_goal` / `delete_goal` | `/api/v1/goals` (`PATCH /api/v1/goals/{id}`) | `name`, `target`, optional `saved`, `linked_account_id` |
| Get or pin FX rate (TRM) | `get_fx_rate` / `set_fx_rate` | `/api/v1/fx` | `base`, `quote`, `date` (+ `rate` on POST) |

---

## 5. Supported `card_payment` Variants on `POST /api/v1/movements`

If an agent logs a card payment via `POST /movements` instead of `POST /credit-cards/{id}/payments`, all four forms are supported atomically:

- **Variant A (recommended):** `account: "<paying bank>"`, `payment_method: "account"`, `credit_card: "<card>"` (debits bank AND reduces card debt).
- **Variant B:** `account: "<card>"` (reduces card debt only).
- **Variant C:** `account: "<card>"`, `payment_method: "credit_card"` (reduces card debt only).
- **Variant D:** `account: "<card>"`, `payment_method: "credit_card"`, `credit_card: "<card>"` (reduces card debt only).

Unknown cards return HTTP `404` and never create phantom cards.

---

## 6. Safe Read-After-Write Workflow

1. Validate complex or bulk writes with `?dry_run=true`.
2. Persist with a deterministic `Idempotency-Key` / `external_ref`.
3. Read back (`GET /movements/{id}`, `GET /accounts`, or `GET /credit-cards`) when reconciling balances or closing a billing cycle.
4. On HTTP `400`, fix the payload (never retry blindly). On HTTP `422` mentioning a missing database column, notify the user to run the latest GoldVault SQL migration. On HTTP `401`/`403`, ask the user to verify/rotate their API key in `Ajustes → Agentes IA (API y MCP)`.
