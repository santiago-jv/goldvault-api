import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js';
import { z } from 'zod';
import { authenticateRequest, handleApiRequest } from '../api/router.js';
import type { GoldVaultStore } from '../data/supabase-store.js';
import {
  MAX_REQUEST_BODY_BYTES,
  type RateLimitDecision,
  withStandardHeaders,
} from '../security/guardrails.js';
import {
  CurrencySchema,
  IsoDateSchema,
  MovementStatusSchema,
  MovementTypeSchema,
  PaymentMethodSchema,
  SafeIdSchema,
  YearMonthSchema,
} from '../validation/schemas.js';

export const MCP_TOOL_NAMES = [
  'get_spaces',
  'get_monthly_summary',
  'list_movements',
  'create_movement',
  'update_movement',
  'delete_movement',
  'create_credit_card',
  'list_goals',
  'create_goal',
  'delete_goal',
] as const;

type InternalApiCaller = (
  method: 'GET' | 'POST' | 'PATCH' | 'DELETE',
  path: string,
  body?: unknown
) => Promise<{ status: number; data: unknown }>;

function formatToolResult(res: { status: number; data: unknown }) {
  const isError = res.status >= 400;
  return {
    isError,
    content: [
      {
        type: 'text' as const,
        text: JSON.stringify(res.data, null, 2),
      },
    ],
  };
}

/**
 * Creates a stateless per-request GoldVault MCP server bound to the authenticated user's API key.
 * Every MCP tool delegates directly to the internal GoldVault REST API v1 router so both
 * surfaces share identical validation, authorization, and tenant isolation guarantees.
 */
export function createGoldVaultMcpServer(version: string, callApi: InternalApiCaller): McpServer {
  const server = new McpServer({
    name: 'goldvault-mcp',
    version,
  });

  server.registerTool(
    'get_spaces',
    {
      title: 'List GoldVault Spaces',
      description:
        'Returns the user financial spaces, available categories, bank accounts, credit cards, income sources, and monthly category budgets.',
      inputSchema: {},
    },
    async () => formatToolResult(await callApi('GET', '/api/v1/spaces'))
  );

  server.registerTool(
    'get_monthly_summary',
    {
      title: 'Get Monthly Financial Summary',
      description:
        'Returns total income, expenses, savings, available balance, pending totals, category breakdown with budget percentages, spending per bank account (by_account), and spending per credit card (by_credit_card) for a given month (YYYY-MM).',
      inputSchema: {
        ym: YearMonthSchema.optional().describe(
          'Month in YYYY-MM format (defaults to current month)'
        ),
        space_id: SafeIdSchema.optional().describe('Optional space ID (defaults to primary space)'),
      },
    },
    async ({ ym, space_id }) => {
      const q = new URLSearchParams();
      if (ym) q.set('ym', ym);
      if (space_id) q.set('space_id', space_id);
      const suffix = q.toString() ? `?${q.toString()}` : '';
      return formatToolResult(await callApi('GET', `/api/v1/summary${suffix}`));
    }
  );

  server.registerTool(
    'list_movements',
    {
      title: 'List Movements',
      description:
        'Lists expenses, incomes, and savings movements filtered by month, type, status, category, account, or search text.',
      inputSchema: {
        ym: YearMonthSchema.optional().describe('Filter by month (YYYY-MM)'),
        space_id: SafeIdSchema.optional().describe('Optional space ID'),
        type: MovementTypeSchema.optional().describe('expense | income | saving'),
        status: MovementStatusSchema.optional().describe('paid | pending | cancelled'),
        category: z.string().trim().max(80).optional().describe('Category name filter'),
        account: z
          .string()
          .trim()
          .max(80)
          .optional()
          .describe('Account name filter (e.g. Nequi, Nu)'),
        q: z.string().trim().max(100).optional().describe('Free-text search query'),
        limit: z
          .number()
          .int()
          .min(1)
          .max(200)
          .optional()
          .describe('Max records to return (default 50)'),
      },
    },
    async (args) => {
      const q = new URLSearchParams();
      if (args.ym) q.set('ym', args.ym);
      if (args.space_id) q.set('space_id', args.space_id);
      if (args.type) q.set('type', args.type);
      if (args.status) q.set('status', args.status);
      if (args.category) q.set('category', args.category);
      if (args.account) q.set('account', args.account);
      if (args.q) q.set('q', args.q);
      if (args.limit) q.set('limit', String(args.limit));
      const suffix = q.toString() ? `?${q.toString()}` : '';
      return formatToolResult(await callApi('GET', `/api/v1/movements${suffix}`));
    }
  );

  server.registerTool(
    'create_movement',
    {
      title: 'Create Movement (Expense, Income, or Saving)',
      description:
        'Records a new expense, income, or saving transaction in GoldVault. Supports COP or USD (when currency is USD, amount can be decimal like 19.99 and is auto-converted to COP using the live or provided fx_rate).',
      inputSchema: {
        type: MovementTypeSchema.describe('expense | income | saving'),
        amount: z
          .number()
          .positive()
          .max(100_000_000_000)
          .describe('Amount in COP or USD (decimals allowed for USD, e.g. 19.99)'),
        currency: CurrencySchema.optional().describe('COP (default) | USD'),
        fx_rate: z
          .number()
          .positive()
          .max(1_000_000)
          .optional()
          .describe('Optional USD->COP exchange rate (auto-fetched live when omitted for USD)'),
        desc: z
          .string()
          .trim()
          .max(160)
          .optional()
          .describe('Short description (e.g. Almuerzo, Uber)'),
        category: z
          .string()
          .trim()
          .max(80)
          .optional()
          .describe('Expense category (e.g. Mercado, Transporte)'),
        account: z
          .string()
          .trim()
          .max(80)
          .optional()
          .describe('Payment account or credit card name (e.g. Nequi, Nu Bank, MORSE, ARQ)'),
        payment_method: PaymentMethodSchema.optional().describe('account (default) | credit_card'),
        credit_card: z
          .string()
          .trim()
          .max(80)
          .optional()
          .describe(
            'Shorthand: credit card name (sets payment_method to credit_card and auto-registers the card in the space)'
          ),
        source: z.string().trim().max(80).optional().describe('Income source when type is income'),
        goal_id: SafeIdSchema.optional().describe('Goal ID when type is saving'),
        date: IsoDateSchema.optional().describe('ISO date YYYY-MM-DD (defaults to today)'),
        status: MovementStatusSchema.optional().describe('paid | pending (defaults to paid)'),
        space_id: SafeIdSchema.optional().describe('Optional space ID'),
      },
    },
    async (args) => formatToolResult(await callApi('POST', '/api/v1/movements', args))
  );

  server.registerTool(
    'update_movement',
    {
      title: 'Update Movement',
      description: 'Updates an existing movement owned by the authenticated user.',
      inputSchema: {
        id: SafeIdSchema.describe('Movement ID to update'),
        date: IsoDateSchema.optional(),
        type: MovementTypeSchema.optional(),
        amount: z.number().int().positive().max(100_000_000_000).optional(),
        desc: z.string().trim().max(160).nullable().optional(),
        category: z.string().trim().max(80).nullable().optional(),
        account: z.string().trim().max(80).nullable().optional(),
        payment_method: PaymentMethodSchema.optional(),
        source: z.string().trim().max(80).nullable().optional(),
        goal_id: SafeIdSchema.nullable().optional(),
        status: MovementStatusSchema.optional(),
      },
    },
    async ({ id, ...patch }) =>
      formatToolResult(await callApi('PATCH', `/api/v1/movements/${encodeURIComponent(id)}`, patch))
  );

  server.registerTool(
    'delete_movement',
    {
      title: 'Delete Movement',
      description: 'Permanently deletes a movement owned by the authenticated user.',
      inputSchema: {
        id: SafeIdSchema.describe('Movement ID to delete'),
      },
    },
    async ({ id }) =>
      formatToolResult(await callApi('DELETE', `/api/v1/movements/${encodeURIComponent(id)}`))
  );

  server.registerTool(
    'create_credit_card',
    {
      title: 'Create Credit Card',
      description:
        'Adds a new credit card by name to the user space (e.g. "Nu Crédito", "Visa Bancolombia").',
      inputSchema: {
        name: z.string().trim().min(1).max(80).describe('Credit card name'),
        space_id: SafeIdSchema.optional().describe('Optional space ID'),
      },
    },
    async (args) => formatToolResult(await callApi('POST', '/api/v1/credit-cards', args))
  );

  server.registerTool(
    'list_goals',
    {
      title: 'List Savings Goals',
      description: 'Lists savings goals along with current saved amount and completion percentage.',
      inputSchema: {
        space_id: SafeIdSchema.optional().describe('Optional space ID'),
      },
    },
    async ({ space_id }) => {
      const suffix = space_id ? `?space_id=${encodeURIComponent(space_id)}` : '';
      return formatToolResult(await callApi('GET', `/api/v1/goals${suffix}`));
    }
  );

  server.registerTool(
    'create_goal',
    {
      title: 'Create Savings Goal',
      description: 'Creates a new savings goal with a target amount in COP.',
      inputSchema: {
        name: z.string().trim().min(1).max(160).describe('Goal name'),
        target: z.number().int().positive().max(100_000_000_000).describe('Target amount in COP'),
        space_id: SafeIdSchema.optional().describe('Optional space ID'),
      },
    },
    async (args) => formatToolResult(await callApi('POST', '/api/v1/goals', args))
  );

  server.registerTool(
    'delete_goal',
    {
      title: 'Delete Savings Goal',
      description: 'Deletes a savings goal owned by the authenticated user.',
      inputSchema: {
        id: SafeIdSchema.describe('Goal ID to delete'),
      },
    },
    async ({ id }) =>
      formatToolResult(await callApi('DELETE', `/api/v1/goals/${encodeURIComponent(id)}`))
  );

  return server;
}

export async function handleMcpRequest(
  request: Request,
  store: GoldVaultStore,
  version: string,
  rate?: RateLimitDecision,
  waitUntil?: (promise: Promise<unknown>) => void
): Promise<Response> {
  // Enforce API Key authentication on every MCP request (not public!)
  const authCheck = await authenticateRequest(
    request,
    store,
    rate,
    { requiredScope: 'read', allowJwt: false },
    waitUntil
  );
  if (!authCheck.ok) {
    return authCheck.response;
  }

  const contentLength = request.headers.get('Content-Length');
  if (contentLength) {
    const bytes = Number.parseInt(contentLength, 10);
    if (Number.isFinite(bytes) && bytes > MAX_REQUEST_BODY_BYTES) {
      return withStandardHeaders(
        new Response(
          JSON.stringify({
            jsonrpc: '2.0',
            error: { code: -32600, message: 'Payload too large.' },
            id: null,
          }),
          { status: 413, headers: { 'Content-Type': 'application/json; charset=utf-8' } }
        ),
        rate
      );
    }
  }

  const origin = new URL(request.url).origin;
  const rawApiKey = authCheck.auth.rawToken;

  // Internal API caller: MCP tools always execute through the validated REST API v1 layer
  const callInternalApi: InternalApiCaller = async (method, path, body) => {
    const apiReq = new Request(`${origin}${path}`, {
      method,
      headers: {
        Authorization: `Bearer ${rawApiKey}`,
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    const apiRes = await handleApiRequest(apiReq, store, undefined, waitUntil);
    const data = await apiRes.json().catch(() => ({ ok: false, error: 'Non-JSON API response' }));
    return { status: apiRes.status, data };
  };

  const server = createGoldVaultMcpServer(version, callInternalApi);
  const transport = new WebStandardStreamableHTTPServerTransport({
    sessionIdGenerator: undefined,
    enableJsonResponse: true,
    maxRequestBodySize: MAX_REQUEST_BODY_BYTES,
  });

  try {
    await server.connect(transport);
    const mcpRes = await transport.handleRequest(request);
    return withStandardHeaders(mcpRes, rate);
  } catch (err) {
    console.error('[goldvault-api] Unhandled MCP error:', err);
    return withStandardHeaders(
      new Response(
        JSON.stringify({
          jsonrpc: '2.0',
          error: { code: -32603, message: 'Internal MCP server error' },
          id: null,
        }),
        { status: 500, headers: { 'Content-Type': 'application/json; charset=utf-8' } }
      ),
      rate
    );
  }
}
