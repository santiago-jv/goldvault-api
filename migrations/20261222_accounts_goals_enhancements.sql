-- GoldVault Accounts & Goals Enhancements (2026-12-22)
-- 1. Exclude accounts from liquid/savings totals + account notes
-- 2. Manual goal saved override + linked_account_id (auto-synced goal progress)

alter table if exists public.accounts
  add column if not exists excluded boolean not null default false,
  add column if not exists notes text;

alter table if exists public.goals
  add column if not exists saved numeric,
  add column if not exists linked_account_id text;
