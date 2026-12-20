---
name: db-migration
description: Runbook for authoring idempotent, zero-downtime Supabase PostgreSQL migrations for GoldVault while keeping SupabaseStore and tests compatible.
---

# Runbook: Zero-Downtime Supabase Migrations

Use this runbook whenever changing tables, columns, or `CHECK` constraints in Supabase.

## 1. Naming & Idempotency
- Place SQL files in `migrations/YYYYMMDD_<short_description>.sql`.
- Every statement MUST be idempotent (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, `DROP CONSTRAINT IF EXISTS` before `ADD CONSTRAINT`, `CREATE INDEX IF NOT EXISTS`).
- Always preserve Row-Level Security (`ENABLE ROW LEVEL SECURITY`) and strict `auth.uid() = user_id` policies on user-owned tables.

## 2. Backward-Compatible Code First
- `goldvault-api` may run before the user applies a new SQL migration in Supabase SQL Editor.
- In `app/data/supabase_store.py`, gracefully tolerate missing optional columns (`_NEW_MOVEMENT_KEYS`, fallback queries) and legacy `CHECK` constraints (`_pack_legacy_movement` / `_unpack_movement`) until the migration is verified live.

## 3. Sync Domain Enums & Tests
- Update `app/domain/enums.py` if new enum values are introduced.
- Add or update unit/integration tests covering both migrated and legacy fallback paths in `tests/test_e2e_ledger_consistency_and_isolation.py`.

## 4. Rollout Order
1. Ship and deploy backward-compatible `goldvault-api` code.
2. Provide the exact migration file path (`migrations/YYYYMMDD_...sql`) to the user to run in Supabase SQL Editor.
3. Verify live read/write parity after the migration completes.
