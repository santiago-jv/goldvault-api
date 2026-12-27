# GoldVault API & MCP Server (`goldvault-api`)

> Canonical AI-agent handbook for Antigravity / Gemini and Codex.
> Keep this file concise and in English; user-facing app copy belongs in the sibling Flutter repository (`../goldvault`).

## 1. Purpose & Production Topology

`goldvault-api` is the multi-tenant Financial Ledger REST API v1 and Streamable HTTP MCP server powering the GoldVault Flutter client (`https://goldvault-app.vercel.app`) and proactive AI agents.

- **Runtime**: Python 3.12+ (developed locally on 3.14), FastAPI, Pydantic v2, async `httpx`, `uvicorn`.
- **Database & Auth**: Supabase PostgreSQL (via PostgREST using `SUPABASE_SERVICE_ROLE_KEY`, strictly scoped by verified `user_id` on every query) + Supabase Auth JWTs + per-user hashed `gv_live_...` API keys.
- **Production URL**: `https://goldvault-api.vercel.app` (deployed via Vercel Serverless Python runtime using `api/index.py` → `app/main.py:app`).
- **Public Docs & Agent Endpoints**:
  - Human docs: `GET /docs` (HTML, rendered by `app/ui/docs_page.py`)
  - OpenAPI 3.1 JSON & Swagger UI: `GET /openapi.json`, `GET /swagger`
  - AI Agent Onboarding Skill: `GET /skill.md` (serves `skills/goldvault-agent/SKILL.md`)
  - Health & MCP tool inventory: `GET /health`
  - MCP Server (Streamable HTTP JSON-RPC): `POST /mcp`

## 2. Clean Architecture & Module Map

```text
goldvault-api/
├── api/index.py                       # Vercel ASGI entrypoint
├── app/
│   ├── main.py                        # FastAPI factory, middleware, OpenAPI registry, /health, /docs, /skill.md, /mcp
│   ├── types.py                       # TypedDict records, AuthContext, ISP-segregated Store Protocols
│   ├── domain/
│   │   └── enums.py                   # SINGLE SOURCE OF TRUTH: APP_VERSION, StrEnums, domain sets/constants
│   ├── validation/
│   │   └── schemas.py                 # Strict Pydantic v2 models (extra="forbid") referencing domain StrEnums
│   ├── services/
│   │   ├── analytics_service.py       # PostHog event/exception capture
│   │   ├── fx_service.py              # Live & historical USD/COP FX resolution
│   │   ├── ledger_service.py          # Atomic movement creation, balance effects, materialization & rollback
│   │   ├── push_service.py            # VAPID Web Push dispatch (SSRF-guarded)
│   │   └── retention_service.py       # Daily Resend email digest & due-date alert sweep
│   ├── api/
│   │   ├── dependencies.py            # auth_guard, authenticate_request, parse_json_body, parse_query_model, today_iso
│   │   ├── finance_helpers.py         # Pure math/date/cycle/loan-schedule/formatter helpers & webhook dispatch
│   │   ├── router.py                  # Thin facade assembling all /api/v1 sub-routers + test compatibility re-exports
│   │   └── routes/                    # Single-responsibility route modules (13 domain files)
│   │       ├── bootstrap_profile.py   # /bootstrap, /profile, /api-keys*
│   │       ├── spaces.py              # /spaces* (including DELETE with ?force=true)
│   │       ├── accounts.py            # /accounts* (bank, savings, pocket, wallet, cash, excluded, notes + adjustments)
│   │       ├── credit_cards.py        # /credit-cards* (+ payments)
│   │       ├── loans.py               # /loans* (+ equal_months & calendar_days schedule, payments)
│   │       ├── transfers.py           # GET/POST /transfers (strict query validation + atomic debit/credit)
│   │       ├── budgets.py             # /budgets*
│   │       ├── recurring.py           # /recurring* (+ skip, pay)
│   │       ├── fx_webhooks.py         # /fx, /webhooks* (SSRF-guarded HTTPS)
│   │       ├── summary.py             # /summary (real_available, custom cycle, carryover, debt, excluded/savings/pockets)
│   │       ├── movements.py           # /movements* (+ batch, idempotency, dry_run, installments)
│   │       ├── goals.py               # /goals* (account/manual/movements tracking modes)
│   │       └── growth.py              # /feedback, /push/* (VAPID), /internal/retention/run (CRON_SECRET)
│   ├── data/
│   │   └── supabase_store.py          # SupabaseStore implementing GoldVaultStore + legacy CHECK codec + StorePersistenceError
│   ├── mcp/
│   │   └── server.py                  # Streamable HTTP MCP handler (37 tools dispatching internally to /api/v1)
│   ├── security/
│   │   └── guardrails.py              # OWASP headers, SSRF URL validator, CORS, rate limiter, 32 KB body ceiling, SHA-256 key hashing
│   └── ui/
│       └── docs_page.py               # Self-contained English HTML docs page
├── migrations/                        # Idempotent PostgreSQL SQL migrations for Supabase
├── skills/goldvault-agent/SKILL.md    # User-facing proactive agent onboarding skill (served at /skill.md)
├── tests/
│   ├── test_api_mcp_security.py       # Core REST, MCP, security, multi-tenant IDOR, cycles & regression suite
│   ├── test_e2e_ledger_consistency_and_isolation.py  # Atomic rollback, pockets, mandatory origin, 3-user isolation
│   └── test_domain_enums_and_architecture.py         # Enum parity, ISP protocols, OpenAPI ref integrity, APP_VERSION
└── .agents/                           # Antigravity / Gemini modular rules, runbooks & skills config
```

## 3. Non-Negotiable Architecture & Code Rules

1. **Single Source of Truth for Enums & Version**:
   - Every domain enum (`MovementType`, `MovementStatus`, `PaymentMethod`, `AccountType`, `CurrencyCode`, `BudgetPeriod`, `WebhookEvent`, `ApiScope`, `AuthMethod`) lives in `app/domain/enums.py` as a Python `StrEnum`.
   - NEVER duplicate `Literal[...]` lists or hardcode raw domain strings in routes, services, schemas, store, or MCP definitions.
   - `APP_VERSION` in `app/domain/enums.py` must match `pyproject.toml`.
2. **SOLID Boundaries**:
   - Keep `app/api/router.py` a thin facade; add new endpoints in the matching `app/api/routes/<domain>.py` module.
   - Keep business orchestration (balance mutations, FX conversion, idempotency, rollback) in `app/services/`, never inline inside route handlers.
   - Depend on the narrowest ISP protocol from `app/types.py` (`FxStore`, `WebhookStore`, `AccountStore`, etc.) when writing helpers/services.
   - Use `parse_json_body`, `parse_query_model`, `auth_guard`, and `today_iso` from `app/api/dependencies.py`.
3. **Accounting & Security Invariants** (canonical list: `.agents/rules/financial-business-rules.md`):
   - **`real_available` (`Disponible real`)**: Liquid non-savings/non-excluded COP balance minus in-cycle open pending expenses, loan installments not covered by an `earmarked_loan_id` pocket, and positive credit card debt.
   - **Mandatory expense origin**: Every `expense` movement and `recurring` template MUST specify `account` (bank/savings/pocket/wallet/cash) or `credit_card`. Non-expense movements without origin remain `account: null`.
   - **Atomic writes & signed adjustments**: Persist the movement record FIRST, then mutate balances, with compensating rollbacks on failure. `PATCH /accounts/{id}` balance changes record an auditable `adjustment` movement by default (`record_adjustment: true`) preserving exact signed centavos (`_gv_adj_delta` → `signed_amount`, stripped in `/movements` and `/bootstrap`).
   - **Non-inflation rules**: `transfer`, `adjustment`, `card_payment`, and `loan_payment` are NEVER counted as `income` or `expense`.
   - **Strict tenant isolation & SSRF defense**: Every store query MUST filter by authenticated `auth.user_id`. Never trust client-supplied `user_id`. Outbound URLs (webhooks, Web Push endpoints) MUST pass `validate_public_https_url`.
   - **OpenAPI parity**: Any new Pydantic request/query model MUST be registered in `app/main.py` (`_OPENAPI_SCHEMA_MODELS`, `_REQUEST_BODY_MODELS`, `_QUERY_MODELS`) so `/openapi.json` has zero dangling `$ref`s.
4. **Language Policy**:
   - Code, comments, identifiers, commits, OpenAPI, `/docs`, `README.md`, and `.agents/` are strictly **English**.

## 4. Development, Verification & Deployment Commands

```bash
# Install dependencies
uv sync --all-extras

# Run locally with reload
uv run uvicorn app.main:app --reload --port 8787

# Mandatory quality gate (must pass 100% before every commit)
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v

# Deploy to Vercel production (GitHub Actions only runs CI checks, not deploy)
npx --yes vercel deploy --prod --yes

# Live smoke verification (use curl, not system Python urllib on macOS)
curl -fsS https://goldvault-api.vercel.app/health
curl -fsS https://goldvault-api.vercel.app/openapi.json | head -c 200
curl -fsSI https://goldvault-api.vercel.app/docs
curl -fsSI https://goldvault-api.vercel.app/skill.md
```

## 5. Git Signing, Remote & CI Workflows

- **Remote**: `origin` is `git@github-personal:santiago-jv/goldvault-api.git` (branch `main`).
- **Signed Commits Required**: Always commit with SSH signing (`git commit -S -m "..."`) and verify `Good "git" signature` via `git log -1 --show-signature`.
- **Forbidden**: NEVER pass `--no-gpg-sign` and NEVER use `gh` CLI (authenticated to a different GitHub account).
- **CI Workflow**: `.github/workflows/ci-deploy.yml` runs `ruff format --check`, `ruff check`, `mypy app tests`, and `pytest -v` on pushes/PRs to `main`.

## 6. Modular Rules & Runbooks

- Rules: `.agents/rules/financial-business-rules.md`, `.agents/rules/architecture-and-solid.md`, `.agents/rules/ledger-and-api-contract.md`, `.agents/rules/git-signing-and-deploy.md`
- Runbooks: `.agents/skills/deploy-and-verify/SKILL.md`, `.agents/skills/db-migration/SKILL.md`
- Proactive Agent Skill: `skills/goldvault-agent/SKILL.md`
