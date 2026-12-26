import { describe, expect, it } from 'vitest'

import { getApiErrorMessage } from '../apiError'

const withBody = (data: unknown) => ({
  message: 'Request failed with status 409',
  response: { data }
})

describe('getApiErrorMessage', () => {
  it.each([
    ['wrapped error', { error: { detail: 'Already published' } }, 'Already published'],
    ['plain FastAPI error', { detail: 'Not found' }, 'Not found'],
    ['validation list', { detail: [{ msg: 'Field required' }] }, 'Field required']
  ])('reads the reason from a %s', (_name, body, expected) => {
    expect(getApiErrorMessage(withBody(body), 'fallback')).toBe(expected)
  })

  it('explains a rate limit, whose body is a plain string', () => {
    const limited = {
      response: { status: 429, data: { error: 'Rate limit exceeded: 5 per 1 minute' } }
    }
    expect(getApiErrorMessage(limited, 'Login failed')).toBe(
      'Too many requests. Please wait a minute and try again.'
    )
    const locked = { response: { status: 429, data: { error: { detail: 'Account locked' } } } }
    expect(getApiErrorMessage(locked, 'Login failed')).toBe('Account locked')
  })

  it('uses the fallback, then the error message, when the body has no reason', () => {
    expect(getApiErrorMessage(withBody({}), 'fallback')).toBe('fallback')
    expect(getApiErrorMessage(withBody('<html>'))).toBe('Request failed with status 409')
    expect(getApiErrorMessage(undefined)).toBe('Request failed')
  })
})
