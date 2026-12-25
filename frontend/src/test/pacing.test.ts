import axios from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { pacedTask, waitForTurn, type Urgency } from '@/lib/pacing'
import { mockApi, restoreApi, type MockReply } from './mockApi'

const SECOND = 1000

function advance(ms: number) {
  return vi.advanceTimersByTimeAsync(ms)
}

/** Ask for turns, and note when each one came. */
function ask(count: number, urgency: Urgency = 'paced'): number[] {
  const taken: number[] = []
  const start = performance.now()
  for (let i = 0; i < count; i += 1) {
    waitForTurn(() => taken.push(performance.now() - start), urgency)
  }
  return taken
}

describe('turns', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('hands out four at once, then one every 1.5 seconds', async () => {
    const taken = ask(7)
    await advance(10 * SECOND)

    expect(taken).toEqual([0, 0, 0, 0, 1500, 3000, 4500])
  })

  it('fills the burst again while nothing is asked', async () => {
    ask(4)
    await advance(6 * SECOND)

    expect(ask(5)).toEqual([0, 0, 0, 0])
  })

  it('hands out five a second to what a user waits for', async () => {
    const taken = ask(12, 'now')
    await advance(10 * SECOND)

    expect(taken).toEqual([0, 0, 0, 0, 0, 1000, 1000, 1000, 1000, 1000, 2000, 2000])
  })

  it('never hands out more than 45 in a minute', async () => {
    const taken = ask(100, 'now')
    await advance(59 * SECOND)
    expect(taken).toHaveLength(45)

    await advance(SECOND)
    expect(taken).toHaveLength(50)
  })

  it('serves what a user waits for before what was asked earlier', async () => {
    ask(4)
    const paced = ask(1)
    const urgent = ask(1, 'now')
    await advance(2 * SECOND)

    expect(urgent).toEqual([0])
    expect(paced).toEqual([1500])
  })

  it('gives up a turn that is no longer wanted', async () => {
    ask(4)
    const take = vi.fn()
    const giveUp = waitForTurn(take)
    const next = ask(1)
    giveUp()
    await advance(10 * SECOND)

    expect(take).not.toHaveBeenCalled()
    expect(next).toEqual([1500])
  })
})

describe('after a 429', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    restoreApi()
    vi.useRealTimers()
  })

  async function refuse(reply: MockReply) {
    mockApi({ 'GET /x': { status: 429, ...reply } })
    await expect(axios.get('/x')).rejects.toThrow()
  }

  it.each([
    ['the header says', { headers: { 'retry-after': '7' } }, 7],
    ['the body says, when the header cannot be read', { body: { retry_after: 9 } }, 9],
    ['a minute when nothing says how long', {}, 60],
    ['a minute for an answer that is a page', { body: '<h1>Too many requests</h1>' }, 60],
  ])('hands out no turn for as long as %s', async (_, reply, seconds) => {
    await refuse(reply)
    const urgent = ask(1, 'now')
    const paced = ask(2)

    await advance(seconds * SECOND - 1)
    expect([...urgent, ...paced]).toEqual([])

    await advance(1)
    expect(urgent).toHaveLength(1)
    // One at a time afterwards, not a burst
    expect(paced).toHaveLength(0)
    await advance(3 * SECOND)
    expect(paced).toHaveLength(2)
  })

  it('leaves other refusals alone', async () => {
    mockApi({ 'GET /x': { status: 503, headers: { 'retry-after': '7' } } })
    await expect(axios.get('/x')).rejects.toThrow()

    expect(ask(1)).toEqual([0])
  })
})

describe('a paced task', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  /** A task that runs until it is told to finish. */
  function slowTask() {
    const finish: Array<() => void> = []
    const task = pacedTask(() => new Promise<void>((resolve) => finish.push(resolve)))
    return { task, finish, runs: () => finish.length }
  }

  it('runs once more after a run during which it was asked again', async () => {
    const { task, finish, runs } = slowTask()
    task.ask('paced')
    task.ask('paced')
    task.ask('paced')
    expect(runs()).toBe(1)

    finish[0]()
    await advance(0)
    expect(runs()).toBe(2)
    finish[1]()
    await advance(10 * SECOND)
    expect(runs()).toBe(2)
  })

  it('is not asked again by a poll while a run is going on or waiting', async () => {
    const { task, finish, runs } = slowTask()
    task.poll()
    task.poll()
    finish[0]()
    await advance(10 * SECOND)

    expect(runs()).toBe(1)
  })

  it('waits for one turn only, and no longer once a user waits for it', async () => {
    ask(4)
    const { task, runs } = slowTask()
    task.ask('paced')
    task.ask('paced')
    expect(runs()).toBe(0)

    task.ask('now')
    expect(runs()).toBe(1)
    await advance(10 * SECOND)
    expect(runs()).toBe(1)
  })

  it('drops what is waiting when cancelled, and can be asked again', async () => {
    ask(4)
    const { task, runs } = slowTask()
    task.ask('paced')
    task.cancel()
    await advance(10 * SECOND)
    expect(runs()).toBe(0)

    task.ask('paced')
    expect(runs()).toBe(1)
  })
})
