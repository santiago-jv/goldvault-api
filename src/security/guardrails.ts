import type { Env } from '../types.js';

export const MAX_REQUEST_BODY_BYTES = 32 * 1024; // 32 KB strict ceiling
export const DEFAULT_RATE_LIMIT_PER_MINUTE = 60;
export const API_KEY_PATTERN = /^gv_live_[A-Za-z0-9_-]{32,128}$/;

export interface ResolvedConfig {
  serverName: string;
  version: string;
  supabaseUrl: string;
  appUrl: string;
  rateLimitMax: number;
  origin: string;
}

export function resolveConfig(env: Env, request?: Request): ResolvedConfig {
  const parsedLimit = Number.parseInt(env.RATE_LIMIT_PER_MINUTE || '', 10);
  const rateLimitMax =
    Number.isFinite(parsedLimit) && parsedLimit > 0 ? parsedLimit : DEFAULT_RATE_LIMIT_PER_MINUTE;
  const origin = request ? new URL(request.url).origin : 'https://goldvault-api.workers.dev';
  return {
    serverName: env.SERVER_NAME || 'goldvault-api',
    version: env.SERVER_VERSION || '1.0.0',
    supabaseUrl: (env.SUPABASE_URL || 'https://spjvxvmhosptezmteypm.supabase.co').replace(
      /\/+$/,
      ''
    ),
    appUrl: (env.APP_URL || 'https://goldvault-app.vercel.app').replace(/\/+$/, ''),
    rateLimitMax,
    origin,
  };
}

/**
 * Computes lowercase SHA-256 hex digest via Web Crypto (available on Cloudflare Workers & Node 22).
 */
export async function sha256Hex(value: string): Promise<string> {
  const bytes = new TextEncoder().encode(value);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

/**
 * Constant-time string comparison to avoid timing side-channels when comparing hashes.
 */
export function constantTimeEqual(a: string, b: string): boolean {
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < ab.length; i += 1) {
    diff |= (ab[i] ?? 0) ^ (bb[i] ?? 0);
  }
  return diff === 0;
}

/**
 * Extracts API key strictly from Authorization: Bearer or X-API-Key headers.
 * Query-string API keys are intentionally rejected to prevent leakage in proxy/access logs.
 */
export function extractApiKey(request: Request): string | null {
  const authHeader = request.headers.get('Authorization')?.trim();
  if (authHeader) {
    const match = /^Bearer\s+(\S+)$/i.exec(authHeader);
    if (match?.[1]) {
      return match[1].trim();
    }
  }
  const xApiKey = request.headers.get('X-API-Key')?.trim();
  if (xApiKey) {
    return xApiKey;
  }
  return null;
}

export function extractClientIp(request: Request): string {
  return (
    request.headers.get('CF-Connecting-IP') ||
    request.headers.get('X-Forwarded-For')?.split(',')[0]?.trim() ||
    'local-client'
  );
}

interface RateBucket {
  count: number;
  resetAt: number;
}

const buckets = new Map<string, RateBucket>();
const WINDOW_MS = 60_000;
const MAX_TRACKED_KEYS = 5_000;

export interface RateLimitDecision {
  allowed: boolean;
  limit: number;
  remaining: number;
  resetSeconds: number;
}

export function checkRateLimit(
  bucketKey: string,
  limitPerMinute = DEFAULT_RATE_LIMIT_PER_MINUTE,
  now = Date.now()
): RateLimitDecision {
  if (buckets.size > MAX_TRACKED_KEYS) {
    for (const [key, b] of buckets.entries()) {
      if (b.resetAt <= now) {
        buckets.delete(key);
      }
    }
    while (buckets.size > MAX_TRACKED_KEYS) {
      const oldest = buckets.keys().next().value;
      if (!oldest) break;
      buckets.delete(oldest);
    }
  }

  const existing = buckets.get(bucketKey);
  if (!existing || existing.resetAt <= now) {
    buckets.set(bucketKey, { count: 1, resetAt: now + WINDOW_MS });
    return {
      allowed: true,
      limit: limitPerMinute,
      remaining: Math.max(0, limitPerMinute - 1),
      resetSeconds: Math.ceil(WINDOW_MS / 1000),
    };
  }

  existing.count += 1;
  const resetSeconds = Math.max(1, Math.ceil((existing.resetAt - now) / 1000));
  if (existing.count > limitPerMinute) {
    return { allowed: false, limit: limitPerMinute, remaining: 0, resetSeconds };
  }

  return {
    allowed: true,
    limit: limitPerMinute,
    remaining: Math.max(0, limitPerMinute - existing.count),
    resetSeconds,
  };
}

export function resetRateLimiterForTests(): void {
  buckets.clear();
}

export const CORS_HEADERS: Record<string, string> = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS',
  'Access-Control-Allow-Headers':
    'Content-Type, Accept, Authorization, X-API-Key, mcp-session-id, MCP-Protocol-Version',
  'Access-Control-Expose-Headers':
    'mcp-session-id, MCP-Protocol-Version, X-RateLimit-Limit, X-RateLimit-Remaining',
  'Access-Control-Max-Age': '86400',
};

export const SECURITY_HEADERS: Record<string, string> = {
  'X-Content-Type-Options': 'nosniff',
  'X-Frame-Options': 'DENY',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
  'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
  'Content-Security-Policy':
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
};

export function buildCorsPreflightResponse(): Response {
  return new Response(null, {
    status: 204,
    headers: { ...CORS_HEADERS, ...SECURITY_HEADERS },
  });
}

export function withStandardHeaders(response: Response, rate?: RateLimitDecision): Response {
  const headers = new Headers(response.headers);
  for (const [k, v] of Object.entries(CORS_HEADERS)) {
    headers.set(k, v);
  }
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
    if (!headers.has(k)) {
      headers.set(k, v);
    }
  }
  if (rate) {
    headers.set('X-RateLimit-Limit', String(rate.limit));
    headers.set('X-RateLimit-Remaining', String(rate.remaining));
  }
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

export function jsonResponse(
  payload: unknown,
  status = 200,
  rate?: RateLimitDecision,
  extraHeaders?: Record<string, string>
): Response {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    ...extraHeaders,
  };
  return withStandardHeaders(new Response(JSON.stringify(payload), { status, headers }), rate);
}

/**
 * Safely reads and parses a JSON request body while enforcing MAX_REQUEST_BODY_BYTES.
 */
export async function readBoundedJsonBody(
  request: Request
): Promise<{ ok: true; data: unknown } | { ok: false; status: number; error: string }> {
  const declaredLen = request.headers.get('Content-Length');
  if (declaredLen) {
    const bytes = Number.parseInt(declaredLen, 10);
    if (Number.isFinite(bytes) && bytes > MAX_REQUEST_BODY_BYTES) {
      return {
        ok: false,
        status: 413,
        error: `Request body exceeds the ${MAX_REQUEST_BODY_BYTES}-byte limit.`,
      };
    }
  }

  const raw = await request.text();
  if (new TextEncoder().encode(raw).byteLength > MAX_REQUEST_BODY_BYTES) {
    return {
      ok: false,
      status: 413,
      error: `Request body exceeds the ${MAX_REQUEST_BODY_BYTES}-byte limit.`,
    };
  }

  if (!raw.trim()) {
    return { ok: false, status: 400, error: 'Request body must be valid JSON.' };
  }

  try {
    return { ok: true, data: JSON.parse(raw) };
  } catch {
    return { ok: false, status: 400, error: 'Malformed JSON in request body.' };
  }
}

export function generateSecureId(prefix: string): string {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  const hex = Array.from(bytes)
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
  return `${prefix}_${Date.now()}_${hex}`;
}
