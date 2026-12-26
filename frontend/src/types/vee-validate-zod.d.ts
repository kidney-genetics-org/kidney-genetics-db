/**
 * Types for @vee-validate/zod with the schemas it supports at runtime.
 *
 * The package works with zod 3 schemas, so forms import `zod/v3`, but its own typings import
 * `zod`, which resolves to zod 4 here and rejects them. This declaration replaces those typings.
 */
declare module '@vee-validate/zod' {
  import type { TypedSchema } from 'vee-validate'
  import type { input, output, ParseParams, ZodTypeAny } from 'zod/v3'

  export function toTypedSchema<TSchema extends ZodTypeAny>(
    _zodSchema: TSchema,
    _opts?: Partial<ParseParams>
  ): TypedSchema<Partial<input<TSchema>>, output<TSchema>>
}
