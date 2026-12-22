/**
 * WebSocketService unit tests:
 * - First-message authentication (never puts token in URL, #361)
 * - Reconnect timer cancellation on disconnect() and connect()
 * - Resetting shouldReconnect & reconnectAttempts on explicit connect() while keeping backoff on retries
 * - Guarding both OPEN and CONNECTING states
 * - Ignoring stale socket events and clearing ws/connected before close()
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { WebSocketService } from '@/services/websocket'

vi.mock('@/api/client', () => ({ getClientAccessToken: () => 'admin-jwt' }))
vi.stubGlobal('logService', { info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn() })

const createdSockets: FakeWebSocket[] = []

class FakeWebSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3

  readyState = FakeWebSocket.CONNECTING
  sent: string[] = []
  closed = false
  url: string
  onopen: (() => void) | null = null
  onmessage: ((_event: MessageEvent) => void) | null = null
  onerror: ((_event: Event) => void) | null = null
  onclose: (() => void) | null = null

  constructor(url: string) {
    this.url = url
    createdSockets.push(this)
  }

  send(data: string) {
    this.sent.push(data)
  }

  close() {
    this.closed = true
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.()
  }
}

vi.stubGlobal('WebSocket', FakeWebSocket)

describe('WebSocketService', () => {
  beforeEach(() => {
    createdSockets.length = 0
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    delete window._env_
  })

  it.each([
    ['/ws', `ws://${window.location.host}/ws/progress/ws`],
    ['wss://api.example.org/ws', 'wss://api.example.org/ws/progress/ws']
  ])('connects to the configured WS_URL %s', (wsUrl, expected) => {
    window._env_ = { WS_URL: wsUrl }
    new WebSocketService().connect()
    expect(createdSockets[0]!.url).toBe(expected)
  })

  it('sends the access token as the first message on open', () => {
    const service = new WebSocketService()
    service.connect('ws://api.example.org/api/progress/ws')
    const socket = service.ws as unknown as FakeWebSocket
    socket.readyState = FakeWebSocket.OPEN
    socket.onopen?.()

    expect(socket.url).not.toContain('token')
    expect(JSON.parse(socket.sent[0]!)).toEqual({ type: 'auth', token: 'admin-jwt' })
  })

  it('guards both CONNECTING and OPEN states against duplicate sockets', () => {
    const service = new WebSocketService()
    service.connect('ws://api.example.org/api/progress/ws')
    expect(createdSockets).toHaveLength(1)

    // Still CONNECTING (readyState === 0)
    service.connect('ws://api.example.org/api/progress/ws')
    expect(createdSockets).toHaveLength(1)

    // Now OPEN (readyState === 1)
    createdSockets[0]!.readyState = FakeWebSocket.OPEN
    service.connect('ws://api.example.org/api/progress/ws')
    expect(createdSockets).toHaveLength(1)
  })

  it('cancels a pending reconnect timer when disconnect() is called', () => {
    const service = new WebSocketService()
    service.connect('ws://api.example.org/api/progress/ws')
    const first = createdSockets[0]!

    // Unexpected close schedules a reconnect timer
    first.readyState = FakeWebSocket.CLOSED
    first.onclose?.()
    expect(service.reconnectAttempts).toBe(1)

    // Disconnect cancels the pending timer
    service.disconnect()
    vi.advanceTimersByTime(60_000)

    expect(createdSockets).toHaveLength(1)
    expect(service.shouldReconnect).toBe(false)
  })

  it('resets shouldReconnect and reconnectAttempts on explicit connect() after disconnect()', () => {
    const service = new WebSocketService()
    service.maxReconnectAttempts = 2
    service.connect('ws://api.example.org/api/progress/ws')

    // Exhaust automatic reconnect attempts
    createdSockets[0]!.readyState = FakeWebSocket.CLOSED
    createdSockets[0]!.onclose?.()
    expect(service.reconnectAttempts).toBe(1)

    vi.advanceTimersByTime(30_000)
    expect(createdSockets).toHaveLength(2)
    createdSockets[1]!.readyState = FakeWebSocket.CLOSED
    createdSockets[1]!.onclose?.()
    expect(service.reconnectAttempts).toBe(2)

    vi.advanceTimersByTime(60_000)
    expect(createdSockets).toHaveLength(3)
    // Further close exceeds maxReconnectAttempts -> no more auto reconnects
    createdSockets[2]!.readyState = FakeWebSocket.CLOSED
    createdSockets[2]!.onclose?.()
    vi.advanceTimersByTime(60_000)
    expect(createdSockets).toHaveLength(3)

    // Explicit disconnect then connect resets flags and attempts
    service.disconnect()
    expect(service.shouldReconnect).toBe(false)

    service.connect('ws://api.example.org/api/progress/ws')
    expect(service.shouldReconnect).toBe(true)
    expect(service.reconnectAttempts).toBe(0)
    expect(createdSockets).toHaveLength(4)
  })

  it('ignores stale socket events and clears ws & connected before close()', () => {
    const service = new WebSocketService()
    const received: unknown[] = []
    service.subscribe('progress', data => received.push(data))
    const disconnected = vi.fn()
    service.subscribe('disconnected', disconnected)

    service.connect('ws://api.example.org/api/progress/ws')
    const first = createdSockets[0]!
    first.readyState = FakeWebSocket.OPEN
    first.onopen?.()
    expect(service.connected.value).toBe(true)

    // disconnect() nulls this.ws BEFORE calling close() and sets connected=false
    service.disconnect()
    expect(service.ws).toBeNull()
    expect(service.connected.value).toBe(false)
    expect(first.closed).toBe(true)
    // Synchronous onclose from close() was ignored because this.ws !== first
    expect(disconnected).not.toHaveBeenCalled()

    // Connect a new socket and fire stale callbacks on the old socket
    service.connect('ws://api.example.org/api/progress/ws')
    const second = createdSockets[1]!
    second.readyState = FakeWebSocket.OPEN
    second.onopen?.()
    expect(service.connected.value).toBe(true)

    // Stale events on `first` must have zero effect
    first.onmessage?.({ data: JSON.stringify({ type: 'progress', data: 'stale' }) } as MessageEvent)
    first.onerror?.(new Event('error'))
    first.onclose?.()

    expect(received).toEqual([])
    expect(service.connected.value).toBe(true)
    expect(service.ws).toBe(second)
    expect(disconnected).not.toHaveBeenCalled()
  })
})
