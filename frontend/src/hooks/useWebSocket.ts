/**
 * WebSocket hook for real-time batch status updates.
 *
 * Features:
 * - Automatic reconnection with exponential backoff
 * - Event replay on reconnect (sends last_event_id)
 * - Ignores events that arrive twice or out of order
 * - Ping/pong keepalive that replaces a connection the server stopped answering
 * - No retry when the server refuses the subscription
 * - Graceful connection management
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { wsUrl } from '@/lib/api'

/** Event types matching backend EventType enum */
export type EventType =
  | 'job_queued'
  | 'job_processing'
  | 'job_completed'
  | 'job_failed'
  | 'batch_created'
  | 'batch_completed'
  | 'batch_failed'

/** WebSocket event from backend */
export interface BatchEvent {
  event_id: string
  event_type: EventType
  batch_id: string
  job_id: string | null
  status: string
  message: string
  data: Record<string, unknown>
  timestamp: string
  /** Position in the batch's events, from 1. Left out by older servers. */
  sequence?: number
}

/** System messages from WebSocket */
export interface SystemMessage {
  type: 'connected' | 'ping' | 'pong' | 'error' | 'server_restarting'
  batch_id?: string
  message?: string
  timestamp?: number
}

/** Combined message type */
export type WebSocketMessage = BatchEvent | SystemMessage

/** Connection state */
export type ConnectionState = 'connecting' | 'connected' | 'disconnected' | 'reconnecting' | 'error'

/** Hook options */
export interface UseWebSocketOptions {
  /** Batch ID to subscribe to */
  batchId: string
  /**
   * Hold a connection open (default: true). Set to false to close it; the state
   * becomes 'disconnected' without a call to onStateChange.
   */
  enabled?: boolean
  /** Enable auto-reconnect (default: true) */
  autoReconnect?: boolean
  /** Maximum reconnection attempts (default: 10) */
  maxReconnectAttempts?: number
  /** Base delay for reconnect backoff in ms (default: 1000) */
  reconnectBaseDelay?: number
  /** Maximum reconnect delay in ms (default: 30000) */
  maxReconnectDelay?: number
  /**
   * Decides when each socket is opened, the first and every reconnection, so
   * that the caller can pace them (default: at once). Call `open` then. Returns
   * a function that gives the attempt up.
   */
  schedule?: (open: () => void) => () => void
  /** Callback when event received */
  onEvent?: (event: BatchEvent) => void
  /** Callback when connection state changes */
  onStateChange?: (state: ConnectionState) => void
  /** Callback on error */
  onError?: (error: Error) => void
}

/** Hook return value */
export interface UseWebSocketReturn {
  /** Current connection state */
  connectionState: ConnectionState
  /** All received events (oldest first) */
  events: BatchEvent[]
  /** Most recent event */
  lastEvent: BatchEvent | null
  /** Last error message */
  error: string | null
  /** Manually connect */
  connect: () => void
  /** Manually disconnect */
  disconnect: () => void
  /** Clear all events */
  clearEvents: () => void
  /** Current reconnect attempt count */
  reconnectAttempt: number
}

/** How often to ping. The server expects activity within 30 seconds. */
const PING_INTERVAL_MS = 25000

/** Close code for a clean end of the subscription. */
const CLOSE_NORMAL = 1000

/** Close codes for a refused subscription. Trying again cannot help. */
const REFUSED_MESSAGES = new Map([
  [1008, 'The server refused live updates for this batch'],
  [4401, 'You are not signed in, or your session has ended'],
  [4404, 'There is no such batch, or it belongs to someone else'],
])

/**
 * Check if a message is a BatchEvent (has event_id and event_type)
 */
function isBatchEvent(msg: WebSocketMessage): msg is BatchEvent {
  return 'event_id' in msg && 'event_type' in msg
}

/**
 * Hook for WebSocket connection to batch status stream.
 *
 * @param options - Configuration options
 * @returns WebSocket state and controls
 *
 * @example
 * ```tsx
 * const { connectionState, events, lastEvent } = useWebSocket({
 *   batchId: 'abc-123',
 *   onEvent: (event) => console.log('New event:', event),
 * });
 * ```
 */
export function useWebSocket(options: UseWebSocketOptions): UseWebSocketReturn {
  const {
    batchId,
    enabled = true,
    autoReconnect = true,
    maxReconnectAttempts = 10,
    reconnectBaseDelay = 1000,
    maxReconnectDelay = 30000,
    onEvent,
    onStateChange,
    onError,
    schedule,
  } = options

  // State
  const [connectionState, setConnectionState] = useState<ConnectionState>('disconnected')
  const [events, setEvents] = useState<BatchEvent[]>([])
  const [lastEvent, setLastEvent] = useState<BatchEvent | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [reconnectAttempt, setReconnectAttempt] = useState(0)

  // Start clean as soon as a different subscription is requested, so the state
  // and events of the previous one are never shown under the new one.
  const [subscription, setSubscription] = useState({ batchId, enabled })
  if (subscription.batchId !== batchId || subscription.enabled !== enabled) {
    setSubscription({ batchId, enabled })
    setConnectionState('disconnected')
    setReconnectAttempt(0)
    setError(null)
    if (subscription.batchId !== batchId) {
      setEvents([])
      setLastEvent(null)
    }
  }

  // The socket in use. Handlers of any other socket are ignored, so replacing or
  // clearing this ref is enough to silence a socket that is still closing.
  const wsRef = useRef<WebSocket | null>(null)
  // Gives up a connection that is still waiting to be opened
  const giveUpRef = useRef<(() => void) | null>(null)
  const reconnectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pingIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const lastEventIdRef = useRef<string | null>(null)
  const lastSequenceRef = useRef(0)
  const connectRef = useRef<() => void>(() => {})
  // Failed attempts since the last good connection. Socket handlers outlive the
  // render that created them, so they must read this and not reconnectAttempt.
  const attemptRef = useRef(0)

  // Latest options, for the same reason.
  const optionsRef = useRef({
    autoReconnect,
    maxReconnectAttempts,
    reconnectBaseDelay,
    maxReconnectDelay,
    onEvent,
    onStateChange,
    onError,
    schedule,
  })
  useEffect(() => {
    optionsRef.current = {
      autoReconnect,
      maxReconnectAttempts,
      reconnectBaseDelay,
      maxReconnectDelay,
      onEvent,
      onStateChange,
      onError,
      schedule,
    }
  })

  // Update connection state with callback
  const updateConnectionState = useCallback((state: ConnectionState) => {
    setConnectionState(state)
    optionsRef.current.onStateChange?.(state)
  }, [])

  const updateAttempt = useCallback((attempt: number) => {
    attemptRef.current = attempt
    setReconnectAttempt(attempt)
  }, [])

  // Build WebSocket URL
  const buildWsUrl = useCallback((): string => {
    let url = wsUrl(`/ws/batch/${batchId}`)

    const params = new URLSearchParams()
    if (lastEventIdRef.current) {
      params.set('last_event_id', lastEventIdRef.current)
    }

    const queryString = params.toString()
    if (queryString) {
      url += `?${queryString}`
    }

    return url
  }, [batchId])

  // Stop ping interval
  const stopPingInterval = useCallback(() => {
    if (pingIntervalRef.current) {
      clearInterval(pingIntervalRef.current)
      pingIntervalRef.current = null
    }
  }, [])

  // Drop the current socket and anything scheduled for it. No state is written.
  const teardown = useCallback(
    (reason: string) => {
      stopPingInterval()
      giveUpRef.current?.()
      giveUpRef.current = null

      if (reconnectTimeoutRef.current) {
        clearTimeout(reconnectTimeoutRef.current)
        reconnectTimeoutRef.current = null
      }

      const ws = wsRef.current
      wsRef.current = null
      ws?.close(CLOSE_NORMAL, reason)
    },
    [stopPingInterval]
  )

  // Schedule reconnection with exponential backoff
  const scheduleReconnect = useCallback(() => {
    const { autoReconnect, maxReconnectAttempts, reconnectBaseDelay, maxReconnectDelay } =
      optionsRef.current

    if (!autoReconnect) {
      updateConnectionState('disconnected')
      return
    }

    const attempt = attemptRef.current
    if (attempt >= maxReconnectAttempts) {
      setError(`Failed to reconnect after ${maxReconnectAttempts} attempts`)
      updateConnectionState('error')
      return
    }

    const delay = reconnectBaseDelay * Math.pow(2, attempt)
    // Add jitter (0-25% of delay)
    const jitter = delay * 0.25 * Math.random()
    updateConnectionState('reconnecting')

    reconnectTimeoutRef.current = setTimeout(
      () => {
        reconnectTimeoutRef.current = null
        updateAttempt(attempt + 1)
        connectRef.current()
      },
      Math.min(delay + jitter, maxReconnectDelay)
    )
  }, [updateAttempt, updateConnectionState])

  // Open a socket and follow it
  const open = useCallback(() => {
    let ws: WebSocket
    try {
      ws = new WebSocket(buildWsUrl())
    } catch (err) {
      const failure = err instanceof Error ? err : new Error('Failed to connect')
      setError(failure.message)
      optionsRef.current.onError?.(failure)
      updateConnectionState('error')
      return
    }
    wsRef.current = ws

    const isCurrent = () => wsRef.current === ws
    let isAwaitingReply = false

    const handleSystemMessage = (message: SystemMessage) => {
      switch (message.type) {
        case 'connected':
          updateConnectionState('connected')
          updateAttempt(0)
          break
        case 'ping':
          ws.send(JSON.stringify({ type: 'pong', timestamp: Date.now() }))
          break
        case 'pong':
          // Any message proves the connection is alive; see onmessage
          break
        case 'server_restarting':
          // Server is shutting down, prepare to reconnect
          updateConnectionState('reconnecting')
          break
        case 'error':
          setError(message.message || 'Unknown error')
          optionsRef.current.onError?.(new Error(message.message || 'WebSocket error'))
          break
      }
    }

    ws.onopen = () => {
      if (!isCurrent()) return

      pingIntervalRef.current = setInterval(() => {
        // #ASSUME: Timing: a laptop waking from sleep or a dropped network can
        // leave the socket "open" for minutes without a close event.
        // #VERIFY: a ping with no message back by the next tick means it is dead.
        if (isAwaitingReply) {
          teardown('No reply to ping')
          scheduleReconnect()
          return
        }
        isAwaitingReply = true
        ws.send(JSON.stringify({ type: 'ping', timestamp: Date.now() }))
      }, PING_INTERVAL_MS)
    }

    ws.onmessage = (event: MessageEvent<string>) => {
      if (!isCurrent()) return
      isAwaitingReply = false

      let message: WebSocketMessage
      try {
        message = JSON.parse(event.data) as WebSocketMessage
      } catch (err) {
        console.error('Failed to parse WebSocket message:', err)
        return
      }

      if (isBatchEvent(message)) {
        const batchEvent = message
        if (batchEvent.sequence !== undefined) {
          if (batchEvent.sequence <= lastSequenceRef.current) return
          lastSequenceRef.current = batchEvent.sequence
        }
        // Remember the event so a reconnect can ask for the ones after it
        lastEventIdRef.current = batchEvent.event_id
        setEvents((prev) => [...prev, batchEvent])
        setLastEvent(batchEvent)
        optionsRef.current.onEvent?.(batchEvent)
      } else {
        handleSystemMessage(message)
      }
    }

    ws.onerror = () => {
      if (!isCurrent()) return
      setError('WebSocket connection error')
      optionsRef.current.onError?.(new Error('WebSocket connection error'))
    }

    ws.onclose = (event: CloseEvent) => {
      if (!isCurrent()) return
      wsRef.current = null
      stopPingInterval()

      const refusal = REFUSED_MESSAGES.get(event.code)
      if (refusal) {
        setError(refusal)
        updateConnectionState('error')
      } else if (event.code === CLOSE_NORMAL) {
        updateConnectionState('disconnected')
      } else {
        scheduleReconnect()
      }
    }
  }, [
    buildWsUrl,
    scheduleReconnect,
    stopPingInterval,
    teardown,
    updateAttempt,
    updateConnectionState,
  ])

  // Connect to WebSocket
  const connect = useCallback(() => {
    teardown('Replaced by a new connection')
    setError(null)
    updateConnectionState('connecting')

    const { schedule } = optionsRef.current
    if (schedule) giveUpRef.current = schedule(open)
    else open()
  }, [open, teardown, updateConnectionState])

  // Disconnect from WebSocket
  const disconnect = useCallback(() => {
    teardown('Manual disconnect')
    updateConnectionState('disconnected')
    updateAttempt(0)
  }, [teardown, updateAttempt, updateConnectionState])

  // Clear events
  const clearEvents = useCallback(() => {
    setEvents([])
    setLastEvent(null)
    lastEventIdRef.current = null
  }, [])

  // connect and scheduleReconnect call each other, so one goes through a ref
  useEffect(() => {
    connectRef.current = connect
  }, [connect])

  // Event IDs and numbers belong to one batch, so forget those of another batch
  useEffect(() => {
    lastEventIdRef.current = null
    lastSequenceRef.current = 0
  }, [batchId])

  // Hold a connection while enabled. connect changes with the batch.
  useEffect(() => {
    if (!enabled) return

    attemptRef.current = 0
    // Subscribing to the WebSocket on mount is the canonical effect use case.
    // connect() synchronously sets connectionState to 'connecting' so the UI
    // reflects the attempt immediately; that intentional state write is what
    // react-hooks/set-state-in-effect (new in eslint-plugin-react-hooks v7)
    // flags here. Deferring the call would only add first-paint latency.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    connect()

    return () => teardown('No longer needed')
  }, [enabled, connect, teardown])

  return {
    connectionState,
    events,
    lastEvent,
    error,
    connect,
    disconnect,
    clearEvents,
    reconnectAttempt,
  }
}
