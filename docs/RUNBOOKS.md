# GoldVault API & MCP Server — Operational Runbooks

## 1. Local Setup & Quality Gate

```bash
uv sync --all-extras

# Run local server with hot reload
uv run uvicorn app.main:app --reload --port 8787

# Mandatory quality gate (or use .venv/bin/* if running without uv)
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v
```

`tests/test_domain_enums_and_architecture.py` enforces enum parity, ISP protocol structure, OpenAPI `$ref` integrity, and `APP_VERSION == pyproject.toml`.

## 2. Database Migration (Supabase PostgreSQL)

Detailed guide: [../.agents/skills/db-migration/SKILL.md](../.agents/skills/db-migration/SKILL.md).

1. Add an idempotent SQL file under `migrations/` (`IF NOT EXISTS`, safe re-run).
2. Mirror any new enum or column semantics in `app/domain/enums.py`, `app/data/supabase_store.py`, and `app/validation/schemas.py`.
3. Apply the migration in Supabase SQL Editor / CLI against the target project.
4. Run the full quality gate and `tests/test_e2e_ledger_consistency_and_isolation.py`.

## 3. Signed Commit Workflow

```bash
git status -s
git add app/ tests/ GEMINI.md .gemini/ docs/
git commit -S -m "docs(gemini): add GEMINI.md, settings, and operational runbooks"
git log -1 --show-signature
git push origin main
```

Never pass `--no-gpg-sign` and never use `gh` CLI.

## 4. Deploy & Verify (Vercel Production)

Detailed guide: [../.agents/skills/deploy-and-verify/SKILL.md](../.agents/skills/deploy-and-verify/SKILL.md).

GitHub Actions (`.github/workflows/ci-deploy.yml`) runs CI checks only. Deploy explicitly:

```bash
npx --yes vercel deploy --prod --yes

# Smoke checks (use curl rather than system Python urllib on macOS)
curl -fsS https://goldvault-api.vercel.app/health
curl -fsS https://goldvault-api.vercel.app/openapi.json | head -c 200
curl -fsSI https://goldvault-api.vercel.app/docs
curl -fsSI https://goldvault-api.vercel.app/skill.md
```

## 5. Rollback

If a production deploy fails smoke checks:
1. Promote the previous healthy deployment in Vercel (`npx --yes vercel promote <deployment-url>`).
2. Revert the bad commit with a signed commit (`git revert -S <sha> && git push origin main`).
3. Verify `/health` and `/openapi.json` return HTTP 200.

## 6. Troubleshooting

- **`No module named pytest`**: Use `.venv/bin/pytest`, `.venv/bin/ruff`, `.venv/bin/mypy` (or `uv run ...`).
- **Dangling OpenAPI `$ref`**: Register the new Pydantic schema in `app/main.py` (`_OPENAPI_SCHEMA_MODELS`, `_REQUEST_BODY_MODELS`, `_QUERY_MODELS`).
- **Cross-repo enum drift**: Always update `app/domain/enums.py` and `../goldvault/lib/models/enums.dart` together.
