import { z } from 'zod';

/**
 * Strict identifier validation prevents PostgREST filter injection and path traversal.
 */
export const SafeIdSchema = z
  .string()
  .trim()
  .min(1)
  .max(80)
  .regex(
    /^[a-zA-Z0-9_-]+$/,
    'Identifier may only contain letters, digits, underscores, and hyphens'
  );

export const IsoDateSchema = z
  .string()
  .trim()
  .regex(/^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/, 'Date must use YYYY-MM-DD format');

export const YearMonthSchema = z
  .string()
  .trim()
  .regex(/^\d{4}-(0[1-9]|1[0-2])$/, 'Month must use YYYY-MM format');

export const MovementTypeSchema = z.enum(['expense', 'income', 'saving']);
export const MovementStatusSchema = z.enum(['paid', 'pending', 'cancelled']);
export const PaymentMethodSchema = z.enum(['account', 'credit_card']);

const SafeShortTextSchema = z.string().trim().min(1).max(160);
const SafeOptionalTextSchema = z.string().trim().max(160).optional();

export const CurrencySchema = z.enum(['COP', 'USD']);

export const CreateMovementSchema = z
  .object({
    space_id: SafeIdSchema.optional(),
    date: IsoDateSchema.optional(),
    type: MovementTypeSchema,
    amount: z.number().positive().max(100_000_000_000),
    currency: CurrencySchema.optional().default('COP'),
    desc: SafeOptionalTextSchema,
    category: SafeOptionalTextSchema,
    account: SafeOptionalTextSchema,
    payment_method: PaymentMethodSchema.optional().default('account'),
    credit_card: SafeOptionalTextSchema,
    source: SafeOptionalTextSchema,
    goal_id: SafeIdSchema.optional(),
    status: MovementStatusSchema.optional().default('paid'),
    orig_currency: z
      .string()
      .trim()
      .regex(/^[A-Z]{3}$/)
      .optional(),
    orig_amount: z.number().positive().max(100_000_000).optional(),
    fx_rate: z.number().positive().max(1_000_000).optional(),
  })
  .strict();

export const UpdateMovementSchema = z
  .object({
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
  })
  .strict()
  .refine((data) => Object.keys(data).length > 0, {
    message: 'At least one updatable field is required',
  });

export const ListMovementsQuerySchema = z
  .object({
    ym: YearMonthSchema.optional(),
    space_id: SafeIdSchema.optional(),
    type: MovementTypeSchema.optional(),
    status: MovementStatusSchema.optional(),
    category: z.string().trim().max(80).optional(),
    account: z.string().trim().max(80).optional(),
    q: z.string().trim().max(100).optional(),
    limit: z.coerce.number().int().min(1).max(200).optional().default(50),
  })
  .strict();

export const SummaryQuerySchema = z
  .object({
    ym: YearMonthSchema.optional(),
    space_id: SafeIdSchema.optional(),
  })
  .strict();

export const CreateGoalSchema = z
  .object({
    space_id: SafeIdSchema.optional(),
    name: SafeShortTextSchema,
    target: z.number().int().positive().max(100_000_000_000),
  })
  .strict();

export const UpsertProfileSchema = z
  .object({
    display_name: z.string().trim().max(120).nullable().optional(),
    avatar: z.string().trim().max(500).nullable().optional(),
  })
  .strict();

export const UpsertSpaceSchema = z
  .object({
    name: SafeShortTextSchema,
    emoji: z.string().trim().max(16).optional().default('💰'),
    categories: z.array(z.object({ name: z.string().max(80), icon: z.string().max(16) })).max(100),
    accounts: z.array(z.string().max(80)).max(50),
    credit_cards: z.array(z.string().max(80)).max(50).optional().default([]),
    sources: z.array(z.string().max(80)).max(50),
    frequents: z.array(z.record(z.string(), z.unknown())).max(100).optional().default([]),
    budgets: z.record(z.string(), z.number().int().min(0)).optional().default({}),
    rec_skipped: z.array(z.string().max(80)).max(200).optional().default([]),
  })
  .strict();

export const UpsertMovementSchema = z
  .object({
    space_id: SafeIdSchema,
    date: IsoDateSchema,
    type: MovementTypeSchema,
    amount: z.number().int().min(0).max(100_000_000_000),
    desc: z.string().trim().max(160).nullable().optional(),
    category: z.string().trim().max(80).nullable().optional(),
    account: z.string().trim().max(80).nullable().optional(),
    payment_method: PaymentMethodSchema.optional(),
    source: z.string().trim().max(80).nullable().optional(),
    goal_id: SafeIdSchema.nullable().optional(),
    status: MovementStatusSchema.optional().default('paid'),
    orig_currency: z
      .string()
      .trim()
      .regex(/^[A-Z]{3}$/)
      .nullable()
      .optional(),
    orig_amount: z.number().positive().max(100_000_000).nullable().optional(),
    fx_rate: z.number().positive().max(1_000_000).nullable().optional(),
    auto_bank: z.string().trim().max(60).nullable().optional(),
    auto_raw: z.string().trim().max(500).nullable().optional(),
    auto_reviewed: z.boolean().optional(),
  })
  .strict();

export const UpsertGoalSchema = z
  .object({
    space_id: SafeIdSchema,
    name: SafeShortTextSchema,
    target: z.number().int().min(0).max(100_000_000_000),
    achieved_at: z.string().trim().max(40).nullable().optional(),
  })
  .strict();

export const CreateApiKeySchema = z
  .object({
    name: z.string().trim().min(1).max(80),
    expires_in_days: z.number().int().min(1).max(3650).nullable().optional(),
    scopes: z
      .array(z.enum(['read', 'write']))
      .min(1)
      .max(2)
      .optional()
      .default(['read', 'write']),
  })
  .strict();

export const CreateCreditCardSchema = z
  .object({
    space_id: SafeIdSchema.optional(),
    name: SafeShortTextSchema,
  })
  .strict();

export function currentYearMonth(): string {
  return new Date().toISOString().slice(0, 7);
}

export function currentIsoDate(): string {
  return new Date().toISOString().slice(0, 10);
}
