export interface Env {
  SERVER_NAME?: string;
  SERVER_VERSION?: string;
  SUPABASE_URL?: string;
  SUPABASE_SERVICE_ROLE_KEY?: string;
  APP_URL?: string;
  RATE_LIMIT_PER_MINUTE?: string;
}

export interface AuthContext {
  userId: string;
  authMethod: 'api-key' | 'jwt';
  keyId?: string;
  keyName?: string;
  scopes: string[];
  rawToken: string;
}

export interface ApiKeyRecord {
  id: string;
  user_id: string;
  name: string;
  key_prefix: string;
  key_hash: string;
  scopes: string[];
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  created_at: string;
}

export interface PublicApiKeyRecord {
  id: string;
  name: string;
  key_prefix: string;
  scopes: string[];
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  created_at: string;
}

export interface ProfileRecord {
  user_id: string;
  display_name: string | null;
  avatar: string | null;
  updated_at?: string;
}

export interface CategoryRecord {
  name: string;
  icon: string;
}

export interface SpaceRecord {
  id: string;
  user_id: string;
  name: string;
  emoji: string;
  categories: CategoryRecord[];
  accounts: string[];
  credit_cards?: string[];
  sources: string[];
  frequents?: unknown[];
  budgets: Record<string, number>;
  rec_skipped?: string[];
  updated_at?: string;
}

export interface MovementRecord {
  id: string;
  user_id: string;
  space_id: string;
  date: string;
  type: 'expense' | 'saving' | 'income';
  desc: string | null;
  amount: number;
  category: string | null;
  account: string | null;
  payment_method?: 'account' | 'credit_card';
  status: 'paid' | 'pending' | 'cancelled';
  goal_id: string | null;
  source: string | null;
  orig_currency: string | null;
  orig_amount: number | null;
  fx_rate: number | null;
  auto_bank?: string | null;
  auto_raw?: string | null;
  auto_reviewed?: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface GoalRecord {
  id: string;
  user_id: string;
  space_id: string;
  name: string;
  target: number;
  achieved_at: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface GoalWithProgress extends GoalRecord {
  saved: number;
  progress_pct: number;
}

export interface CategoryBreakdown {
  category: string;
  spent: number;
  budget: number | null;
  budget_pct: number | null;
}

export interface MonthlySummary {
  ym: string;
  space_id: string;
  space_name: string;
  currency: 'COP';
  income: number;
  expense: number;
  saving: number;
  available: number;
  movement_count: number;
  pending_count: number;
  pending_total: number;
  by_category: CategoryBreakdown[];
  by_account: Record<string, number>;
  by_credit_card: Record<string, number>;
}
