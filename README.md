# GoldVault API & MCP (`v2.3.1`)

Multi-tenant personal finance ledger backend built with **Python + FastAPI + Pydantic v2 + httpx** targeting **Vercel Fluid Compute** and backed by **Supabase (PostgreSQL)**.

- **Production docs:** <https://goldvault-api.vercel.app/docs>
- **AI Agent Skill:** <https://goldvault-api.vercel.app/skill.md>
- **Swagger UI:** <https://goldvault-api.vercel.app/swagger>
- **OpenAPI JSON:** <https://goldvault-api.vercel.app/openapi.json>
- **MCP endpoint (Streamable HTTP):** `https://goldvault-api.vercel.app/mcp`
- **Web app (Spanish UI):** <https://goldvault-app.vercel.app>

## Key Capabilities

- **Strict multi-tenant isolation & SSRF defense:** Per-user API keys stored as SHA-256 hashes (constant-time verification), Supabase JWT verification, strict `user_id` scoping on every query, and public-HTTPS SSRF validation on webhooks and Web Push endpoints.
- **Canonical financial ledger (`real_available`):** Exposes `real_available` (`Disponible real`), custom cycles (`cycle_start_day` 1–28), carryover balances, `excluded` accounts (`excluded_balance`) with custody `notes`, savings pockets (`annual_rate` % E.A.), dual loan interest basis (`equal_months` / `calendar_days`), and 3 goal tracking modes (`account`, `manual`, `movements`).
- **Atomic ledger writes with exact signed reversal:** Transfers (`GET/POST /api/v1/transfers`), credit card payments, loan payments, balance adjustments (with exact centavo `signed_amount` reversal), automatic adjustment trail on `PATCH /api/v1/accounts/{id}`, and batch imports persist safely with compensating rollbacks.
- **Growth, retention & Web Push:** PostHog analytics, Resend daily retention emails (`POST /api/v1/internal/retention/run`), standard VAPID Web Push (`/api/v1/push/*`), and in-app feedback (`POST /api/v1/feedback`).
- **Zero-downtime PostgreSQL CHECK codec:** Supports all ledger movement types and statuses gracefully even before migrations run.
- **37 MCP tools** covering spaces, summaries, movements, accounts/pockets, credit cards, loans, transfers, budgets, recurring bills, goals, and FX rates.

## Database Migrations

Run these idempotent SQL migrations in the Supabase SQL Editor (in order):

1. [`migrations/20261219_full_ledger_and_pockets.sql`](migrations/20261219_full_ledger_and_pockets.sql)
2. [`migrations/20261220_loan_calendar_days.sql`](migrations/20261220_loan_calendar_days.sql)
3. [`migrations/20261220_growth_retention_feedback.sql`](migrations/20261220_growth_retention_feedback.sql)
4. [`migrations/20261220_push_subscriptions.sql`](migrations/20261220_push_subscriptions.sql)
5. [`migrations/20261222_accounts_goals_enhancements.sql`](migrations/20261222_accounts_goals_enhancements.sql)
6. [`migrations/20261227_account_earmarked_loan.sql`](migrations/20261227_account_earmarked_loan.sql)

## Local Development & Verification

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v
```
