# GoldVault API & MCP (`v2.2.0`)

Multi-tenant personal finance ledger backend built with **Python + FastAPI + Pydantic v2 + httpx** targeting **Vercel Fluid Compute** and backed by **Supabase (PostgreSQL)**.

- **Production docs:** <https://goldvault-api.vercel.app/docs>
- **AI Agent Skill:** <https://goldvault-api.vercel.app/skill.md>
- **Swagger UI:** <https://goldvault-api.vercel.app/swagger>
- **OpenAPI JSON:** <https://goldvault-api.vercel.app/openapi.json>
- **MCP endpoint (Streamable HTTP):** `https://goldvault-api.vercel.app/mcp`
- **Web app (Spanish UI):** <https://goldvault-app.vercel.app>

## Key Capabilities

- **Strict multi-tenant isolation:** Per-user API keys stored as SHA-256 hashes (constant-time verification) and Supabase JWT verification; every query is scoped by verified `user_id`.
- **Atomic ledger writes with compensating rollback:** Transfers (`POST /api/v1/transfers`), credit card payments (`POST /api/v1/credit-cards/{id}/payments`), loan payments (`POST /api/v1/loans/{id}/payments`), balance adjustments (`POST /api/v1/accounts/{id}/adjustments`), and batch imports (`POST /api/v1/movements/batch`) persist safely and leave zero partial balance changes on failure.
- **Zero-downtime PostgreSQL CHECK codec:** Supports full ledger movement types (`expense`, `income`, `saving`, `adjustment`, `transfer`, `card_payment`, `loan_payment`) and statuses (`paid`, `pending`, `planned`, `cancelled`) even before the latest SQL migration is run.
- **Mandatory expense origin:** Every `expense` must specify an `account` (`bank`, `savings`, `pocket`, `wallet`, `cash`) or `credit_card`.
- **Savings pockets (`pocket`):** Supports `annual_rate` (% E.A.) with automatic `estimated_monthly_yield`, rolled into both `pockets_balance` and `savings_balance` in `GET /api/v1/summary`.
- **34 MCP tools** covering spaces, summaries, movements, accounts/pockets, credit cards, loans, transfers, budgets, recurring bills, goals, and FX rates.

## Database Migration

Run [`migrations/20261219_full_ledger_and_pockets.sql`](migrations/20261219_full_ledger_and_pockets.sql) in the Supabase SQL Editor (idempotent).

## Local Development & Verification

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v
```
