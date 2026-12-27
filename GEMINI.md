# GoldVault API & MCP Server — Gemini Context (`GEMINI.md`)

This repository is the Python 3.12+ FastAPI REST API v1 and Streamable HTTP MCP server for **GoldVault**. Read [AGENTS.md](./AGENTS.md) as the canonical architecture handbook; this file provides the fast-start Gemini contract, rules, workflows, and runbooks.

@AGENTS.md

## Quick Rules for Gemini

1. **Language policy**: Code, comments, identifiers, OpenAPI, `/docs`, commits, and docs are strictly **English**.
2. **Single source of truth for enums & version**:
   - All domain enums live in `app/domain/enums.py` as `StrEnum`s (`MovementType`, `MovementStatus`, `PaymentMethod`, `AccountType`, `CurrencyCode`, `BudgetPeriod`, `WebhookEvent`, `ApiScope`, `AuthMethod`).
   - Never duplicate `Literal[...]` lists or hardcode raw domain strings in routes, services, schemas, store, or MCP definitions.
   - `APP_VERSION` in `app/domain/enums.py` must match `pyproject.toml`.
   - Any enum wire change must be mirrored in `../goldvault/lib/models/enums.dart`.
3. **SOLID boundaries**:
   - Add endpoints in `app/api/routes/<domain>.py` (keep `app/api/router.py` a thin facade).
   - Keep business orchestration in `app/services/` and depend on the narrowest ISP `Protocol` from `app/types.py`.
   - Register any new Pydantic request/query model in `app/main.py` (`_OPENAPI_SCHEMA_MODELS`, `_REQUEST_BODY_MODELS`, `_QUERY_MODELS`) so `/openapi.json` has zero dangling `$ref`s.
4. **Accounting & security invariants**:
   - Follow all 12 canonical rules in [.agents/rules/financial-business-rules.md](./.agents/rules/financial-business-rules.md) (`real_available` formula, mandatory expense origin, excluded accounts, goal tracking modes, signed `_gv_adj_delta` centavo adjustments).
   - Persist movements FIRST, then mutate balances, with compensating rollback on failure.
   - `transfer`, `adjustment`, `card_payment`, and `loan_payment` never inflate `income` or `expense`.
   - Every store query MUST scope by verified `auth.user_id`.
   - All outbound URLs (webhooks, Web Push endpoints) MUST pass `validate_public_https_url` (SSRF protection).
   - Never print secrets (`SUPABASE_SERVICE_ROLE_KEY`, tokens, `gv_live_...` keys).
5. **Mandatory verification before finishing any code change**:
   ```bash
   uv run ruff format --check .
   uv run ruff check .
   uv run mypy app tests
   uv run pytest -v
   ```
   *(If `uv` is not used locally, invoke `.venv/bin/ruff`, `.venv/bin/mypy`, `.venv/bin/pytest`.)*
6. **Git signing & deploy**:
   - Always use SSH-signed commits (`git commit -S -m "..."`).
   - Never use `--no-gpg-sign` or `gh` CLI.
   - GitHub Actions runs CI checks only; deploy production via `npx --yes vercel deploy --prod --yes`.

## Modular Rules & Runbooks

- Rules:
  - [.agents/rules/financial-business-rules.md](./.agents/rules/financial-business-rules.md)
  - [.agents/rules/architecture-and-solid.md](./.agents/rules/architecture-and-solid.md)
  - [.agents/rules/ledger-and-api-contract.md](./.agents/rules/ledger-and-api-contract.md)
  - [.agents/rules/git-signing-and-deploy.md](./.agents/rules/git-signing-and-deploy.md)
- Operational Runbooks:
  - [docs/RUNBOOKS.md](./docs/RUNBOOKS.md)
  - [.agents/skills/db-migration/SKILL.md](./.agents/skills/db-migration/SKILL.md)
  - [.agents/skills/deploy-and-verify/SKILL.md](./.agents/skills/deploy-and-verify/SKILL.md)
- Proactive Agent Skill: [skills/goldvault-agent/SKILL.md](./skills/goldvault-agent/SKILL.md)
- CI Workflow: [.github/workflows/ci-deploy.yml](./.github/workflows/ci-deploy.yml)
- Production URL: `https://goldvault-api.vercel.app`
