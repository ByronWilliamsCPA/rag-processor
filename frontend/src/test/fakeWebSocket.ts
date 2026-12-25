/**
 * Controllable stand-in for the browser WebSocket.
 *
 * It copies the browser behaviour the hook depends on: `close()` is
 * asynchronous, the close event reports 1006 when the socket never opened, and
 * `send()` throws while the socket is still connecting.
 */

import { vi } from 'vitest'

export class FakeWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3

  static instances: FakeWebSocket[] = []

  /** Replace the global WebSocket and forget earlier sockets. */
  static install(): void {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
  }

  /** The most recently created socket. */
  static get latest(): FakeWebSocket {
    const socket = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
    if (!socket) throw new Error('No WebSocket was opened')
    return socket
  }

  /** Sockets that are open or still opening. */
  static get live(): FakeWebSocket[] {
    return FakeWebSocket.instances.filter((socket) => socket.readyState < FakeWebSocket.CLOSING)
  }

  readyState = FakeWebSocket.CONNECTING
  sent: Array<Record<string, unknown>> = []
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  onerror: (() => void) | null = null
  onclose: ((event: { code: number }) => void) | null = null
  readonly url: string
  /** When the page opened it, on the clock of performance.now() */
  readonly createdAt = performance.now()

  constructor(url: string | URL) {
    this.url = String(url)
    FakeWebSocket.instances.push(this)
  }

  send(data: string): void {
    if (this.readyState === FakeWebSocket.CONNECTING) {
      throw new DOMException('Still in CONNECTING state', 'InvalidStateError')
    }
    this.sent.push(JSON.parse(data) as Record<string, unknown>)
  }

  close(code = 1005): void {
    if (this.readyState >= FakeWebSocket.CLOSING) return
    const reported = this.readyState === FakeWebSocket.CONNECTING ? 1006 : code
    this.readyState = FakeWebSocket.CLOSING
    setTimeout(() => {
      this.readyState = FakeWebSocket.CLOSED
      this.onclose?.({ code: reported })
    }, 0)
  }

  /** The handshake succeeds. */
  open(): void {
    this.readyState = FakeWebSocket.OPEN
    this.onopen?.()
  }

  /** The handshake succeeds and the server confirms the subscription. */
  accept(): void {
    this.open()
    this.receive({ type: 'connected' })
  }

  /** Server sends a message. */
  receive(message: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify(message) })
  }

  /** The connection ends without the page asking for it. */
  drop(code = 1006): void {
    this.readyState = FakeWebSocket.CLOSED
    this.onclose?.({ code })
  }
}

let nextEventId = 0

/** Build a batch event as the backend sends it. */
export function batchEvent(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  nextEventId += 1
  return {
    event_id: `event-${nextEventId}`,
    event_type: 'job_completed',
    batch_id: 'batch-1',
    job_id: 'job-1',
    status: 'completed',
    message: '',
    data: {},
    timestamp: '2026-12-25T10:00:00+00:00',
    ...overrides,
  }
}
