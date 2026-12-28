import { expect, it } from 'vitest'
import { EFFECTS } from '../variantColors'

it('says that start-lost variants count as truncating', () => {
  expect(EFFECTS.truncating!.description).toContain('start-lost')
})
