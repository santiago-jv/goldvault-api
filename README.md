# GoldVault API & MCP Server

Authenticated REST API v1 and Model Context Protocol (MCP) Streamable HTTP server for [GoldVault](https://goldvault-app.vercel.app), built in TypeScript for Cloudflare Workers.

## Endpoints

- `GET /` & `GET /docs` — Interactive API & MCP documentation
- `GET /health` — Service health & tool catalog
- `GET /api/v1/spaces` — List spaces, categories, accounts, and budgets
- `GET /api/v1/summary?ym=YYYY-MM` — Monthly financial summary
- `GET / POST / PATCH / DELETE /api/v1/movements` — Full movement CRUD
- `GET / POST / DELETE /api/v1/goals` — Savings goals management
- `POST /mcp` — Authenticated Streamable HTTP MCP server (internally delegates every tool call to `/api/v1/*`)

## Local Quality Checks

```bash
npm ci
npm run ci   # Prettier + ESLint + tsc + Unit/Security/MCP tests
```

## Cloudflare Deployment Secrets

Set these secrets on the Worker (`wrangler secret put`) and in GitHub Actions repository secrets:

- Worker secret: `SUPABASE_SERVICE_ROLE_KEY`
- GitHub Actions secrets: `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`
