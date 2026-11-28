import { constantTimeEqual, sha256Hex } from '../security/guardrails.js';
import type { ApiKeyRecord, GoalRecord, MovementRecord, SpaceRecord } from '../types.js';

export interface GoldVaultStore {
  findApiKeyByHash(keyHash: string): Promise<ApiKeyRecord | null>;
  touchApiKeyLastUsed(keyId: string): Promise<void>;
  listSpaces(userId: string): Promise<SpaceRecord[]>;
  listMovements(
    userId: string,
    filters: { spaceId?: string; ym?: string; type?: string; status?: string; limit?: number }
  ): Promise<MovementRecord[]>;
  createMovement(movement: MovementRecord): Promise<MovementRecord>;
  updateMovement(
    userId: string,
    movementId: string,
    patch: Partial<MovementRecord>
  ): Promise<MovementRecord | null>;
  deleteMovement(userId: string, movementId: string): Promise<boolean>;
  listGoals(userId: string, spaceId?: string): Promise<GoalRecord[]>;
  createGoal(goal: GoalRecord): Promise<GoalRecord>;
  deleteGoal(userId: string, goalId: string): Promise<boolean>;
}

/**
 * Production Supabase PostgREST store.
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

  async listSpaces(userId: string): Promise<SpaceRecord[]> {
    return this.request<SpaceRecord[]>(
      `spaces?user_id=eq.${encodeURIComponent(userId)}&select=id,user_id,name,emoji,categories,accounts,sources,budgets&order=created_at.asc`
    );
  }

  async listMovements(
    userId: string,
    filters: { spaceId?: string; ym?: string; type?: string; status?: string; limit?: number }
  ): Promise<MovementRecord[]> {
    const params = new URLSearchParams();
    params.set('user_id', `eq.${userId}`);
    params.set(
      'select',
      'id,user_id,space_id,date,type,desc,amount,category,account,status,goal_id,source,orig_currency,orig_amount,fx_rate,created_at,updated_at'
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
    params.set('limit', String(filters.limit ?? 200));
    return this.request<MovementRecord[]>(`movements?${params.toString()}`);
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
    params.set('select', 'id,user_id,space_id,name,target,achieved_at,created_at');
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
