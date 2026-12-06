# GoldVault API & MCP (Python + FastAPI on Vercel)

Authenticated REST API v1 and Streamable HTTP MCP Server for **GoldVault**, built with **Python 3.12+**, **FastAPI**, **Pydantic v2**, and **httpx** on **Vercel Fluid Compute**.

## Features
- **Dual Authentication**:
  - Per-user SHA-256 hashed API keys (`gv_live_*`) with constant-time verification, scopes (`read`/`write`), expiration, rotation, and revocation.
  - Supabase Google OAuth JWT verification for the GoldVault client app.
- **REST API v1 (`/api/v1/*`)**: Bootstrap, profile, spaces, bank accounts & credit cards, movements (with USD→COP live FX conversion), monthly summary (`by_category`, `by_account`, `by_credit_card`), savings goals, and JWT-only API key lifecycle management.
- **Streamable HTTP MCP (`/mcp`)**: Stateless JSON-RPC 2.0 MCP endpoint exposing 10 tools backed by the internal REST API v1 router.
- **Docs**: Custom Spanish documentation at `/` and `/docs`, interactive OpenAPI Swagger UI at `/swagger`, health check at `/health`.

## Local Development
```bash
uv sync --dev
uv run uvicorn app.main:app --reload --port 8000
```

## Quality Checks
```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v
```
