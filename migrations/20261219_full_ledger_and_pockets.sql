-- =============================================================================
-- GoldVault Migration: Full Ledger CHECK Constraints, Pockets & Card APR
-- Date: 2026-12-19
-- Idempotent: safe to run multiple times in Supabase SQL Editor.
-- =============================================================================

-- 1. Expand movements.type CHECK constraint to support full ledger types
ALTER TABLE public.movements
  DROP CONSTRAINT IF EXISTS movements_type_check;
ALTER TABLE public.movements
  ADD CONSTRAINT movements_type_check
  CHECK (type IN ('expense', 'income', 'saving', 'adjustment', 'transfer', 'card_payment', 'loan_payment'));

-- 2. Expand movements.status CHECK constraint to support 'planned'
ALTER TABLE public.movements
  DROP CONSTRAINT IF EXISTS movements_status_check;
ALTER TABLE public.movements
  ADD CONSTRAINT movements_status_check
  CHECK (status IN ('paid', 'pending', 'planned', 'cancelled'));

-- 3. Add annual_rate (% E.A.) for pockets/savings accounts and credit cards
ALTER TABLE public.accounts
  ADD COLUMN IF NOT EXISTS annual_rate numeric NULL;

ALTER TABLE public.credit_cards
  ADD COLUMN IF NOT EXISTS annual_rate numeric NULL;

-- 4. Allow 'pocket' alongside bank/savings/wallet/cash on accounts
ALTER TABLE public.accounts
  DROP CONSTRAINT IF EXISTS accounts_type_check;
ALTER TABLE public.accounts
  ADD CONSTRAINT accounts_type_check
  CHECK (type IN ('bank', 'savings', 'pocket', 'wallet', 'cash'));

-- 5. Indexes for incremental sync and active movement listing
CREATE INDEX IF NOT EXISTS idx_movements_user_updated_at
  ON public.movements (user_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_movements_user_active_date
  ON public.movements (user_id, space_id, date DESC)
  WHERE deleted_at IS NULL;
