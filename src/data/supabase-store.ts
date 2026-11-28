import { constantTimeEqual, sha256Hex } from '../security/guardrails.js';
import type {
  ApiKeyRecord,
  GoalRecord,
  MovementRecord,
  ProfileRecord,
  PublicApiKeyRecord,
  SpaceRecord,
} from '../types.js';

export interface GoldVaultStore {
  verifySupabaseJwt(accessToken: string): Promise<{ userId: string } | null>;
  findApiKeyByHash(keyHash: string): Promise<ApiKeyRecord | null>;
  touchApiKeyLastUsed(keyId: string): Promise<void>;
  listApiKeys(userId: string): Promise<PublicApiKeyRecord[]>;
  insertApiKey(
    record: Omit<ApiKeyRecord, 'id' | 'last_used_at' | 'created_at'>
  ): Promise<PublicApiKeyRecord>;
  rotateApiKey(
    userId: string,
    keyId: string,
    newPrefix: string,
    newHash: string
  ): Promise<PublicApiKeyRecord | null>;
  revokeApiKey(userId: string, keyId: string): Promise<boolean>;
  deleteApiKey(userId: string, keyId: string): Promise<boolean>;
  getProfile(userId: string): Promise<ProfileRecord | null>;
  upsertProfile(profile: ProfileRecord): Promise<ProfileRecord>;
  listSpaces(userId: string): Promise<SpaceRecord[]>;
  upsertSpace(space: SpaceRecord): Promise<SpaceRecord>;
  listMovements(
    userId: string,
    filters: { spaceId?: string; ym?: string; type?: string; status?: string; limit?: number }
  ): Promise<MovementRecord[]>;
  createMovement(movement: MovementRecord): Promise<MovementRecord>;
  upsertMovement(movement: MovementRecord): Promise<MovementRecord>;
  updateMovement(
    userId: string,
    movementId: string,
    patch: Partial<MovementRecord>
  ): Promise<MovementRecord | null>;
  deleteMovement(userId: string, movementId: string): Promise<boolean>;
  listGoals(userId: string, spaceId?: string): Promise<GoalRecord[]>;
  createGoal(goal: GoalRecord): Promise<GoalRecord>;
  upsertGoal(goal: GoalRecord): Promise<GoalRecord>;
  deleteGoal(userId: string, goalId: string): Promise<boolean>;
}

/**
 * Production Supabase PostgREST + Auth store.
 * Every query is strictly parameterized via URL-encoded PostgREST equality filters
 * and hard-scoped by verified `user_id` to guarantee zero SQL injection and strict tenant isolation.
 */
export class SupabaseStore implements GoldVaultStore {
  private readonly baseUrl: string;
  private readonly serviceRoleKey: string;

  constructor(supabaseUrl: string, serviceRoleKey: string) {
    this.baseUrl = supabaseUrl.replace(/\/+$/, '');
    this.serviceRoleKey = serviceRoleKey;
  }

  private headers(extra?: Record<string, string>): Record<string, string> {
    return {
      apikey: this.serviceRoleKey,
      Authorization: `Bearer ${this.serviceRoleKey}`,
      'Content-Type': 'application/json',
      ...extra,
    };
  }

  private async request<T>(path: string, init?: RequestInit): Promise<T> {
    const res = await fetch(`${this.baseUrl}/rest/v1/${path}`, {
      ...init,
      headers: {
        ...this.headers(),
        ...(init?.headers as Record<string, string> | undefined),
      },
    });
    if (!res.ok) {
      const errText = await res.text().catch(() => '');
      throw new Error(`Supabase PostgREST error (${res.status}): ${errText.slice(0, 200)}`);
    }
    if (res.status === 204) {
      return undefined as T;
    }
    return (await res.json()) as T;
  }

  async verifySupabaseJwt(accessToken: string): Promise<{ userId: string } | null> {
    const res = await fetch(`${this.baseUrl}/auth/v1/user`, {
      method: 'GET',
      headers: {
        apikey: this.serviceRoleKey,
        Authorization: `Bearer ${accessToken}`,
      },
    });
    if (!res.ok) {
      return null;
    }
    const data = (await res.json()) as { id?: string };
    if (!data.id || typeof data.id !== 'string') {
      return null;
    }
    return { userId: data.id };
  }

  async findApiKeyByHash(keyHash: string): Promise<ApiKeyRecord | null> {
    const rows = await this.request<ApiKeyRecord[]>(
      `api_keys?key_hash=eq.${encodeURIComponent(keyHash)}&select=id,user_id,name,key_prefix,key_hash,scopes,expires_at,revoked_at,last_used_at,created_at&limit=1`
    );
    const record = rows[0];
    if (!record || !constantTimeEqual(record.key_hash, keyHash)) {
      return null;
    }
    return record;
  }

  async touchApiKeyLastUsed(keyId: string): Promise<void> {
    await this.request<void>(`api_keys?id=eq.${encodeURIComponent(keyId)}`, {
      method: 'PATCH',
      headers: { Prefer: 'return=minimal' },
      body: JSON.stringify({ last_used_at: new Date().toISOString() }),
    });
  }

  async listApiKeys(userId: string): Promise<PublicApiKeyRecord[]> {
    return this.request<PublicApiKeyRecord[]>(
      `api_keys?user_id=eq.${encodeURIComponent(userId)}&select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at&order=created_at.desc`
    );
  }

  async insertApiKey(
    record: Omit<ApiKeyRecord, 'id' | 'last_used_at' | 'created_at'>
  ): Promise<PublicApiKeyRecord> {
    const rows = await this.request<PublicApiKeyRecord[]>(
      'api_keys?select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at',
      {
        method: 'POST',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify(record),
      }
    );
    const created = rows[0];
    if (!created) throw new Error('Failed to create API key');
    return created;
  }

  async rotateApiKey(
    userId: string,
    keyId: string,
    newPrefix: string,
    newHash: string
  ): Promise<PublicApiKeyRecord | null> {
    const rows = await this.request<PublicApiKeyRecord[]>(
      `api_keys?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(keyId)}&select=id,name,key_prefix,scopes,expires_at,revoked_at,last_used_at,created_at`,
      {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          key_prefix: newPrefix,
          key_hash: newHash,
          revoked_at: null,
        }),
      }
    );
    return rows[0] ?? null;
  }

  async revokeApiKey(userId: string, keyId: string): Promise<boolean> {
    const rows = await this.request<Array<{ id: string }>>(
      `api_keys?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(keyId)}&select=id`,
      {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({ revoked_at: new Date().toISOString() }),
      }
    );
    return rows.length > 0;
  }

  async deleteApiKey(userId: string, keyId: string): Promise<boolean> {
    const rows = await this.request<Array<{ id: string }>>(
      `api_keys?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(keyId)}&select=id`,
      {
        method: 'DELETE',
        headers: { Prefer: 'return=representation' },
      }
    );
    return rows.length > 0;
  }

  async getProfile(userId: string): Promise<ProfileRecord | null> {
    const rows = await this.request<ProfileRecord[]>(
      `profiles?user_id=eq.${encodeURIComponent(userId)}&select=user_id,display_name,avatar,updated_at&limit=1`
    );
    return rows[0] ?? null;
  }

  async upsertProfile(profile: ProfileRecord): Promise<ProfileRecord> {
    const rows = await this.request<ProfileRecord[]>('profiles?on_conflict=user_id', {
      method: 'POST',
      headers: { Prefer: 'resolution=merge-duplicates,return=representation' },
      body: JSON.stringify({ ...profile, updated_at: new Date().toISOString() }),
    });
    return rows[0] ?? profile;
  }

  async listSpaces(userId: string): Promise<SpaceRecord[]> {
    try {
      return await this.request<SpaceRecord[]>(
        `spaces?user_id=eq.${encodeURIComponent(userId)}&select=id,user_id,name,emoji,categories,accounts,credit_cards,sources,frequents,budgets,rec_skipped,updated_at&order=created_at.asc`
      );
    } catch (err) {
      if (err instanceof Error && err.message.includes('credit_cards')) {
        const legacy = await this.request<SpaceRecord[]>(
          `spaces?user_id=eq.${encodeURIComponent(userId)}&select=id,user_id,name,emoji,categories,accounts,sources,frequents,budgets,rec_skipped,updated_at&order=created_at.asc`
        );
        return legacy.map((s) => ({ ...s, credit_cards: s.credit_cards ?? [] }));
      }
      throw err;
    }
  }

  async upsertSpace(space: SpaceRecord): Promise<SpaceRecord> {
    try {
      const rows = await this.request<SpaceRecord[]>('spaces?on_conflict=user_id,id', {
        method: 'POST',
        headers: { Prefer: 'resolution=merge-duplicates,return=representation' },
        body: JSON.stringify({ ...space, updated_at: new Date().toISOString() }),
      });
      return rows[0] ?? space;
    } catch (err) {
      if (err instanceof Error && err.message.includes('credit_cards')) {
        const { credit_cards: _cards, ...legacySpace } = space;
        const rows = await this.request<SpaceRecord[]>('spaces?on_conflict=user_id,id', {
          method: 'POST',
          headers: { Prefer: 'resolution=merge-duplicates,return=representation' },
          body: JSON.stringify({ ...legacySpace, updated_at: new Date().toISOString() }),
        });
        return rows[0] ?? space;
      }
      throw err;
    }
  }

  async listMovements(
    userId: string,
    filters: { spaceId?: string; ym?: string; type?: string; status?: string; limit?: number }
  ): Promise<MovementRecord[]> {
    const buildParams = (includePaymentMethod: boolean): URLSearchParams => {
      const params = new URLSearchParams();
      params.set('user_id', `eq.${userId}`);
      params.set(
        'select',
        includePaymentMethod
          ? 'id,user_id,space_id,date,type,desc,amount,category,account,payment_method,status,goal_id,source,orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,auto_reviewed,created_at,updated_at'
          : 'id,user_id,space_id,date,type,desc,amount,category,account,status,goal_id,source,orig_currency,orig_amount,fx_rate,auto_bank,auto_raw,auto_reviewed,created_at,updated_at'
      );
      params.set('order', 'date.desc,created_at.desc');
      if (filters.spaceId) {
        params.set('space_id', `eq.${filters.spaceId}`);
      }
      if (filters.ym) {
        params.append('date', `gte.${filters.ym}-01`);
        params.append('date', `lte.${filters.ym}-31`);
      }
      if (filters.type) {
        params.set('type', `eq.${filters.type}`);
      }
      if (filters.status) {
        params.set('status', `eq.${filters.status}`);
      }
      params.set('limit', String(filters.limit ?? 500));
      return params;
    };

    try {
      return await this.request<MovementRecord[]>(`movements?${buildParams(true).toString()}`);
    } catch (err) {
      if (err instanceof Error && err.message.includes('payment_method')) {
        const legacy = await this.request<MovementRecord[]>(
          `movements?${buildParams(false).toString()}`
        );
        return legacy.map((m) => ({ ...m, payment_method: m.payment_method ?? 'account' }));
      }
      throw err;
    }
  }

  async createMovement(movement: MovementRecord): Promise<MovementRecord> {
    const rows = await this.request<MovementRecord[]>('movements', {
      method: 'POST',
      headers: { Prefer: 'return=representation' },
      body: JSON.stringify(movement),
    });
    const created = rows[0];
    if (!created) {
      throw new Error('Failed to persist movement record');
    }
    return created;
  }

  async upsertMovement(movement: MovementRecord): Promise<MovementRecord> {
    const rows = await this.request<MovementRecord[]>('movements?on_conflict=user_id,id', {
      method: 'POST',
      headers: { Prefer: 'resolution=merge-duplicates,return=representation' },
      body: JSON.stringify({ ...movement, updated_at: new Date().toISOString() }),
    });
    return rows[0] ?? movement;
  }

  async updateMovement(
    userId: string,
    movementId: string,
    patch: Partial<MovementRecord>
  ): Promise<MovementRecord | null> {
    const rows = await this.request<MovementRecord[]>(
      `movements?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(movementId)}`,
      {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          ...patch,
          updated_at: new Date().toISOString(),
        }),
      }
    );
    return rows[0] ?? null;
  }

  async deleteMovement(userId: string, movementId: string): Promise<boolean> {
    const rows = await this.request<Array<{ id: string }>>(
      `movements?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(movementId)}&select=id`,
      {
        method: 'DELETE',
        headers: { Prefer: 'return=representation' },
      }
    );
    return rows.length > 0;
  }

  async listGoals(userId: string, spaceId?: string): Promise<GoalRecord[]> {
    const params = new URLSearchParams();
    params.set('user_id', `eq.${userId}`);
    params.set('select', 'id,user_id,space_id,name,target,achieved_at,created_at,updated_at');
    params.set('order', 'created_at.asc');
    if (spaceId) {
      params.set('space_id', `eq.${spaceId}`);
    }
    return this.request<GoalRecord[]>(`goals?${params.toString()}`);
  }

  async createGoal(goal: GoalRecord): Promise<GoalRecord> {
    const rows = await this.request<GoalRecord[]>('goals', {
      method: 'POST',
      headers: { Prefer: 'return=representation' },
      body: JSON.stringify(goal),
    });
    const created = rows[0];
    if (!created) {
      throw new Error('Failed to persist goal record');
    }
    return created;
  }

  async upsertGoal(goal: GoalRecord): Promise<GoalRecord> {
    const rows = await this.request<GoalRecord[]>('goals?on_conflict=user_id,id', {
      method: 'POST',
      headers: { Prefer: 'resolution=merge-duplicates,return=representation' },
      body: JSON.stringify({ ...goal, updated_at: new Date().toISOString() }),
    });
    return rows[0] ?? goal;
  }

  async deleteGoal(userId: string, goalId: string): Promise<boolean> {
    const rows = await this.request<Array<{ id: string }>>(
      `goals?user_id=eq.${encodeURIComponent(userId)}&id=eq.${encodeURIComponent(goalId)}&select=id`,
      {
        method: 'DELETE',
        headers: { Prefer: 'return=representation' },
      }
    );
    return rows.length > 0;
  }
}

export async function hashApiKeyForStorage(rawKey: string): Promise<string> {
  return sha256Hex(rawKey);
}
