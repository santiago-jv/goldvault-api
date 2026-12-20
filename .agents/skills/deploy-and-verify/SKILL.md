---
name: deploy-and-verify
description: Runbook to run the full goldvault-api quality gate, create a signed SSH commit, push to main, deploy to Vercel production, and run live HTTPS smoke tests.
---

# Runbook: Deploy & Verify `goldvault-api`

Follow these steps in order whenever shipping changes to `goldvault-api`:

## 1. Run the Full Local Quality Gate
```bash
cd /Users/santiago-jv/Desktop/personal/projects/goldvault-api
uv run ruff format .
uv run ruff format --check .
uv run ruff check .
uv run mypy app tests
uv run pytest -v
```
All four checks must exit `0` with zero warnings or skipped contract regressions.

## 2. Inspect Changes & Commit with SSH Signature
```bash
git status --short
git add <intended-files>
git commit -S -m "<type>: <concise English summary>"
git log -1 --show-signature
```
Confirm output contains `Good "git" signature`. NEVER use `--no-gpg-sign`.

## 3. Push to GitHub via SSH (`origin main`)
```bash
git push origin main
```
NEVER use `gh` CLI.

## 4. Deploy to Vercel Production
```bash
npx --yes vercel deploy --prod --yes
```
Confirm the production alias resolves to `https://goldvault-api.vercel.app`.

## 5. Run Live Production Smoke Checks
Use `curl` (do not rely on macOS system Python `urllib` SSL certificates):
```bash
curl -fsS https://goldvault-api.vercel.app/health
curl -fsS https://goldvault-api.vercel.app/openapi.json | head -c 300
curl -fsSI https://goldvault-api.vercel.app/docs | head -n 10
curl -fsSI https://goldvault-api.vercel.app/skill.md | head -n 10
```
Verify:
- `/health` returns `"ok": true` and the expected `APP_VERSION`.
- `/openapi.json`, `/docs`, and `/skill.md` return HTTP `200`.
