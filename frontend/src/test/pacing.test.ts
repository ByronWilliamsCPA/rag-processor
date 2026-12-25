import axios from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PACE_MS, pacedTask, waitForTurn, type Urgency } from '@/lib/pacing'
import { mockApi, restoreApi, type MockReply } from './mockApi'

const SECOND = 1000

function advance(ms: number) {
  return vi.advanceTimersByTimeAsync(ms)
}

/** Ask for turns, and note when each one came. */
function ask(count: number, urgency: Urgency = 'routine'): number[] {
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
    const routine = ask(1)
    const urgent = ask(1, 'now')
    await advance(2 * SECOND)

    expect(urgent).toEqual([0])
    expect(routine).toEqual([1500])
  })

  it('serves news before the routine checks that were asked for earlier', async () => {
    ask(4)
    const routine = ask(2)
    const news = ask(1, 'news')
    await advance(10 * SECOND)

    expect(news).toEqual([1500])
    expect(routine).toEqual([3000, 4500])
  })

  it('lets news and routine checks take turns while both wait', async () => {
    ask(4)
    const routine = ask(2)
    const news = ask(4, 'news')
    await advance(20 * SECOND)

    expect(news).toEqual([1500, 4500, 7500, 9000])
    expect(routine).toEqual([3000, 6000])
  })

  it('leaves five turns of each minute for news and for users', async () => {
    const routine = ask(60)
    await advance(59 * SECOND)
    expect(routine).toHaveLength(40)

    expect(ask(1, 'news')).toEqual([0])
    await advance(SECOND)
    expect(routine.length).toBeGreaterThan(40)
  })

  it('keeps two turns of each minute for a user, however much news there is', async () => {
    ask(40, 'now')
    await advance(10 * SECOND)
    const news = ask(10, 'news')
    await advance(40 * SECOND)
    expect(news).toHaveLength(3)

    expect(ask(2, 'now')).toEqual([0, 0])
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
    const routine = ask(2)

    await advance(seconds * SECOND - 1)
    expect([...urgent, ...routine]).toEqual([])

    await advance(1)
    expect(urgent).toHaveLength(1)
    // One at a time afterwards, not a burst
    expect(routine).toHaveLength(0)
    await advance(3 * SECOND)
    expect(routine).toHaveLength(2)
  })

  it.each(['86400', 'Infinity', '1e12'])(
    'asks again after 5 minutes when told to wait %s seconds',
    async (seconds) => {
      await refuse({ headers: { 'retry-after': seconds } })
      const urgent = ask(1, 'now')

      await advance(5 * 60 * SECOND - 1)
      expect(urgent).toEqual([])
      await advance(1)
      expect(urgent).toHaveLength(1)
    }
  )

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
    task.ask('routine')
    task.ask('routine')
    task.ask('routine')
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
    task.ask('routine')
    task.ask('routine')
    expect(runs()).toBe(0)

    task.ask('now')
    expect(runs()).toBe(1)
    await advance(10 * SECOND)
    expect(runs()).toBe(1)
  })

  it('moves up when there is news while it waits for a routine check', async () => {
    ask(4)
    const other = ask(2)
    const { task, runs } = slowTask()
    task.poll()
    task.ask('news')
    await advance(PACE_MS)

    expect(runs()).toBe(1)
    expect(other).toEqual([])
  })

  it('takes news in the order it came, not the order of the checks before it', async () => {
    ask(4)
    const order: string[] = []
    const first = pacedTask(async () => void order.push('first'))
    const second = pacedTask(async () => void order.push('second'))
    first.poll()
    second.poll()
    second.ask('news')
    first.ask('news')
    await advance(10 * SECOND)

    expect(order).toEqual(['second', 'first'])
  })

  it('drops what is waiting when cancelled, and can be asked again', async () => {
    ask(4)
    const { task, runs } = slowTask()
    task.ask('routine')
    task.cancel()
    await advance(10 * SECOND)
    expect(runs()).toBe(0)

    task.ask('routine')
    expect(runs()).toBe(1)
  })
})
