/**
 * How often the status panels of one page ask, and how soon they show a change.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { BatchStatusPanel } from '@/components/BatchStatusPanel'
import { batch, failedJob, job } from './batchFixtures'
import { batchEvent, FakeWebSocket } from './fakeWebSocket'
import { mockApi, restoreApi, type MockReply } from './mockApi'
import type { BatchJob } from '@/types/batch'

const SECOND = 1000
const MINUTE = 60 * SECOND
/** Most requests a page may send in a minute, of the server's 60 */
const BUDGET = 45
const GET_BATCH = 'GET /api/v1/batch/batch-1'

async function advance(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms))
}

/** The most of these times that fall within any stretch of this length. */
function busiest(times: number[], length: number): number {
  const sorted = [...times].sort((a, b) => a - b)
  return Math.max(
    ...sorted.map((start, index) => {
      return sorted.slice(index).filter((time) => time - start < length).length
    })
  )
}

interface Page {
  /** The files of a batch, where they are not the one that is answered below */
  jobs?: (batchId: string) => BatchJob[]
  /** Answers to other requests */
  routes?: Record<string, () => MockReply>
}

/**
 * Open a page with many panels. Returns when each status request went out, by
 * batch. The job of a batch in `finished` is answered as completed.
 */
function openPanels(
  count: number,
  finished = new Set<string>(),
  page: Page = {}
): Map<string, number[]> {
  const asked = new Map<string, number[]>()
  const routes = Array.from({ length: count }, (_, index) => {
    const id = `batch-${index + 1}`
    asked.set(id, [])
    const answer = () => {
      asked.get(id)!.push(performance.now())
      const status = finished.has(id) ? 'completed' : 'processing'
      return { body: batch(page.jobs?.(id) ?? [job({ status })], { batch_id: id }) }
    }
    return [`GET /api/v1/batch/${id}`, answer] as const
  })
  mockApi({ ...Object.fromEntries(routes), ...page.routes })
  render(
    <>
      {[...asked.keys()].map((id) => (
        <BatchStatusPanel key={id} batchId={id} />
      ))}
    </>
  )
  return asked
}

// Minutes of fake time with many updates take some seconds of real time
describe('the pace of the status panels', { timeout: 30_000 }, () => {
  beforeEach(() => {
    vi.useFakeTimers()
    FakeWebSocket.install()
    vi.spyOn(Math, 'random').mockReturnValue(0) // no jitter
  })

  afterEach(() => {
    restoreApi()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('shows several panels that open at once within a few seconds', async () => {
    openPanels(12)
    await advance(SECOND / 2)
    expect(screen.getAllByText('0 of 1 finished')).toHaveLength(5)

    await advance(2 * SECOND)
    expect(screen.getAllByText('0 of 1 finished')).toHaveLength(12)
  })

  it('asks about a change before the panels that have no news', async () => {
    const finished = new Set<string>()
    openPanels(12, finished)
    let accepted = 0
    for (let time = 0; time < 10 * SECOND; time += SECOND / 2) {
      act(() => {
        for (const socket of FakeWebSocket.instances.slice(accepted)) socket.accept()
        accepted = FakeWebSocket.instances.length
      })
      await advance(SECOND / 2)
    }
    // Others are still waiting to open their sockets, or to poll
    expect(FakeWebSocket.instances.length).toBeLessThan(12)

    finished.add('batch-1')
    const first = FakeWebSocket.instances.find((socket) => socket.url.endsWith('/batch-1'))!
    act(() => first.receive(batchEvent()))
    await advance(2 * SECOND)

    expect(screen.getByText('1 of 1 finished')).toBeInTheDocument()
  })

  it.each([
    ['the sockets work and events never pause', 'work'],
    ['every socket fails to connect', 'fail'],
    ['the server refuses every socket', 'refused'],
  ])('stays within the budget with 20 panels when %s', async (_, sockets) => {
    const asked = openPanels(20)
    let handled = 0

    for (let time = 0; time < 2 * MINUTE; time += SECOND / 2) {
      act(() => {
        for (const socket of FakeWebSocket.instances.slice(handled)) {
          if (sockets === 'work') socket.accept()
          else socket.drop(sockets === 'fail' ? 1006 : 4401)
        }
        handled = FakeWebSocket.instances.length
        for (const socket of FakeWebSocket.live) {
          if (socket.readyState === FakeWebSocket.OPEN) socket.receive(batchEvent())
        }
      })
      await advance(SECOND / 2)
    }

    const requests = [...asked.values()].flat()
    // A new socket is a request to the server, too
    const all = [...requests, ...FakeWebSocket.instances.map((socket) => socket.createdAt)]
    expect(busiest(all, MINUTE)).toBeLessThanOrEqual(BUDGET)
    expect(busiest(all, SECOND)).toBeLessThanOrEqual(5)
    // Nearly all of the budget is used, and every panel gets its turn
    expect(all.length).toBeGreaterThanOrEqual(80)
    const third = performance.now() - MINUTE
    for (const times of asked.values()) {
      expect(times.filter((time) => time > third).length).toBeGreaterThanOrEqual(1)
    }
  })

  it('asks at once after a retry, though the panels use all they may', async () => {
    let retriedAt = 0
    const asked = openPanels(20, new Set(), {
      // Also lists a failed file for the second panel
      jobs: (id) => (id === 'batch-2' ? [failedJob(), job({ job_id: 'job-2' })] : [job()]),
      routes: {
        'POST /api/v1/batch/job/job-1/retry': () => {
          retriedAt = performance.now()
          return { status: 202, body: job({ batch_id: 'batch-2' }) }
        },
      },
    })

    let accepted = 0
    // By now the first panel's events have filled what the panels may ask
    for (let time = 0; time < 45 * SECOND; time += SECOND / 2) {
      act(() => {
        for (const socket of FakeWebSocket.instances.slice(accepted)) socket.accept()
        accepted = FakeWebSocket.instances.length
        for (const socket of FakeWebSocket.live) {
          if (socket.url.endsWith('/batch-1')) socket.receive(batchEvent())
          else if (socket.sent.length > 0) socket.receive({ type: 'pong' })
        }
      })
      await advance(SECOND / 2)
    }
    fireEvent.click(screen.getByRole('button', { name: 'Retry report.pdf' }))
    await advance(SECOND)

    expect(retriedAt).toBeGreaterThan(0)
    expect(asked.get('batch-2')!.filter((time) => time >= retriedAt)).toHaveLength(1)
  })

  it('shows each change within 2 seconds when events never pause', async () => {
    const LATENCY = 400
    let finished = 0
    const jobs = () =>
      Array.from({ length: 60 }, (_, index) =>
        job({ job_id: `job-${index}`, status: index < finished ? 'completed' : 'processing' })
      )
    mockApi({
      [GET_BATCH]: () => {
        // As the batch was when the request arrived, the slowest case
        const answer: MockReply = { body: batch(jobs()) }
        return new Promise((resolve) => setTimeout(() => resolve(answer), LATENCY))
      },
    })
    render(<BatchStatusPanel batchId="batch-1" />)
    await advance(LATENCY)
    act(() => FakeWebSocket.latest.accept())

    const status = screen.getByRole('status')
    const changedAt: number[] = []
    const delays: number[] = []
    // Past the first minute, which is where the budget is fullest
    for (let time = 0; time < 1.5 * MINUTE; time += 50) {
      // A change now and then, at every offset from the requests
      if (time % 1650 === 0) {
        finished += 1
        changedAt.push(performance.now())
      }
      if (time % 100 === 0) act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(50)
      const shown = Number(status.textContent!.split(' ')[0])
      while (delays.length < shown) delays.push(performance.now() - changedAt[delays.length])
    }

    expect(delays.length).toBeGreaterThan(50)
    expect(Math.max(...delays)).toBeLessThan(2 * SECOND)
  })

  it('waits as long as a 429 says before asking again', async () => {
    let reply: MockReply = { body: batch([job()]) }
    const requests = mockApi({ [GET_BATCH]: () => reply })
    render(<BatchStatusPanel batchId="batch-1" />)
    await advance(0)

    reply = { status: 429, headers: { 'retry-after': '30' } }
    await advance(5 * SECOND)
    expect(requests).toHaveLength(2)
    expect(screen.getByRole('alert')).toHaveTextContent('Too many requests')
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument()

    reply = { body: batch([job()]) }
    await advance(29 * SECOND)
    expect(requests).toHaveLength(2)
    expect(FakeWebSocket.instances).toHaveLength(1)
    await advance(SECOND)
    expect(requests).toHaveLength(3)
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('slows the panels down when a download is refused', async () => {
    const requests = mockApi({
      [GET_BATCH]: { body: batch([job({ status: 'completed', has_result: true }), job()]) },
      'GET /api/v1/batch/batch-1/results': { status: 429, headers: { 'retry-after': '20' } },
    })
    render(<BatchStatusPanel batchId="batch-1" />)
    await advance(0)

    fireEvent.click(screen.getByRole('button', { name: 'Download all (ZIP)' }))
    await advance(19 * SECOND)
    expect(requests.filter((request) => request.path.endsWith('batch-1'))).toHaveLength(1)

    await advance(2 * SECOND)
    expect(requests.filter((request) => request.path.endsWith('batch-1'))).toHaveLength(2)
  })
})
