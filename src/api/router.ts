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
  CreateApiKeySchema,
  CreateCreditCardSchema,
  CreateGoalSchema,
  CreateMovementSchema,
  currentIsoDate,
  currentYearMonth,
  ListMovementsQuerySchema,
  SafeIdSchema,
  SummaryQuerySchema,
  UpdateMovementSchema,
  UpsertGoalSchema,
  UpsertMovementSchema,
  UpsertProfileSchema,
  UpsertSpaceSchema,
} from '../validation/schemas.js';

export interface AuthResult {
  ok: true;
  auth: AuthContext;
}

export interface AuthFailure {
  ok: false;
  response: Response;
}

function generateRawApiKey(): string {
  const alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-';
  const bytes = new Uint8Array(40);
  crypto.getRandomValues(bytes);
  let token = '';
  for (const b of bytes) {
    token += alphabet[b % alphabet.length];
  }
  return `gv_live_${token}`;
}

/**
 * Authenticates incoming requests using either:
 * 1) A per-user API key (`gv_live_...`) for AI agents / MCP / REST scripts, OR
 * 2) A Supabase Google OAuth session JWT (`eyJ...`) for the GoldVault client app.
 */
export async function authenticateRequest(
  request: Request,
  store: GoldVaultStore,
  rate?: RateLimitDecision,
  options: { requiredScope?: 'read' | 'write'; allowJwt?: boolean; requireJwt?: boolean } = {},
  waitUntil?: (promise: Promise<unknown>) => void
): Promise<AuthResult | AuthFailure> {
  const { requiredScope = 'read', allowJwt = true, requireJwt = false } = options;
  const rawToken = extractApiKey(request);
  if (!rawToken) {
    return {
      ok: false,
      response: jsonResponse(
        {
          ok: false,
          error:
            'Unauthorized: provide a Bearer token (API key or Supabase session JWT) or X-API-Key header.',
        },
        401,
        rate
      ),
    };
  }

  // Path A: Per-user API Key (`gv_live_...`)
  if (rawToken.startsWith('gv_live_')) {
    if (requireJwt) {
      return {
        ok: false,
        response: jsonResponse(
          {
            ok: false,
            error: 'Forbidden: API key management requires an authenticated user session.',
          },
          403,
          rate
        ),
      };
    }

    if (!API_KEY_PATTERN.test(rawToken)) {
      return {
        ok: false,
        response: jsonResponse(
          { ok: false, error: 'Unauthorized: invalid API key format.' },
          401,
          rate
        ),
      };
    }

    const keyHash = await sha256Hex(rawToken);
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
        response: jsonResponse(
          { ok: false, error: 'Unauthorized: API key has expired.' },
          401,
          rate
        ),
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
        authMethod: 'api-key',
        keyId: record.id,
        keyName: record.name,
        scopes,
        rawToken,
      },
    };
  }

  // Path B: Supabase Google OAuth Session JWT (used by GoldVault client app)
  const looksLikeJwt = /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(rawToken);
  if (allowJwt && looksLikeJwt) {
    const verified = await store.verifySupabaseJwt(rawToken);
    if (!verified) {
      return {
        ok: false,
        response: jsonResponse(
          { ok: false, error: 'Unauthorized: invalid or expired user session.' },
          401,
          rate
        ),
      };
    }
    return {
      ok: true,
      auth: {
        userId: verified.userId,
        authMethod: 'jwt',
        scopes: ['read', 'write'],
        rawToken,
      },
    };
  }

  return {
    ok: false,
    response: jsonResponse(
      { ok: false, error: 'Unauthorized: invalid API key or session token format.' },
      401,
      rate
    ),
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

const DEFAULT_USD_COP_RATE = 4200;

async function fetchLiveUsdToCopRate(): Promise<number> {
  try {
    const res = await fetch('https://open.er-api.com/v6/latest/USD');
    if (res.ok) {
      const json = (await res.json()) as { rates?: { COP?: number } };
      const cop = json.rates?.COP;
      if (typeof cop === 'number' && Number.isFinite(cop) && cop > 0) {
        return cop;
      }
    }
  } catch {
    // Fallback to default rate if FX provider is unreachable
  }
  return DEFAULT_USD_COP_RATE;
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
  const isApiKeyAdminRoute = path === '/api/v1/api-keys' || path.startsWith('/api/v1/api-keys/');

  const authCheck = await authenticateRequest(
    request,
    store,
    rate,
    { requiredScope, allowJwt: true, requireJwt: isApiKeyAdminRoute },
    waitUntil
  );
  if (!authCheck.ok) {
    return authCheck.response;
  }
  const { auth } = authCheck;

  // ── Client App Bootstrap & Profile Routes ───────────────────────────────────

  if (method === 'GET' && path === '/api/v1/bootstrap') {
    const [spaces, goals, movements, profile] = await Promise.all([
      store.listSpaces(auth.userId),
      store.listGoals(auth.userId),
      store.listMovements(auth.userId, { limit: 2000 }),
      store.getProfile(auth.userId),
    ]);
    return jsonResponse({ ok: true, spaces, goals, movements, profile }, 200, rate);
  }

  if (method === 'PUT' && path === '/api/v1/profile') {
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = UpsertProfileSchema.safeParse(bodyResult.data);
    if (!parsed.success) {
      return jsonResponse(
        { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
        400,
        rate
      );
    }
    const profile = await store.upsertProfile({
      user_id: auth.userId,
      display_name: parsed.data.display_name ?? null,
      avatar: parsed.data.avatar ?? null,
    });
    return jsonResponse({ ok: true, profile }, 200, rate);
  }

  // ── Per-User API Keys Management (JWT-only) ─────────────────────────────────

  if (method === 'GET' && path === '/api/v1/api-keys') {
    const keys = await store.listApiKeys(auth.userId);
    return jsonResponse({ ok: true, api_keys: keys }, 200, rate);
  }

  if (method === 'POST' && path === '/api/v1/api-keys') {
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = CreateApiKeySchema.safeParse(bodyResult.data);
    if (!parsed.success) {
      return jsonResponse(
        { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
        400,
        rate
      );
    }
    const rawKey = generateRawApiKey();
    const keyHash = await sha256Hex(rawKey);
    const keyPrefix = rawKey.slice(0, 16);
    const expiresAt =
      parsed.data.expires_in_days && parsed.data.expires_in_days > 0
        ? new Date(Date.now() + parsed.data.expires_in_days * 86_400_000).toISOString()
        : null;

    const created = await store.insertApiKey({
      user_id: auth.userId,
      name: parsed.data.name,
      key_prefix: keyPrefix,
      key_hash: keyHash,
      scopes: parsed.data.scopes,
      expires_at: expiresAt,
      revoked_at: null,
    });
    return jsonResponse({ ok: true, api_key: created, secret: rawKey }, 201, rate);
  }

  const rotateKeyMatch = /^\/api\/v1\/api-keys\/([^/]+)\/rotate$/.exec(path);
  if (method === 'POST' && rotateKeyMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(rotateKeyMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid API key identifier.' }, 400, rate);
    }
    const rawKey = generateRawApiKey();
    const keyHash = await sha256Hex(rawKey);
    const keyPrefix = rawKey.slice(0, 16);
    const rotated = await store.rotateApiKey(auth.userId, idCheck.data, keyPrefix, keyHash);
    if (!rotated) {
      return jsonResponse({ ok: false, error: 'API key not found.' }, 404, rate);
    }
    return jsonResponse({ ok: true, api_key: rotated, secret: rawKey }, 200, rate);
  }

  const revokeKeyMatch = /^\/api\/v1\/api-keys\/([^/]+)\/revoke$/.exec(path);
  if (method === 'POST' && revokeKeyMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(revokeKeyMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid API key identifier.' }, 400, rate);
    }
    const revoked = await store.revokeApiKey(auth.userId, idCheck.data);
    if (!revoked) {
      return jsonResponse({ ok: false, error: 'API key not found.' }, 404, rate);
    }
    return jsonResponse({ ok: true, revoked_id: idCheck.data }, 200, rate);
  }

  const delKeyMatch = /^\/api\/v1\/api-keys\/([^/]+)$/.exec(path);
  if (method === 'DELETE' && delKeyMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(delKeyMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid API key identifier.' }, 400, rate);
    }
    const deleted = await store.deleteApiKey(auth.userId, idCheck.data);
    if (!deleted) {
      return jsonResponse({ ok: false, error: 'API key not found.' }, 404, rate);
    }
    return jsonResponse({ ok: true, deleted_id: idCheck.data }, 200, rate);
  }

  // ── Spaces Routes ───────────────────────────────────────────────────────────

  if (method === 'GET' && path === '/api/v1/spaces') {
    const spaces = await store.listSpaces(auth.userId);
    return jsonResponse({ ok: true, spaces }, 200, rate);
  }

  const spaceMatch = /^\/api\/v1\/spaces\/([^/]+)$/.exec(path);
  if (method === 'PUT' && spaceMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(spaceMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid space identifier.' }, 400, rate);
    }
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = UpsertSpaceSchema.safeParse(bodyResult.data);
    if (!parsed.success) {
      return jsonResponse(
        { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
        400,
        rate
      );
    }
    const saved = await store.upsertSpace({
      id: idCheck.data,
      user_id: auth.userId,
      ...parsed.data,
    });
    return jsonResponse({ ok: true, space: saved }, 200, rate);
  }

  // ── Credit Cards Routes ─────────────────────────────────────────────────────

  if (method === 'POST' && path === '/api/v1/credit-cards') {
    const bodyResult = await readBoundedJsonBody(request);
    if (!bodyResult.ok) {
      return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
    }
    const parsed = CreateCreditCardSchema.safeParse(bodyResult.data);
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
    const existing = Array.isArray(space.credit_cards) ? [...space.credit_cards] : [];
    const cardName = parsed.data.name.trim();
    const alreadyExists = existing.some((c) => normalizeQuery(c) === normalizeQuery(cardName));
    if (!alreadyExists) {
      existing.push(cardName);
      await store.upsertSpace({ ...space, credit_cards: existing });
    }
    return jsonResponse(
      { ok: true, space_id: space.id, credit_cards: existing },
      alreadyExists ? 200 : 201,
      rate
    );
  }

  const delCardMatch = /^\/api\/v1\/credit-cards\/([^/]+)$/.exec(path);
  if (method === 'DELETE' && delCardMatch?.[1]) {
    const cardName = decodeURIComponent(delCardMatch[1]).trim();
    if (!cardName || cardName.length > 80) {
      return jsonResponse({ ok: false, error: 'Invalid credit card name.' }, 400, rate);
    }
    const rawSpace = url.searchParams.get('space_id');
    let spaceId: string | undefined;
    if (rawSpace) {
      const check = SafeIdSchema.safeParse(rawSpace);
      if (!check.success) {
        return jsonResponse({ ok: false, error: 'Invalid space_id parameter.' }, 400, rate);
      }
      spaceId = check.data;
    }
    const spaces = await store.listSpaces(auth.userId);
    const space = resolveDefaultSpace(spaces, spaceId);
    if (!space) {
      return jsonResponse({ ok: false, error: 'Space not found for this user.' }, 404, rate);
    }
    const existing = Array.isArray(space.credit_cards) ? space.credit_cards : [];
    const target = normalizeQuery(cardName);
    const remaining = existing.filter((c) => normalizeQuery(c) !== target);
    if (remaining.length === existing.length) {
      return jsonResponse({ ok: false, error: 'Credit card not found.' }, 404, rate);
    }
    await store.upsertSpace({ ...space, credit_cards: remaining });
    return jsonResponse({ ok: true, space_id: space.id, credit_cards: remaining }, 200, rate);
  }

  // ── Summary Route ───────────────────────────────────────────────────────────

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
    const byCreditCard: Record<string, number> = {};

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
        if (m.payment_method === 'credit_card') {
          const card = m.account || 'Tarjeta de crédito';
          byCreditCard[card] = (byCreditCard[card] ?? 0) + m.amount;
        } else {
          const acc = m.account || 'Sin cuenta';
          byAccount[acc] = (byAccount[acc] ?? 0) + m.amount;
        }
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
      by_credit_card: byCreditCard,
    };

    return jsonResponse({ ok: true, summary }, 200, rate);
  }

  // ── Movements Routes ────────────────────────────────────────────────────────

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

    const isUsd = input.currency === 'USD';
    const resolvedFxRate = isUsd
      ? (input.fx_rate ?? (await fetchLiveUsdToCopRate()))
      : input.fx_rate;
    const amountCop = isUsd
      ? Math.round(input.amount * (resolvedFxRate ?? DEFAULT_USD_COP_RATE))
      : Math.round(input.amount);

    const hasCardShorthand = Boolean(input.credit_card && input.credit_card.trim().length > 0);
    const resolvedPaymentMethod: 'account' | 'credit_card' =
      input.type === 'income' ? 'account' : hasCardShorthand ? 'credit_card' : input.payment_method;
    const resolvedAccount =
      resolvedPaymentMethod === 'credit_card'
        ? input.credit_card?.trim() ||
          input.account?.trim() ||
          space.credit_cards?.[0] ||
          'Tarjeta de crédito'
        : input.account?.trim() || space.accounts[0] || 'Efectivo';

    if (resolvedPaymentMethod === 'credit_card') {
      const existingCards = Array.isArray(space.credit_cards) ? [...space.credit_cards] : [];
      if (!existingCards.some((c) => normalizeQuery(c) === normalizeQuery(resolvedAccount))) {
        existingCards.push(resolvedAccount);
        await store.upsertSpace({ ...space, credit_cards: existingCards });
      }
    }

    const record: MovementRecord = {
      id: generateSecureId('mv'),
      user_id: auth.userId,
      space_id: space.id,
      date: input.date ?? currentIsoDate(),
      type: input.type,
      desc: input.desc ?? null,
      amount: amountCop,
      category: input.type === 'expense' ? (input.category ?? 'Otros') : null,
      account: resolvedAccount,
      payment_method: resolvedPaymentMethod,
      status: input.type === 'income' ? 'paid' : input.status,
      goal_id: input.type === 'saving' ? (input.goal_id ?? null) : null,
      source: input.type === 'income' ? (input.source ?? space.sources[0] ?? 'Ingreso') : null,
      orig_currency: isUsd ? 'USD' : (input.orig_currency ?? null),
      orig_amount: isUsd ? input.amount : (input.orig_amount ?? null),
      fx_rate: isUsd ? (resolvedFxRate ?? DEFAULT_USD_COP_RATE) : (input.fx_rate ?? null),
    };

    const created = await store.createMovement(record);
    return jsonResponse({ ok: true, movement: created }, 201, rate);
  }

  const movementMatch = /^\/api\/v1\/movements\/([^/]+)$/.exec(path);
  if (movementMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(movementMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid movement identifier.' }, 400, rate);
    }
    const movementId = idCheck.data;

    if (method === 'PUT') {
      const bodyResult = await readBoundedJsonBody(request);
      if (!bodyResult.ok) {
        return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
      }
      const parsed = UpsertMovementSchema.safeParse(bodyResult.data);
      if (!parsed.success) {
        return jsonResponse(
          { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
          400,
          rate
        );
      }
      const d = parsed.data;
      const saved = await store.upsertMovement({
        id: movementId,
        user_id: auth.userId,
        space_id: d.space_id,
        date: d.date,
        type: d.type,
        desc: d.desc ?? null,
        amount: d.amount,
        category: d.category ?? null,
        account: d.account ?? null,
        payment_method: d.payment_method ?? 'account',
        status: d.status,
        goal_id: d.goal_id ?? null,
        source: d.source ?? null,
        orig_currency: d.orig_currency ?? null,
        orig_amount: d.orig_amount ?? null,
        fx_rate: d.fx_rate ?? null,
        auto_bank: d.auto_bank ?? null,
        auto_raw: d.auto_raw ?? null,
        auto_reviewed: d.auto_reviewed ?? true,
      });
      return jsonResponse({ ok: true, movement: saved }, 200, rate);
    }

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

  // ── Goals Routes ────────────────────────────────────────────────────────────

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

  const goalMatch = /^\/api\/v1\/goals\/([^/]+)$/.exec(path);
  if (goalMatch?.[1]) {
    const idCheck = SafeIdSchema.safeParse(decodeURIComponent(goalMatch[1]));
    if (!idCheck.success) {
      return jsonResponse({ ok: false, error: 'Invalid goal identifier.' }, 400, rate);
    }

    if (method === 'PUT') {
      const bodyResult = await readBoundedJsonBody(request);
      if (!bodyResult.ok) {
        return jsonResponse({ ok: false, error: bodyResult.error }, bodyResult.status, rate);
      }
      const parsed = UpsertGoalSchema.safeParse(bodyResult.data);
      if (!parsed.success) {
        return jsonResponse(
          { ok: false, error: 'Validation failed', details: parsed.error.flatten().fieldErrors },
          400,
          rate
        );
      }
      const saved = await store.upsertGoal({
        id: idCheck.data,
        user_id: auth.userId,
        space_id: parsed.data.space_id,
        name: parsed.data.name,
        target: parsed.data.target,
        achieved_at: parsed.data.achieved_at ?? null,
      });
      return jsonResponse({ ok: true, goal: saved }, 200, rate);
    }

    if (method === 'DELETE') {
      const deleted = await store.deleteGoal(auth.userId, idCheck.data);
      if (!deleted) {
        return jsonResponse({ ok: false, error: 'Goal not found.' }, 404, rate);
      }
      return jsonResponse({ ok: true, deleted_id: idCheck.data }, 200, rate);
    }
  }

  return jsonResponse({ ok: false, error: 'API endpoint not found.' }, 404, rate);
}
