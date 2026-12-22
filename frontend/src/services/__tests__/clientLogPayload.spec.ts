import { describe, it, expect, vi, afterEach } from 'vitest'
import { buildClientLogPayload } from '@/services/clientLogPayload'
import { LogService } from '@/services/logService'

/** Log an error through the real service and return the JSON it would send */
async function report(message: string, data?: unknown): Promise<Record<string, unknown>> {
  vi.useFakeTimers()
  const beacon = vi.fn<(_url: string, _body: Blob) => boolean>(() => true)
  Object.defineProperty(navigator, 'sendBeacon', { value: beacon, configurable: true })
  new LogService().error(message, data)
  vi.runAllTimers()
  vi.useRealTimers()
  const reader = new window.FileReader()
  const loaded = new Promise(resolve => (reader.onload = resolve))
  reader.readAsText(beacon.mock.calls[0]![1])
  await loaded
  return JSON.parse(reader.result as string)
}

afterEach(() => vi.useRealTimers())

describe('client log payload', () => {
  it.each([
    ['an Error', (error: Error) => error],
    ['{ error }', (error: Error) => ({ error, info: 'setup function' })],
    ['{ reason }', (error: Error) => ({ reason: error })]
  ])('maps name, message and stack of %s', async (_, wrap) => {
    const payload = await report('Failed', wrap(new TypeError('status code 503')))
    expect(payload).toMatchObject({
      level: 'ERROR',
      message: 'Failed',
      error_type: 'TypeError',
      error_message: 'status code 503',
      stack_trace: expect.stringContaining('clientLogPayload.spec')
    })
  })

  it('does not put a message into error_type', async () => {
    const payload = await report('Failed', { error: 'x'.repeat(20) + ' failed', name: 'Al' })
    expect(payload.error_type).toBeUndefined()
    expect(payload.error_message).toBe('x'.repeat(20) + ' failed')
  })

  it.each([['some text'], [42], [['a', 'b']]])('wraps the non-object %j as context', async data => {
    expect((await report('Failed', data)).context).toEqual({ value: data })
  })

  it('stays within every backend limit', async () => {
    const error = new Error('ü '.repeat(2000))
    error.name = 'N '.repeat(200)
    error.stack = 'at ä '.repeat(5000)
    const payload = await report('m '.repeat(3000), error)
    const length = (key: string) => (payload[key] as string).length
    expect(length('message')).toBe(2000)
    expect(length('error_type')).toBe(200)
    expect(length('error_message')).toBe(2000)
    expect(length('stack_trace')).toBe(10_000)
    expect(payload.context).toMatchObject({ truncated: true })
    expect(JSON.stringify(payload.context).length * 6).toBeLessThan(16_384)
  })

  it('reports a BigInt as text', async () => {
    expect((await report('Failed', { id: 9007199254740993n })).context).toEqual({
      id: '9007199254740993'
    })
  })

  it('does not throw for data that JSON cannot hold', () => {
    const circular: Record<string, unknown> = { error: 'boom', big: 1n }
    circular.self = circular
    const payload = buildClientLogPayload({
      timestamp: '',
      level: 'ERROR',
      message: 'Failed',
      data: circular
    })
    expect(payload).toMatchObject({ error_message: 'boom', context: { unserializable: true } })
  })

  it('counts non-ASCII context as the backend does (escaped)', async () => {
    const payload = await report('Failed', { note: 'ä '.repeat(2500) }) // 5 kB raw, 17.5 kB escaped
    expect(payload.context).toMatchObject({ truncated: true })
  })
})
