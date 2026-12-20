-- GoldVault: Add calendar-day interest accrual metadata to loans
-- Idempotent & safe to re-run in Supabase SQL Editor.

ALTER TABLE public.loans
  ADD COLUMN IF NOT EXISTS disbursement_date DATE,
  ADD COLUMN IF NOT EXISTS interest_basis TEXT NOT NULL DEFAULT 'equal_months';

ALTER TABLE public.loans
  DROP CONSTRAINT IF EXISTS loans_interest_basis_check;

ALTER TABLE public.loans
  ADD CONSTRAINT loans_interest_basis_check
  CHECK (interest_basis IN ('equal_months', 'calendar_days'));
