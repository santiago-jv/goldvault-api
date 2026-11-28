import { handleApiRequest } from './api/router.js';
import { type GoldVaultStore, SupabaseStore } from './data/supabase-store.js';
import { handleMcpRequest, MCP_TOOL_NAMES } from './mcp/server.js';
import {
  buildCorsPreflightResponse,
  checkRateLimit,
  extractClientIp,
  jsonResponse,
  resolveConfig,
  withStandardHeaders,
} from './security/guardrails.js';
import type { Env } from './types.js';
import { renderDocsHtml } from './ui/docs-page.js';

export function createWorkerHandler(storeOverride?: GoldVaultStore) {
  return {
    async fetch(
      request: Request,
      env: Env = {},
      ctx?: { waitUntil?: (promise: Promise<unknown>) => void }
    ): Promise<Response> {
      const method = request.method.toUpperCase();
      if (method === 'OPTIONS') {
        return buildCorsPreflightResponse();
      }

      const config = resolveConfig(env, request);
      const clientIp = extractClientIp(request);
      const rate = checkRateLimit(`ip:${clientIp}`, config.rateLimitMax);
      if (!rate.allowed) {
        return jsonResponse(
          {
            ok: false,
            error: `Rate limit exceeded. Retry in ${rate.resetSeconds}s.`,
          },
          429,
          rate,
          { 'Retry-After': String(rate.resetSeconds) }
        );
      }

      const url = new URL(request.url);
      const path = url.pathname.replace(/\/+$/, '') || '/';

      // Public documentation & gateway pages
      if (method === 'GET' && (path === '/' || path === '/docs')) {
        const html = renderDocsHtml({
          origin: config.origin,
          appUrl: config.appUrl,
          version: config.version,
        });
        return withStandardHeaders(
          new Response(html, {
            status: 200,
            headers: {
              'Content-Type': 'text/html; charset=utf-8',
              'Cache-Control': 'public, max-age=300',
            },
          }),
          rate
        );
      }

      // Public health endpoint (no sensitive info)
      if (method === 'GET' && (path === '/health' || path === '/status')) {
        return jsonResponse(
          {
            ok: true,
            status: 'operational',
            server: config.serverName,
            version: config.version,
            auth: 'api-key',
            endpoints: {
              docs: `${config.origin}/docs`,
              api: `${config.origin}/api/v1`,
              mcp: `${config.origin}/mcp`,
            },
            mcp_tools: MCP_TOOL_NAMES,
          },
          200,
          rate,
          { 'Cache-Control': 'public, max-age=30' }
        );
      }

      // Resolve storage backend for authenticated API & MCP routes
      let store = storeOverride;
      if (!store) {
        if (!env.SUPABASE_SERVICE_ROLE_KEY) {
          console.error('[goldvault-api] Missing SUPABASE_SERVICE_ROLE_KEY secret');
          return jsonResponse(
            { ok: false, error: 'Server configuration error: backend credentials not configured.' },
            503,
            rate
          );
        }
        store = new SupabaseStore(config.supabaseUrl, env.SUPABASE_SERVICE_ROLE_KEY);
      }

      const waitUntil = ctx?.waitUntil ? (p: Promise<unknown>) => ctx.waitUntil!(p) : undefined;

      try {
        if (path === '/mcp') {
          return await handleMcpRequest(request, store, config.version, rate, waitUntil);
        }

        if (path.startsWith('/api/v1/')) {
          return await handleApiRequest(request, store, rate, waitUntil);
        }

        return jsonResponse(
          {
            ok: false,
            error: 'Not Found',
            documentation: `${config.origin}/docs`,
            mcp_endpoint: `${config.origin}/mcp`,
          },
          404,
          rate
        );
      } catch (err) {
        console.error('[goldvault-api] Unhandled worker error:', err);
        return jsonResponse({ ok: false, error: 'Internal server error.' }, 500, rate);
      }
    },
  };
}

const worker = createWorkerHandler();
export default worker;
