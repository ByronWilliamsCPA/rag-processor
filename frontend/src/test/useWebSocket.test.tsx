import { StrictMode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useWebSocket, type UseWebSocketOptions } from '@/hooks/useWebSocket'
import { batchEvent, FakeWebSocket } from './fakeWebSocket'

const SECOND = 1000

function advance(ms: number) {
  act(() => {
    vi.advanceTimersByTime(ms)
  })
}

function render(options: Partial<UseWebSocketOptions> = {}) {
  return renderHook((props: UseWebSocketOptions) => useWebSocket(props), {
    initialProps: { batchId: 'batch-1', ...options },
  })
}

describe('useWebSocket', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(Math, 'random').mockReturnValue(0) // no jitter
    FakeWebSocket.install()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('subscribes to the batch and collects its events', () => {
    const onEvent = vi.fn()
    const { result } = render({ onEvent })
    expect(FakeWebSocket.latest.url).toContain('/ws/batch/batch-1')

    act(() => FakeWebSocket.latest.accept())
    expect(result.current.connectionState).toBe('connected')

    act(() => FakeWebSocket.latest.receive(batchEvent({ event_id: 'e1' })))
    expect(result.current.events.map((event) => event.event_id)).toEqual(['e1'])
    expect(result.current.lastEvent?.event_id).toBe('e1')
    expect(onEvent).toHaveBeenCalledTimes(1)
  })

  it('asks for missed events when it reconnects', () => {
    render()
    act(() => FakeWebSocket.latest.accept())
    act(() => FakeWebSocket.latest.receive(batchEvent({ event_id: 'e7' })))
    act(() => FakeWebSocket.latest.drop())
    advance(SECOND)

    expect(FakeWebSocket.instances).toHaveLength(2)
    expect(FakeWebSocket.latest.url).toContain('last_event_id=e7')
  })

  describe('reconnecting', () => {
    it('waits longer after each failed attempt', () => {
      render()
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(2)

      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(2)
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(3)
    })

    it('starts again from the shortest wait after a successful reconnect', () => {
      render()
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      act(() => FakeWebSocket.latest.drop())
      advance(2 * SECOND)
      act(() => FakeWebSocket.latest.accept())
      expect(FakeWebSocket.instances).toHaveLength(3)

      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(4)
    })

    it('keeps reconnecting after the last allowed attempt succeeded', () => {
      const { result } = render({ maxReconnectAttempts: 1 })
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      act(() => FakeWebSocket.latest.accept())

      act(() => FakeWebSocket.latest.drop())
      expect(result.current.connectionState).toBe('reconnecting')
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(3)
    })

    it('gives up after the maximum number of failed attempts', () => {
      const { result } = render({ maxReconnectAttempts: 2 })
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      act(() => FakeWebSocket.latest.drop())
      advance(2 * SECOND)
      act(() => FakeWebSocket.latest.drop())
      advance(60 * SECOND)

      expect(FakeWebSocket.instances).toHaveLength(3)
      expect(result.current.connectionState).toBe('error')
    })

    it.each([
      [4401, 'not signed in'],
      [4404, 'no such batch'],
      [1008, 'refused'],
    ])('does not retry after close code %i (%s)', (code) => {
      const { result } = render()
      act(() => {
        FakeWebSocket.latest.open() // accepted first, then closed
        FakeWebSocket.latest.drop(code)
      })
      advance(60 * SECOND)

      expect(FakeWebSocket.instances).toHaveLength(1)
      expect(result.current.connectionState).toBe('error')
      expect(result.current.error).not.toBeNull()
    })

    it('reconnects when the server is going away (1001)', () => {
      render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.drop(1001))
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(2)
    })

    it('does not reconnect after a normal close (1000)', () => {
      const { result } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.drop(1000))
      advance(60 * SECOND)
      expect(FakeWebSocket.instances).toHaveLength(1)
      expect(result.current.connectionState).toBe('disconnected')
    })
  })

  it('calls the current onEvent, not the one from when the socket opened', () => {
    const first = vi.fn()
    const second = vi.fn()
    const { rerender } = render({ onEvent: first })
    act(() => FakeWebSocket.latest.accept())

    rerender({ batchId: 'batch-1', onEvent: second })
    act(() => FakeWebSocket.latest.receive(batchEvent()))

    expect(first).not.toHaveBeenCalled()
    expect(second).toHaveBeenCalledTimes(1)
  })

  it('reports nothing after unmount', () => {
    const onStateChange = vi.fn()
    const onEvent = vi.fn()
    const { unmount } = render({ onStateChange, onEvent })
    act(() => FakeWebSocket.latest.accept())
    unmount()
    onStateChange.mockClear()

    FakeWebSocket.latest.receive(batchEvent())
    advance(60 * SECOND)

    expect(onStateChange).not.toHaveBeenCalled()
    expect(onEvent).not.toHaveBeenCalled()
    expect(FakeWebSocket.live).toHaveLength(0)
    expect(FakeWebSocket.instances).toHaveLength(1)
  })

  it('keeps one stable connection under StrictMode', () => {
    const { result } = renderHook(() => useWebSocket({ batchId: 'batch-1' }), {
      wrapper: StrictMode,
    })
    const opened = FakeWebSocket.instances.length
    act(() => FakeWebSocket.latest.accept())
    advance(20 * SECOND)

    expect(FakeWebSocket.instances).toHaveLength(opened)
    expect(FakeWebSocket.live).toHaveLength(1)
    expect(result.current.connectionState).toBe('connected')
  })

  describe('when turned off and on', () => {
    it('opens nothing while disabled', () => {
      const { result } = render({ enabled: false })
      advance(60 * SECOND)
      expect(FakeWebSocket.instances).toHaveLength(0)
      expect(result.current.connectionState).toBe('disconnected')
    })

    it('closes when disabled and catches up on events when enabled again', () => {
      const { result, rerender } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent({ event_id: 'e3' })))

      rerender({ batchId: 'batch-1', enabled: false })
      advance(60 * SECOND)
      expect(FakeWebSocket.live).toHaveLength(0)
      expect(result.current.connectionState).toBe('disconnected')

      rerender({ batchId: 'batch-1', enabled: true })
      expect(FakeWebSocket.live).toHaveLength(1)
      expect(FakeWebSocket.latest.url).toContain('last_event_id=e3')
    })

    it('still reconnects when it was turned off in the middle of reconnecting', () => {
      const { rerender } = render()
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      rerender({ batchId: 'batch-1', enabled: false })
      rerender({ batchId: 'batch-1', enabled: true })
      const opened = FakeWebSocket.instances.length

      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(opened + 1)
    })
  })

  describe('when the batch changes', () => {
    it('forgets the previous batch', () => {
      const { result, rerender } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent({ event_id: 'old-event' })))

      rerender({ batchId: 'batch-2' })

      expect(FakeWebSocket.latest.url).toContain('/ws/batch/batch-2')
      expect(FakeWebSocket.latest.url).not.toContain('last_event_id')
      expect(result.current.events).toEqual([])
      expect(result.current.lastEvent).toBeNull()
    })

    it('ignores the previous socket when it finally closes', () => {
      const { result, rerender } = render()
      act(() => FakeWebSocket.latest.accept())

      rerender({ batchId: 'batch-2' })
      act(() => FakeWebSocket.latest.accept())
      advance(10)

      expect(result.current.connectionState).toBe('connected')
      expect(FakeWebSocket.live).toHaveLength(1)
    })
  })

  describe('event order', () => {
    it('ignores an event that is not newer than the last one', () => {
      const onEvent = vi.fn()
      const { result } = render({ onEvent })
      act(() => FakeWebSocket.latest.accept())
      act(() => {
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e1', sequence: 1 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e3', sequence: 3 }))
      })

      expect(result.current.events.map((event) => event.event_id)).toEqual(['e2', 'e3'])
      expect(result.current.lastEvent?.event_id).toBe('e3')
      expect(onEvent).toHaveBeenCalledTimes(2)
    })

    it('does not count an ignored event as the last one seen', () => {
      render()
      act(() => FakeWebSocket.latest.accept())
      act(() => {
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e1', sequence: 1 }))
      })
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)

      expect(FakeWebSocket.latest.url).toContain('last_event_id=e2')
    })

    it('ignores events that are sent again after a reconnect', () => {
      const { result } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 })))
      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      act(() => FakeWebSocket.latest.accept())
      act(() => {
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e1', sequence: 1 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e3', sequence: 3 }))
      })

      expect(result.current.events.map((event) => event.event_id)).toEqual(['e2', 'e3'])
    })

    it('accepts events without a number and keeps counting', () => {
      const { result } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => {
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e2', sequence: 2 }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'unnumbered' }))
        FakeWebSocket.latest.receive(batchEvent({ event_id: 'e1', sequence: 1 }))
      })

      expect(result.current.events.map((event) => event.event_id)).toEqual(['e2', 'unnumbered'])
    })

    it('counts from the start again for another batch', () => {
      const { result, rerender } = render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent({ sequence: 9 })))

      rerender({ batchId: 'batch-2' })
      act(() => FakeWebSocket.latest.accept())
      act(() =>
        FakeWebSocket.latest.receive(
          batchEvent({ event_id: 'first', batch_id: 'batch-2', sequence: 1 })
        )
      )

      expect(result.current.events.map((event) => event.event_id)).toEqual(['first'])
    })
  })

  describe('when the caller paces the connections', () => {
    /** Keeps each attempt until the test lets it go ahead. */
    function pacer() {
      const waiting = new Set<() => void>()
      const schedule = (open: () => void) => {
        waiting.add(open)
        return () => {
          waiting.delete(open)
        }
      }
      const letThrough = () =>
        act(() => {
          for (const open of waiting) {
            waiting.delete(open)
            open()
          }
        })
      return { schedule, waiting, letThrough }
    }

    it('opens each socket, the first and every new one, only when told to', () => {
      const { schedule, waiting, letThrough } = pacer()
      const { result } = render({ schedule })
      expect(FakeWebSocket.instances).toHaveLength(0)
      expect(result.current.connectionState).toBe('connecting')

      letThrough()
      expect(FakeWebSocket.instances).toHaveLength(1)

      act(() => FakeWebSocket.latest.drop())
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(1)
      expect(waiting.size).toBe(1)
      letThrough()
      expect(FakeWebSocket.instances).toHaveLength(2)
    })

    it.each(['disabled', 'unmounted'])('gives up the waiting attempt when %s', (how) => {
      const { schedule, waiting } = pacer()
      const { rerender, unmount } = render({ schedule })
      expect(waiting.size).toBe(1)

      if (how === 'disabled') rerender({ batchId: 'batch-1', schedule, enabled: false })
      else unmount()

      expect(waiting.size).toBe(0)
    })
  })

  describe('keepalive', () => {
    it('answers a server ping with a pong', () => {
      render()
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive({ type: 'ping' }))
      expect(FakeWebSocket.latest.sent).toEqual([
        { type: 'pong', timestamp: expect.any(Number) as number },
      ])
    })

    it('replaces a connection on which the server has gone silent', () => {
      const { result } = render()
      act(() => FakeWebSocket.latest.accept())
      advance(25 * SECOND)
      expect(FakeWebSocket.latest.sent).toEqual([
        { type: 'ping', timestamp: expect.any(Number) as number },
      ])

      advance(25 * SECOND)
      expect(result.current.connectionState).toBe('reconnecting')
      advance(SECOND)
      expect(FakeWebSocket.instances).toHaveLength(2)
    })

    it('keeps a quiet connection whose pings are answered', () => {
      render()
      act(() => FakeWebSocket.latest.accept())
      for (let i = 0; i < 4; i += 1) {
        advance(25 * SECOND)
        act(() => FakeWebSocket.latest.receive({ type: 'pong' }))
      }
      expect(FakeWebSocket.instances).toHaveLength(1)
    })
  })
})
