/**
 * WebSocket Service for real-time updates
 * Implements event-driven architecture for pipeline progress monitoring
 */

import { ref, type Ref } from 'vue'
import { getClientAccessToken } from '@/api/client'
import type { WebSocketMessage } from '@/types/pipeline'

/** Handler for typed WebSocket messages */
export type MessageHandler = (_data: unknown) => void

/** Wildcard handler receives the full message */
export type WildcardHandler = (_message: WebSocketMessage | { type: string }) => void

export class WebSocketService {
  ws: WebSocket | null
  reconnectInterval: number
  shouldReconnect: boolean
  messageHandlers: Map<string, MessageHandler[]>
  connected: Ref<boolean>
  reconnectAttempts: number
  maxReconnectAttempts: number
  private reconnectTimer: ReturnType<typeof setTimeout> | null

  constructor() {
    this.ws = null
    this.reconnectInterval = 1000 // backoff base
    this.shouldReconnect = true
    this.messageHandlers = new Map()
    this.connected = ref(false)
    this.reconnectAttempts = 0
    this.maxReconnectAttempts = 10
    this.reconnectTimer = null
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  /**
   * Connect to WebSocket server
   */
  connect(url: string | null = null): void {
    if (
      this.ws &&
      (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)
    ) {
      window.logService.debug('WebSocket already connected or connecting')
      return
    }

    this.shouldReconnect = true
    this.reconnectAttempts = 0
    this.openConnection(url)
  }

  private openConnection(url: string | null = null): void {
    this.clearReconnectTimer()

    if (
      this.ws &&
      (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)
    ) {
      return
    }

    // Construct WebSocket URL
    if (!url) {
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      const wsUrl = window._env_?.WS_URL ?? import.meta.env.VITE_WS_URL
      if (wsUrl) {
        // Configured prefix: a path on this host (/ws in Docker) or absolute (wss://host/api)
        const base = /^wss?:/.test(wsUrl) ? wsUrl : `${protocol}//${window.location.host}${wsUrl}`
        url = `${base}/progress/ws`
      } else {
        // Dev fallback: derive from API base URL
        const apiBase =
          import.meta.env.VITE_API_BASE_URL ||
          `${window.location.protocol}//${window.location.host}`
        const host = apiBase.replace(/^https?:\/\//, '')
        url = `${protocol}//${host}/api/progress/ws`
      }
    }

    const resolvedUrl = url

    window.logService.info('Connecting to WebSocket', { url: resolvedUrl })
    const socket = new WebSocket(resolvedUrl)
    this.ws = socket

    socket.onopen = () => {
      if (this.ws !== socket) return
      // Authenticate in the first message: a token in the URL would land in request logs
      this.send({ type: 'auth', token: getClientAccessToken() })
      window.logService.info('WebSocket connected')
      this.connected.value = true
      this.reconnectAttempts = 0

      // Notify handlers of connection
      this.handleMessage({ type: 'connected' })
    }

    socket.onmessage = (event: MessageEvent) => {
      if (this.ws !== socket) return
      try {
        const data = JSON.parse(event.data as string) as WebSocketMessage
        this.handleMessage(data)
      } catch (error) {
        window.logService.error('Failed to parse WebSocket message:', error)
      }
    }

    socket.onerror = (error: Event) => {
      if (this.ws !== socket) return
      window.logService.error('WebSocket error:', error)
      this.connected.value = false
    }

    socket.onclose = () => {
      if (this.ws !== socket) return
      this.ws = null
      window.logService.info('WebSocket disconnected')
      this.connected.value = false

      // Notify handlers of disconnection
      this.handleMessage({ type: 'disconnected' })

      // Attempt reconnection if enabled
      if (this.shouldReconnect && this.reconnectAttempts < this.maxReconnectAttempts) {
        this.reconnectAttempts++
        // Exponential backoff capped at 30 s, with jitter so clients do not retry in waves
        const backoff = Math.min(30_000, this.reconnectInterval * 2 ** (this.reconnectAttempts - 1))
        const delay = Math.round(backoff * (0.5 + Math.random() / 2))
        window.logService.info(`Reconnecting in ${delay}ms...`, {
          attempt: this.reconnectAttempts,
          maxAttempts: this.maxReconnectAttempts
        })
        this.reconnectTimer = setTimeout(() => {
          this.reconnectTimer = null
          this.openConnection(resolvedUrl)
        }, delay)
      }
    }
  }

  /**
   * Handle incoming WebSocket message
   */
  handleMessage(message: WebSocketMessage | { type: string }): void {
    // Log all messages in development
    if (import.meta.env.DEV) {
      window.logService.debug('WebSocket message:', message)
    }

    // Handle ping/pong for keepalive
    if (message.type === 'ping') {
      this.send({ type: 'pong' })
      return
    }

    // Dispatch to registered handlers based on message type
    const handlers = this.messageHandlers.get(message.type) || []
    handlers.forEach(handler => {
      try {
        const data = 'data' in message ? message.data : message
        handler(data)
      } catch (error) {
        window.logService.error('Error in WebSocket message handler:', error)
      }
    })

    // Also dispatch to wildcard handlers
    const wildcardHandlers = this.messageHandlers.get('*') || []
    wildcardHandlers.forEach(handler => {
      try {
        handler(message)
      } catch (error) {
        window.logService.error('Error in WebSocket wildcard handler:', error)
      }
    })
  }

  /**
   * Subscribe to specific message type
   * @returns Unsubscribe function
   */
  subscribe(messageType: string, handler: MessageHandler): () => void {
    if (!this.messageHandlers.has(messageType)) {
      this.messageHandlers.set(messageType, [])
    }
    this.messageHandlers.get(messageType)!.push(handler)

    // Return unsubscribe function
    return () => this.unsubscribe(messageType, handler)
  }

  /**
   * Unsubscribe from message type
   */
  unsubscribe(messageType: string, handler: MessageHandler): void {
    const handlers = this.messageHandlers.get(messageType) || []
    const index = handlers.indexOf(handler)
    if (index > -1) {
      handlers.splice(index, 1)
    }
  }

  /**
   * Send message through WebSocket
   */
  send(message: Record<string, unknown>): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(message))
    } else {
      window.logService.warn('WebSocket not connected, cannot send message:', message)
    }
  }

  /**
   * Disconnect WebSocket
   */
  disconnect(): void {
    this.shouldReconnect = false
    this.clearReconnectTimer()
    const socket = this.ws
    this.ws = null
    this.connected.value = false
    socket?.close()
  }

  /**
   * Get connection status
   */
  isConnected(): boolean {
    return this.connected.value
  }

  /**
   * Reset reconnection attempts
   */
  resetReconnectAttempts(): void {
    this.reconnectAttempts = 0
  }
}

// Create singleton instance
export const wsService = new WebSocketService()

// Helper composable for Vue components
export function useWebSocket() {
  const connected = wsService.connected

  const connect = (url?: string | null) => wsService.connect(url ?? null)
  const disconnect = () => wsService.disconnect()
  const subscribe = (messageType: string, handler: MessageHandler) =>
    wsService.subscribe(messageType, handler)
  const send = (message: Record<string, unknown>) => wsService.send(message)

  return {
    connected,
    connect,
    disconnect,
    subscribe,
    send
  }
}

export default wsService
