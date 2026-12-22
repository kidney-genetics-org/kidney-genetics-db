import { describe, it, expect } from 'vitest'
import { sanitizeForLogging } from '@/utils/logSanitizer'

const clean = (text: string) => sanitizeForLogging(text) as string

describe('log text stays useful', () => {
  it.each([
    'Request failed with status code 503',
    'timeout of 30000ms exceeded after 3 of 10 retries',
    'at t (https://www.kidney-genetics.org/assets/index-B1x_2.min.js:1:482133)',
    'at async Promise.all (index 0) window.logService.error',
    'release 0.36.7, dated 2026-12-22 at 09:14:48, in 12/2026',
    'HGNC:9008 MONDO:0007254 HP:0000112 PMID:12345678 PMID 38012345 OMIM:173900 rs121434567',
    'ENSG00000108753 VCV000012345 cluster 12 345 genes'
  ])('%s', text => {
    expect(clean(text)).toBe(text)
  })
})

describe('sensitive values are redacted', () => {
  it.each([
    '+49 30 450 512345',
    '+4930450512345',
    '+1 (415) 555-0123',
    '(415) 555-0123',
    '415-555-0123',
    '415.555.0123',
    '4155550123',
    '030 450512345',
    '0171/1234567',
    '0171 123 45 67'
  ])('phone number %s', phone => {
    const text = clean(`Call ${phone} now`)
    expect(text).toMatch(/^Call .*\[REDACTED.* now$/)
    expect(text).not.toMatch(/\d{3}/)
  })

  it.each([
    ['eyJhbGciOi.eyJzdWIiOjF9.sig_-x', '[REDACTED_TOKEN]'],
    ['Bearer eyJhbGciOi.eyJzdWIiOjF9', 'Bearer [REDACTED_TOKEN]'],
    [`${'a1'.repeat(10)}.${'b2'.repeat(10)}.${'c3'.repeat(10)}`, '[REDACTED_TOKEN]'],
    ['k'.repeat(40), '[REDACTED]'],
    ['mail alice@example.org', 'mail [REDACTED_EMAIL]'],
    ['ssn 123-45-6789', 'ssn [REDACTED_SSN]'],
    ['NM_000296.4 c.123A>G p.Arg41Gly', '[REDACTED] [REDACTED_VARIANT] [REDACTED_VARIANT]'],
    ['chr16:2088708-2135898', '[REDACTED_COORDINATE]']
  ])('%s', (text, expected) => {
    expect(clean(text)).toBe(expected)
  })
})
