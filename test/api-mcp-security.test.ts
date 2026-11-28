import assert from 'node:assert/strict';
import { beforeEach, describe, it } from 'node:test';
import type { GoldVaultStore } from '../src/data/supabase-store.js';
import { createWorkerHandler } from '../src/index.js';
import { resetRateLimiterForTests, sha256Hex } from '../src/security/guardrails.js';
import type {
  ApiKeyRecord,
  GoalRecord,
  MovementRecord,
  ProfileRecord,
  PublicApiKeyRecord,
  SpaceRecord,
} from '../src/types.js';

const JWT_USER_A = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyX2EifQ.sigA';

class InMemoryGoldVaultStore implements GoldVaultStore {
  apiKeys: ApiKeyRecord[] = [];
  profiles: ProfileRecord[] = [];
  spaces: SpaceRecord[] = [];
  movements: MovementRecord[] = [];
  goals: GoalRecord[] = [];
  touchedKeyIds: string[] = [];

  async verifySupabaseJwt(accessToken: string): Promise<{ userId: string } | null> {
    if (accessToken === JWT_USER_A) return { userId: 'user_a' };
    return null;
  }

  async findApiKeyByHash(keyHash: string): Promise<ApiKeyRecord | null> {
    return this.apiKeys.find((k) => k.key_hash === keyHash) ?? null;
  }

  async touchApiKeyLastUsed(keyId: string): Promise<void> {
    this.touchedKeyIds.push(keyId);
  }

  async listApiKeys(userId: string): Promise<PublicApiKeyRecord[]> {
    return this.apiKeys
      .filter((k) => k.user_id === userId)
      .map(({ key_hash: _h, user_id: _u, ...pub }) => pub);
  }

  async insertApiKey(
    record: Omit<ApiKeyRecord, 'id' | 'last_used_at' | 'created_at'>
  ): Promise<PublicApiKeyRecord> {
    const full: ApiKeyRecord = {
      ...record,
      id: `key_${this.apiKeys.length + 1}`,
      last_used_at: null,
      created_at: new Date().toISOString(),
    };
    this.apiKeys.push(full);
    const { key_hash: _h, user_id: _u, ...pub } = full;
    return pub;
  }

  async rotateApiKey(
    userId: string,
    keyId: string,
    newPrefix: string,
    newHash: string
  ): Promise<PublicApiKeyRecord | null> {
    const idx = this.apiKeys.findIndex((k) => k.user_id === userId && k.id === keyId);
    if (idx === -1) return null;
    const updated: ApiKeyRecord = {
      ...this.apiKeys[idx]!,
      key_prefix: newPrefix,
      key_hash: newHash,
      revoked_at: null,
    };
    this.apiKeys[idx] = updated;
    const { key_hash: _h, user_id: _u, ...pub } = updated;
    return pub;
  }

  async revokeApiKey(userId: string, keyId: string): Promise<boolean> {
    const idx = this.apiKeys.findIndex((k) => k.user_id === userId && k.id === keyId);
    if (idx === -1) return false;
    this.apiKeys[idx] = { ...this.apiKeys[idx]!, revoked_at: new Date().toISOString() };
    return true;
  }

  async deleteApiKey(userId: string, keyId: string): Promise<boolean> {
    const before = this.apiKeys.length;
    this.apiKeys = this.apiKeys.filter((k) => !(k.user_id === userId && k.id === keyId));
    return this.apiKeys.length < before;
  }

  async getProfile(userId: string): Promise<ProfileRecord | null> {
    return this.profiles.find((p) => p.user_id === userId) ?? null;
  }

  async upsertProfile(profile: ProfileRecord): Promise<ProfileRecord> {
    this.profiles = this.profiles.filter((p) => p.user_id !== profile.user_id);
    this.profiles.push(profile);
    return profile;
  }

  async listSpaces(userId: string): Promise<SpaceRecord[]> {
    return this.spaces.filter((s) => s.user_id === userId);
  }

  async upsertSpace(space: SpaceRecord): Promise<SpaceRecord> {
    this.spaces = this.spaces.filter((s) => !(s.user_id === space.user_id && s.id === space.id));
    this.spaces.push(space);
    return space;
  }

  async listMovements(
    userId: string,
    filters: { spaceId?: string; ym?: string; type?: string; status?: string; limit?: number }
  ): Promise<MovementRecord[]> {
    let rows = this.movements.filter((m) => m.user_id === userId);
    if (filters.spaceId) rows = rows.filter((m) => m.space_id === filters.spaceId);
    if (filters.ym) rows = rows.filter((m) => m.date.startsWith(filters.ym!));
    if (filters.type) rows = rows.filter((m) => m.type === filters.type);
    if (filters.status) rows = rows.filter((m) => m.status === filters.status);
    return rows.slice(0, filters.limit ?? 200);
  }

  async createMovement(movement: MovementRecord): Promise<MovementRecord> {
    this.movements.push({ ...movement });
    return movement;
  }

  async upsertMovement(movement: MovementRecord): Promise<MovementRecord> {
    this.movements = this.movements.filter(
      (m) => !(m.user_id === movement.user_id && m.id === movement.id)
    );
    this.movements.push({ ...movement });
    return movement;
  }

  async updateMovement(
    userId: string,
    movementId: string,
    patch: Partial<MovementRecord>
  ): Promise<MovementRecord | null> {
    const idx = this.movements.findIndex((m) => m.user_id === userId && m.id === movementId);
    if (idx === -1) return null;
    const updated: MovementRecord = { ...this.movements[idx]!, ...patch };
    this.movements[idx] = updated;
    return updated;
  }

  async deleteMovement(userId: string, movementId: string): Promise<boolean> {
    const before = this.movements.length;
    this.movements = this.movements.filter((m) => !(m.user_id === userId && m.id === movementId));
    return this.movements.length < before;
  }

  async listGoals(userId: string, spaceId?: string): Promise<GoalRecord[]> {
    return this.goals.filter((g) => g.user_id === userId && (!spaceId || g.space_id === spaceId));
  }

  async createGoal(goal: GoalRecord): Promise<GoalRecord> {
    this.goals.push({ ...goal });
    return goal;
  }

  async upsertGoal(goal: GoalRecord): Promise<GoalRecord> {
    this.goals = this.goals.filter((g) => !(g.user_id === goal.user_id && g.id === goal.id));
    this.goals.push({ ...goal });
    return goal;
  }

  async deleteGoal(userId: string, goalId: string): Promise<boolean> {
    const before = this.goals.length;
    this.goals = this.goals.filter((g) => !(g.user_id === userId && g.id === goalId));
    return this.goals.length < before;
  }
}

const KEY_USER_A = 'gv_live_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1111';
const KEY_USER_B = 'gv_live_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb2222';
const KEY_EXPIRED = 'gv_live_cccccccccccccccccccccccccccccccccccc3333';
const KEY_REVOKED = 'gv_live_dddddddddddddddddddddddddddddddddddd4444';
const KEY_READONLY = 'gv_live_eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee5555';

async function createSeededStore(): Promise<InMemoryGoldVaultStore> {
  const store = new InMemoryGoldVaultStore();
  store.apiKeys = [
    {
      id: 'key_a',
      user_id: 'user_a',
      name: 'User A Primary',
      key_prefix: KEY_USER_A.slice(0, 16),
      key_hash: await sha256Hex(KEY_USER_A),
      scopes: ['read', 'write'],
      expires_at: null,
      revoked_at: null,
      last_used_at: null,
      created_at: '2026-11-01T00:00:00Z',
    },
    {
      id: 'key_b',
      user_id: 'user_b',
      name: 'User B Primary',
      key_prefix: KEY_USER_B.slice(0, 16),
      key_hash: await sha256Hex(KEY_USER_B),
      scopes: ['read', 'write'],
      expires_at: null,
      revoked_at: null,
      last_used_at: null,
      created_at: '2026-11-01T00:00:00Z',
    },
    {
      id: 'key_exp',
      user_id: 'user_a',
      name: 'Expired Key',
      key_prefix: KEY_EXPIRED.slice(0, 16),
      key_hash: await sha256Hex(KEY_EXPIRED),
      scopes: ['read', 'write'],
      expires_at: '2020-01-01T00:00:00Z',
      revoked_at: null,
      last_used_at: null,
      created_at: '2020-01-01T00:00:00Z',
    },
    {
      id: 'key_rev',
      user_id: 'user_a',
      name: 'Revoked Key',
      key_prefix: KEY_REVOKED.slice(0, 16),
      key_hash: await sha256Hex(KEY_REVOKED),
      scopes: ['read', 'write'],
      expires_at: null,
      revoked_at: '2026-11-10T00:00:00Z',
      last_used_at: null,
      created_at: '2026-11-01T00:00:00Z',
    },
    {
      id: 'key_ro',
      user_id: 'user_a',
      name: 'Read Only Key',
      key_prefix: KEY_READONLY.slice(0, 16),
      key_hash: await sha256Hex(KEY_READONLY),
      scopes: ['read'],
      expires_at: null,
      revoked_at: null,
      last_used_at: null,
      created_at: '2026-11-01T00:00:00Z',
    },
  ];
  store.spaces = [
    {
      id: 'space_a',
      user_id: 'user_a',
      name: 'Personal',
      emoji: '💰',
      categories: [{ name: 'Mercado', icon: '🛒' }],
      accounts: ['Nequi', 'Nu Bank'],
      sources: ['Salario'],
      budgets: { Mercado: 800000 },
    },
    {
      id: 'space_b',
      user_id: 'user_b',
      name: 'Private B',
      emoji: '🔒',
      categories: [{ name: 'Otros', icon: '✨' }],
      accounts: ['Efectivo'],
      sources: ['Negocio'],
      budgets: {},
    },
  ];
  store.movements = [
    {
      id: 'mv_user_b_secret',
      user_id: 'user_b',
      space_id: 'space_b',
      date: '2026-11-15',
      type: 'income',
      desc: 'User B Confidential Salary',
      amount: 9999999,
      category: null,
      account: 'Efectivo',
      status: 'paid',
      goal_id: null,
      source: 'Negocio',
      orig_currency: null,
      orig_amount: null,
      fx_rate: null,
    },
  ];
  store.goals = [
    {
      id: 'goal_user_b_secret',
      user_id: 'user_b',
      space_id: 'space_b',
      name: 'User B Secret Goal',
      target: 50000000,
      achieved_at: null,
    },
  ];
  return store;
}

describe('GoldVault API & MCP — Security, Pentesting & Functional QA', () => {
  beforeEach(() => {
    resetRateLimiterForTests();
  });

  it('serves public /docs and /health with strict OWASP security headers', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    const docsRes = await worker.fetch(new Request('https://api.goldvault.test/docs'));
    assert.equal(docsRes.status, 200);
    assert.match(docsRes.headers.get('Content-Type') ?? '', /text\/html/);
    assert.equal(docsRes.headers.get('X-Content-Type-Options'), 'nosniff');
    assert.equal(docsRes.headers.get('X-Frame-Options'), 'DENY');
    const html = await docsRes.text();
    assert.match(html, /GoldVault API &amp; MCP/);

    const healthRes = await worker.fetch(new Request('https://api.goldvault.test/health'));
    assert.equal(healthRes.status, 200);
    const health = (await healthRes.json()) as { ok: boolean; auth: string; mcp_tools: string[] };
    assert.equal(health.ok, true);
    assert.equal(health.auth, 'api-key');
    assert.equal(health.mcp_tools.length, 10);
  });

  it('blocks unauthenticated, query-string, malformed, revoked, expired, and under-scoped API keys', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // 1. Missing header
    const noAuth = await worker.fetch(new Request('https://api.goldvault.test/api/v1/spaces'));
    assert.equal(noAuth.status, 401);

    // 2. Query-string key must be rejected to avoid log leakage
    const qsAuth = await worker.fetch(
      new Request(`https://api.goldvault.test/api/v1/spaces?api_key=${KEY_USER_A}`)
    );
    assert.equal(qsAuth.status, 401);

    // 3. Malformed key
    const badFmt = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/spaces', {
        headers: { Authorization: 'Bearer not_a_valid_key' },
      })
    );
    assert.equal(badFmt.status, 401);

    // 4. Expired key
    const expired = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/spaces', {
        headers: { Authorization: `Bearer ${KEY_EXPIRED}` },
      })
    );
    assert.equal(expired.status, 401);

    // 5. Revoked key
    const revoked = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/spaces', {
        headers: { 'X-API-Key': KEY_REVOKED },
      })
    );
    assert.equal(revoked.status, 401);

    // 6. Read-only key cannot mutate data (403)
    const roWrite = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_READONLY}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ type: 'expense', amount: 10000 }),
      })
    );
    assert.equal(roWrite.status, 403);
  });

  it('defends against SQL injection, PostgREST filter injection, mass assignment, and oversized payloads', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // SQLi in ym query parameter
    const sqliYm = await worker.fetch(
      new Request(
        `https://api.goldvault.test/api/v1/summary?ym=${encodeURIComponent("2026-11'; DROP TABLE movements;--")}`,
        { headers: { Authorization: `Bearer ${KEY_USER_A}` } }
      )
    );
    assert.equal(sqliYm.status, 400);

    // PostgREST filter injection in space_id
    const pgFilter = await worker.fetch(
      new Request(
        `https://api.goldvault.test/api/v1/movements?space_id=${encodeURIComponent('space_a,user_id.neq.null')}`,
        { headers: { Authorization: `Bearer ${KEY_USER_A}` } }
      )
    );
    assert.equal(pgFilter.status, 400);

    // SQLi in path parameter
    const sqliPath = await worker.fetch(
      new Request(
        `https://api.goldvault.test/api/v1/movements/${encodeURIComponent("mv_1' OR '1'='1")}`,
        { method: 'DELETE', headers: { Authorization: `Bearer ${KEY_USER_A}` } }
      )
    );
    assert.equal(sqliPath.status, 400);

    // Mass-assignment attempt trying to forge user_id
    const massAssign = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          type: 'expense',
          amount: 15000,
          user_id: 'user_b',
        }),
      })
    );
    assert.equal(massAssign.status, 400);

    // Oversized body (> 32 KB)
    const hugeBody = JSON.stringify({ type: 'expense', amount: 1000, desc: 'A'.repeat(40_000) });
    const tooLarge = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: hugeBody,
      })
    );
    assert.equal(tooLarge.status, 413);
  });

  it('enforces strict multi-tenant IDOR isolation between User A and User B', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // User A listing movements must never see User B data
    const listRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements?ym=2026-11', {
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(listRes.status, 200);
    const listed = (await listRes.json()) as { count: number; movements: MovementRecord[] };
    assert.equal(listed.count, 0);

    // User A cannot PATCH User B's movement
    const patchRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements/mv_user_b_secret', {
        method: 'PATCH',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ amount: 1 }),
      })
    );
    assert.equal(patchRes.status, 404);

    // User A cannot DELETE User B's movement or goal
    const delMov = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements/mv_user_b_secret', {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(delMov.status, 404);

    const delGoal = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/goals/goal_user_b_secret', {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(delGoal.status, 404);
  });

  it('supports full REST API v1 CRUD and monthly summary calculations', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // Create income + expense
    const incRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          type: 'income',
          amount: 3000000,
          desc: 'Nómina noviembre',
          date: '2026-11-01',
        }),
      })
    );
    assert.equal(incRes.status, 201);

    const expRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          type: 'expense',
          amount: 200000,
          desc: 'Supermercado',
          category: 'Mercado',
          account: 'Nequi',
          date: '2026-11-05',
        }),
      })
    );
    assert.equal(expRes.status, 201);
    const expData = (await expRes.json()) as { movement: MovementRecord };

    // Summary reflects 3,000,000 - 200,000 = 2,800,000 and 25% of Mercado budget (800,000)
    const sumRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/summary?ym=2026-11', {
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(sumRes.status, 200);
    const sumData = (await sumRes.json()) as {
      summary: {
        income: number;
        expense: number;
        available: number;
        by_category: Array<{ budget_pct: number }>;
      };
    };
    assert.equal(sumData.summary.income, 3000000);
    assert.equal(sumData.summary.expense, 200000);
    assert.equal(sumData.summary.available, 2800000);
    assert.equal(sumData.summary.by_category[0]?.budget_pct, 25);

    // Delete movement
    const delRes = await worker.fetch(
      new Request(`https://api.goldvault.test/api/v1/movements/${expData.movement.id}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(delRes.status, 200);
  });

  it('executes authenticated MCP Streamable HTTP tools backed by the REST API v1', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // Unauthenticated MCP must return 401
    const unauthMcp = await worker.fetch(
      new Request('https://api.goldvault.test/mcp', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
        },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
      })
    );
    assert.equal(unauthMcp.status, 401);

    // Authenticated tools/list
    const listToolsRes = await worker.fetch(
      new Request('https://api.goldvault.test/mcp', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
        },
        body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
      })
    );
    assert.equal(listToolsRes.status, 200);
    const listToolsJson = (await listToolsRes.json()) as {
      result: { tools: Array<{ name: string }> };
    };
    assert.ok(listToolsJson.result.tools.some((t) => t.name === 'create_movement'));
    assert.ok(listToolsJson.result.tools.some((t) => t.name === 'get_monthly_summary'));

    // Authenticated tools/call -> create_movement
    const createCallRes = await worker.fetch(
      new Request('https://api.goldvault.test/mcp', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
          Accept: 'application/json, text/event-stream',
        },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 2,
          method: 'tools/call',
          params: {
            name: 'create_movement',
            arguments: {
              type: 'expense',
              amount: 45000,
              desc: 'Cena con amigos',
              category: 'Comida',
              account: 'Nequi',
              date: '2026-11-28',
            },
          },
        }),
      })
    );
    assert.equal(createCallRes.status, 200);
    const createCallJson = (await createCallRes.json()) as {
      result: { isError?: boolean; content: Array<{ text: string }> };
    };
    assert.equal(createCallJson.result.isError, false);
    const createdPayload = JSON.parse(createCallJson.result.content[0]!.text) as {
      ok: boolean;
      movement: MovementRecord;
    };
    assert.equal(createdPayload.ok, true);
    assert.equal(createdPayload.movement.amount, 45000);
    assert.equal(createdPayload.movement.user_id, 'user_a');
  });

  it('enforces edge rate limiting with 429 and Retry-After header', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    for (let i = 0; i < 3; i += 1) {
      const okRes = await worker.fetch(
        new Request('https://api.goldvault.test/health', {
          headers: { 'CF-Connecting-IP': '203.0.113.55' },
        }),
        { RATE_LIMIT_PER_MINUTE: '3' }
      );
      assert.equal(okRes.status, 200);
    }

    const blocked = await worker.fetch(
      new Request('https://api.goldvault.test/health', {
        headers: { 'CF-Connecting-IP': '203.0.113.55' },
      }),
      { RATE_LIMIT_PER_MINUTE: '3' }
    );
    assert.equal(blocked.status, 429);
    assert.ok(blocked.headers.get('Retry-After'));
  });

  it('supports Supabase JWT for frontend bootstrap/upserts and JWT-only API key lifecycle', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // An API key must NOT be allowed to create/manage other API keys (403)
    const escRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/api-keys', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ name: 'Escalated Key' }),
      })
    );
    assert.equal(escRes.status, 403);

    // Supabase JWT can bootstrap the app
    const bootRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/bootstrap', {
        headers: { Authorization: `Bearer ${JWT_USER_A}` },
      })
    );
    assert.equal(bootRes.status, 200);
    const boot = (await bootRes.json()) as { ok: boolean; spaces: SpaceRecord[] };
    assert.equal(boot.ok, true);
    assert.equal(boot.spaces.length, 1);

    // Supabase JWT creates a new API key -> works -> rotates -> old key immediately fails (401), new key works (200)
    const createKeyRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/api-keys', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${JWT_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ name: 'Claude Desktop', expires_in_days: 90 }),
      })
    );
    assert.equal(createKeyRes.status, 201);
    const created = (await createKeyRes.json()) as {
      api_key: PublicApiKeyRecord;
      secret: string;
    };
    assert.match(created.secret, /^gv_live_/);

    const rotRes = await worker.fetch(
      new Request(`https://api.goldvault.test/api/v1/api-keys/${created.api_key.id}/rotate`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${JWT_USER_A}` },
      })
    );
    assert.equal(rotRes.status, 200);
    const rotated = (await rotRes.json()) as { secret: string };
    assert.notEqual(rotated.secret, created.secret);

    // Old secret is rejected immediately
    const oldUse = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/spaces', {
        headers: { Authorization: `Bearer ${created.secret}` },
      })
    );
    assert.equal(oldUse.status, 401);

    // New rotated secret works immediately
    const newUse = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/spaces', {
        headers: { Authorization: `Bearer ${rotated.secret}` },
      })
    );
    assert.equal(newUse.status, 200);
  });

  it('supports creating USD movements via REST API and MCP with automatic COP conversion', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    const res = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          type: 'expense',
          amount: 20.5,
          currency: 'USD',
          fx_rate: 4000,
          desc: 'Claude Pro',
          category: 'Suscripciones',
          account: 'MORSE',
          date: '2026-11-28',
        }),
      })
    );
    assert.equal(res.status, 201);
    const data = (await res.json()) as { movement: MovementRecord };
    assert.equal(data.movement.amount, 82000);
    assert.equal(data.movement.orig_currency, 'USD');
    assert.equal(data.movement.orig_amount, 20.5);
    assert.equal(data.movement.fx_rate, 4000);
  });

  it('supports credit cards management, credit_card movement shorthand, and summary by_credit_card', async () => {
    const store = await createSeededStore();
    const worker = createWorkerHandler(store);

    // 1. Add a credit card via REST
    const addCardRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/credit-cards', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ name: 'Nu Crédito' }),
      })
    );
    assert.equal(addCardRes.status, 201);
    const addCardData = (await addCardRes.json()) as { credit_cards: string[] };
    assert.deepEqual(addCardData.credit_cards, ['Nu Crédito']);

    // 2. Record a credit card expense using shorthand (auto-registers new card if unseen)
    const cardExpRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/movements', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${KEY_USER_A}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          type: 'expense',
          amount: 150000,
          desc: 'Vuelo nacional',
          category: 'Transporte',
          credit_card: 'Visa Bancolombia',
          date: '2026-11-20',
        }),
      })
    );
    assert.equal(cardExpRes.status, 201);
    const cardExpData = (await cardExpRes.json()) as { movement: MovementRecord };
    assert.equal(cardExpData.movement.payment_method, 'credit_card');
    assert.equal(cardExpData.movement.account, 'Visa Bancolombia');

    // 3. Summary separates by_credit_card from by_account
    const sumRes = await worker.fetch(
      new Request('https://api.goldvault.test/api/v1/summary?ym=2026-11', {
        headers: { Authorization: `Bearer ${KEY_USER_A}` },
      })
    );
    assert.equal(sumRes.status, 200);
    const sumData = (await sumRes.json()) as {
      summary: { by_account: Record<string, number>; by_credit_card: Record<string, number> };
    };
    assert.equal(sumData.summary.by_credit_card['Visa Bancolombia'], 150000);
    assert.equal(sumData.summary.by_account['Visa Bancolombia'], undefined);

    // 4. Delete a credit card
    const delCardRes = await worker.fetch(
      new Request(
        `https://api.goldvault.test/api/v1/credit-cards/${encodeURIComponent('Nu Crédito')}`,
        {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${KEY_USER_A}` },
        }
      )
    );
    assert.equal(delCardRes.status, 200);
    const delCardData = (await delCardRes.json()) as { credit_cards: string[] };
    assert.deepEqual(delCardData.credit_cards, ['Visa Bancolombia']);
  });
});
