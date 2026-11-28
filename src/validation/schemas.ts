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

const SafeShortTextSchema = z.string().trim().min(1).max(160);
const SafeOptionalTextSchema = z.string().trim().max(160).optional();

export const CreateMovementSchema = z
  .object({
    space_id: SafeIdSchema.optional(),
    date: IsoDateSchema.optional(),
    type: MovementTypeSchema,
    amount: z.number().int().positive().max(100_000_000_000),
    desc: SafeOptionalTextSchema,
    category: SafeOptionalTextSchema,
    account: SafeOptionalTextSchema,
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

export function currentYearMonth(): string {
  return new Date().toISOString().slice(0, 7);
}

export function currentIsoDate(): string {
  return new Date().toISOString().slice(0, 10);
}
