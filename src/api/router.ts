import type { GoldVaultStore } from '../data/supabase-store.js';
import {
  API_KEY_PATTERN,
  extractApiKey,
  generateSecureId,
  jsonResponse,
  type RateLimitDecision,
  readBoundedJsonBody,
  sha256Hex,
} from '../security/guardrails.js';
import type {
  AuthContext,
  CategoryBreakdown,
  GoalRecord,
  GoalWithProgress,
  MonthlySummary,
  MovementRecord,
  SpaceRecord,
} from '../types.js';
import {
  CreateGoalSchema,
  CreateMovementSchema,
  currentIsoDate,
  currentYearMonth,
  ListMovementsQuerySchema,
  SafeIdSchema,
  SummaryQuerySchema,
  UpdateMovementSchema,
} from '../validation/schemas.js';

export interface AuthResult {
  ok: true;
  auth: AuthContext;
}

export interface AuthFailure {
  ok: false;
  response: Response;
}

/**
 * Authenticates an incoming API or MCP request against hashed per-user API keys in Supabase.
 * Enforces format validation, revocation checks, expiration checks, and optional scope checks.
 */
export async function authenticateRequest(
  request: Request,
  store: GoldVaultStore,
  rate?: RateLimitDecision,
  requiredScope: 'read' | 'write' = 'read',
  waitUntil?: (promise: Promise<unknown>) => void
): Promise<AuthResult | AuthFailure> {
  const rawKey = extractApiKey(request);
  if (!rawKey) {
    return {
      ok: false,
      response: jsonResponse(
        {
          ok: false,
          error: 'Unauthorized: provide an API key via Authorization: Bearer <key> or X-API-Key.',
        },
        401,
        rate
      ),
    };
  }

  if (!API_KEY_PATTERN.test(rawKey)) {
    return {
      ok: false,
      response: jsonResponse(
        { ok: false, error: 'Unauthorized: invalid API key format.' },
        401,
        rate
      ),
    };
  }

  const keyHash = await sha256Hex(rawKey);
  const record = await store.findApiKeyByHash(keyHash);
  if (!record) {
    return {
      ok: false,
      response: jsonResponse({ ok: false, error: 'Unauthorized: invalid API key.' }, 401, rate),
    };
  }

  if (record.revoked_at) {
    return {
      ok: false,
      response: jsonResponse(
        { ok: false, error: 'Unauthorized: API key has been revoked.' },
        401,
        rate
      ),
    };
  }

  if (record.expires_at && new Date(record.expires_at).getTime() <= Date.now()) {
    return {
      ok: false,
      response: jsonResponse({ ok: false, error: 'Unauthorized: API key has expired.' }, 401, rate),
    };
  }

  const scopes = Array.isArray(record.scopes) ? record.scopes : ['read', 'write'];
  if (!scopes.includes(requiredScope)) {
    return {
      ok: false,
      response: jsonResponse(
        { ok: false, error: `Forbidden: API key lacks required "${requiredScope}" scope.` },
        403,
        rate
      ),
    };
  }

  const touch = store.touchApiKeyLastUsed(record.id).catch(() => undefined);
  if (waitUntil) {
    waitUntil(touch);
  }

  return {
    ok: true,
    auth: {
      userId: record.user_id,
      keyId: record.id,
      keyName: record.name,
      scopes,
      rawApiKey: rawKey,
    },
  };
}

function resolveDefaultSpace(spaces: SpaceRecord[], requestedSpaceId?: string): SpaceRecord | null {
  if (spaces.length === 0) return null;
  if (requestedSpaceId) {
    return spaces.find((s) => s.id === requestedSpaceId) ?? null;
  }
  return spaces[0] ?? null;
}

function normalizeQuery(text: string): string {
  return text
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .trim();
}

export async function handleApiRequest(
  request: Request,
  store: GoldVaultStore,
  rate?: RateLimitDecision,
  waitUntil?: (promise: Promise<unknown>) => void
): Promise<Response> {
  const url = new URL(request.url);
  const method = request.method.toUpperCase();
  const path = url.pathname.replace(/\/+$/, '');
  const requiredScope: 'read' | 'write' = method === 'GET' ? 'read' : 'write';

  const authCheck = await authenticateRequest(request, store, rate, requiredScope, waitUntil);
  if (!authCheck.ok) {
    return authCheck.response;
  }
  const { auth } = authCheck;

  // GET /api/v1/spaces
  if (method === 'GET' && path === '/api/v1/spaces') {
    const spaces = await store.listSpaces(auth.userId);
    return jsonResponse({ ok: true, spaces }, 200, rate);
  }

  // GET /api/v1/summary
  if (method === 'GET' && path === '/api/v1/summary') {
    const parsed = SummaryQuerySchema.safeParse({
      ym: url.searchParams.get('ym') ?? undefined,
      space_id: url.searchParams.get('space_id') ?? undefined,
    });
    if (!parsed.success) {
      return jsonResponse(
        {
          ok: false,
          error: 'Invalid query parameters',
          details: parsed.error.flatten().fieldErrors,
        },
        400,
        rate
      );
    }

    const ym = parsed.data.ym ?? currentYearMonth();
    const spaces = await store.listSpaces(auth.userId);
    const space = resolveDefaultSpace(spaces, parsed.data.space_id);
    if (!space) {
      return jsonResponse({ ok: false, error: 'Space not found for this user.' }, 404, rate);
    }

    const rows = await store.listMovements(auth.userId, { spaceId: space.id, ym, limit: 500 });
    const active = rows.filter((m) => m.status !== 'cancelled');
    let income = 0;
    let expense = 0;
    let saving = 0;
    let pendingCount = 0;
    let pendingTotal = 0;
    const byCatMap = new Map<string, number>();
    const byAccount: Record<string, number> = {};

    for (const m of active) {
      if (m.type === 'income') {
        income += m.amount;
      } else if (m.type === 'saving') {
        saving += m.amount;
      } else {
        expense += m.amount;
        const cat = m.category || 'Otros';
        byCatMap.set(cat, (byCatMap.get(cat) ?? 0) + m.amount);
      }
      if (m.type !== 'income') {
        const acc = m.account || 'Sin cuenta';
        byAccount[acc] = (byAccount[acc] ?? 0) + m.amount;
        if (m.status === 'pending') {
          pendingCount += 1;
          pendingTotal += m.amount;
        }
      }
    }

    const budgets = space.budgets || {};
    const byCategory: CategoryBreakdown[] = Array.from(byCatMap.entries())
      .sort((a, b) => b[1] - a[1])
      .map(([category, spent]) => {
        const cap =
          typeof budgets[category] === 'number' && budgets[category] > 0 ? budgets[category] : null;
        return {
          category,
          spent,
          budget: cap,
          budget_pct: cap ? Math.round((spent / cap) * 100) : null,
        };
      });

    const summary: MonthlySummary = {
      ym,
      space_id: space.id,
      space_name: space.name,
      currency: 'COP',
      income,
      expense,
      saving,
      available: income - expense - saving,
      movement_count: active.length,
      pending_count: pendingCount,
      pending_total: pendingTotal,
      by_category: byCategory,
      by_account: byAccount,
    };

    return jsonResponse({ ok: true, summary }, 200, rate);
  }

  // GET /api/v1/movements
  if (method === 'GET' && path === '/api/v1/movements') {
    const parsed = ListMovementsQuerySchema.safeParse({
      ym: url.searchParams.get('ym') ?? undefined,
      space_id: url.searchParams.get('space_id') ?? undefined,
      type: url.searchParams.get('type') ?? undefined,
      status: url.searchParams.get('status') ?? undefined,
      category: url.searchParams.get('category') ?? undefined,
      account: url.searchParams.get('account') ?? undefined,
      q: url.searchParams.get('q') ?? undefined,
      limit: url.searchParams.get('limit') ?? undefined,
    });
    if (!parsed.success) {
      return jsonResponse(
        {
          ok: false,
          error: 'Invalid query parameters',
          details: parsed.error.flatten().fieldErrors,
        },
        400,
        rate
      );
    }

    const filters = parsed.data;
    let rows = await store.listMovements(auth.userId, {
      spaceId: filters.space_id,
      ym: filters.ym,
      type: filters.type,
      status: filters.status,
      limit: filters.limit,
    });

    if (filters.category) {
      const target = normalizeQuery(filters.category);
      rows = rows.filter((m) => normalizeQuery(m.category ?? '') === target);
    }
    if (filters.account) {
      const target = normalizeQuery(filters.account);
      rows = rows.filter((m) => normalizeQuery(m.account ?? '') === target);
    }
    if (filters.q) {
      const needle = normalizeQuery(filters.q);
      rows = rows.filter((m) =>
        normalizeQuery(
          `${m.desc ?? ''} ${m.category ?? ''} ${m.account ?? ''} ${m.source ?? ''}`
        ).includes(needle)
      );
    }

    return jsonResponse({ ok: true, count: rows.length, movements: rows }, 200, rate);
  }

  // POST /api/v1/movements
  if (method === 'POST' && path === '/api/v1/movements') {
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = CreateMovementSchema.safeParse(bodyResult.data);
    if (!parsed.success) {
      return jsonResponse(
        { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
        400,
        rate
      );
    }

    const input = parsed.data;
    const spaces = await store.listSpaces(auth.userId);
    const space = resolveDefaultSpace(spaces, input.space_id);
    if (!space) {
      return jsonResponse({ ok: false, error: 'Space not found for this user.' }, 404, rate);
    }

    const record: MovementRecord = {
      id: generateSecureId('mv'),
      user_id: auth.userId,
      space_id: space.id,
      date: input.date ?? currentIsoDate(),
      type: input.type,
      desc: input.desc ?? null,
      amount: input.amount,
      category: input.type === 'expense' ? (input.category ?? 'Otros') : null,
      account: input.account ?? space.accounts[0] ?? 'Efectivo',
      status: input.type === 'income' ? 'paid' : input.status,
      goal_id: input.type === 'saving' ? (input.goal_id ?? null) : null,
      source: input.type === 'income' ? (input.source ?? space.sources[0] ?? 'Ingreso') : null,
      orig_currency: input.orig_currency ?? null,
      orig_amount: input.orig_amount ?? null,
      fx_rate: input.fx_rate ?? null,
    };

    const created = await store.createMovement(record);
    return jsonResponse({ ok: true, movement: created }, 201, rate);
  }

  // PATCH / DELETE /api/v1/movements/:id
  const movementMatch = /^\/api\/v1\/movements\/([^/]+)$/.exec(path);
  if (movementMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(movementMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid movement identifier.' }, 400, rate);
    }
    const movementId = idCheck.data;

    if (method === 'PATCH') {
      const bodyResult = await readBoundedJsonBody(request);
      if (!bodyResult.ok) {
        return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
      }
      const parsed = UpdateMovementSchema.safeParse(bodyResult.data);
      if (!parsed.success) {
        return jsonResponse(
          { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
          400,
          rate
        );
      }
      const updated = await store.updateMovement(auth.userId, movementId, parsed.data);
      if (!updated) {
        return jsonResponse({ ok: false, error: 'Movement not found.' }, 404, rate);
      }
      return jsonResponse({ ok: true, movement: updated }, 200, rate);
    }

    if (method === 'DELETE') {
      const deleted = await store.deleteMovement(auth.userId, movementId);
      if (!deleted) {
        return jsonResponse({ ok: false, error: 'Movement not found.' }, 404, rate);
      }
      return jsonResponse({ ok: true, deleted_id: movementId }, 200, rate);
    }
  }

  // GET /api/v1/goals
  if (method === 'GET' && path === '/api/v1/goals') {
    const rawSpace = url.searchParams.get('space_id');
    let spaceId: string | undefined;
    if (rawSpace) {
      const check = SafeIdSchema.safeParse(rawSpace);
      if (!check.success) {
        return jsonResponse({ ok: false, error: 'Invalid space_id parameter.' }, 400, rate);
      }
      spaceId = check.data;
    }

    const goals = await store.listGoals(auth.userId, spaceId);
    const savingMovs = await store.listMovements(auth.userId, {
      spaceId,
      type: 'saving',
      limit: 500,
    });
    const savedByGoal = new Map<string, number>();
    for (const m of savingMovs) {
      if (m.status !== 'cancelled' && m.goal_id) {
        savedByGoal.set(m.goal_id, (savedByGoal.get(m.goal_id) ?? 0) + m.amount);
      }
    }

    const enriched: GoalWithProgress[] = goals.map((g) => {
      const saved = savedByGoal.get(g.id) ?? 0;
      const pct = g.target > 0 ? Math.min(100, Math.round((saved / g.target) * 100)) : 0;
      return { ...g, saved, progress_pct: pct };
    });

    return jsonResponse({ ok: true, goals: enriched }, 200, rate);
  }

  // POST /api/v1/goals
  if (method === 'POST' && path === '/api/v1/goals') {
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = CreateGoalSchema.safeParse(bodyResult.data);
    if (!parsed.success) {
      return jsonResponse(
        { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
        400,
        rate
      );
    }

    const spaces = await store.listSpaces(auth.userId);
    const space = resolveDefaultSpace(spaces, parsed.data.space_id);
    if (!space) {
      return jsonResponse({ ok: false, error: 'Space not found for this user.' }, 404, rate);
    }

    const goal: GoalRecord = {
      id: generateSecureId('goal'),
      user_id: auth.userId,
      space_id: space.id,
      name: parsed.data.name,
      target: parsed.data.target,
      achieved_at: null,
    };

    const created = await store.createGoal(goal);
    return jsonResponse({ ok: true, goal: created }, 201, rate);
  }

  // DELETE /api/v1/goals/:id
  const goalMatch = /^\/api\/v1\/goals\/([^/]+)$/.exec(path);
  if (method === 'DELETE' && goalMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(goalMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid goal identifier.' }, 400, rate);
    }
    const deleted = await store.deleteGoal(auth.userId, idCheck.data);
    if (!deleted) {
      return jsonResponse({ ok: false, error: 'Goal not found.' }, 404, rate);
    }
    return jsonResponse({ ok: true, deleted_id: idCheck.data }, 200, rate);
  }

  return jsonResponse({ ok: false, error: 'API endpoint not found.' }, 404, rate);
}
