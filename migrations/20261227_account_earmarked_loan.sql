-- GoldVault: savings pockets that back a loan installment (2026-12-27)
-- A savings/pocket account can declare which loan it backs (loan id or name) so
-- GET /summary real_available does not subtract that installment a second time.

alter table if exists public.accounts
  add column if not exists earmarked_loan_id text;
