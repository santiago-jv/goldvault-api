---
trigger: always_on
---

# Git Signing, Remote & Deployment Rules (`goldvault-api`)

1. **Personal GitHub Account Only**:
   - `origin` MUST remain `git@github-personal:santiago-jv/goldvault-api.git`.
   - NEVER use `gh` CLI (it is authenticated to a different account). Use `git` over SSH only.

2. **Mandatory SSH Commit Signing**:
   - Every commit MUST be signed using the user's SSH signing key: `git commit -S -m "..."`.
   - NEVER use `--no-gpg-sign` or disable `commit.gpgsign`.
   - Verify the signature after committing with `git log -1 --show-signature` (must show `Good "git" signature`).
   - If the SSH agent is blocked in a restricted sandbox, STOP and ask the user to unlock/sign rather than bypassing signing.
   - Always append the Gemini co-author trailer (separated by a blank line) so GitHub renders the official Gemini icon:
     `Co-authored-by: Gemini (Antigravity) <176961590+gemini-code-assist[bot]@users.noreply.github.com>`

3. **Quality Gate Before Commit**:
   - Run and pass all four commands before committing:
     ```bash
     uv run ruff format --check .
     uv run ruff check .
     uv run mypy app tests
     uv run pytest -v
     ```

4. **Production Deployment**:
   - Pushing to `origin main` triggers CI verification (`.github/workflows/ci-deploy.yml`) ONLY.
   - Production deployment to `https://goldvault-api.vercel.app` is performed explicitly via `npx --yes vercel deploy --prod --yes` followed by `curl` smoke checks.
