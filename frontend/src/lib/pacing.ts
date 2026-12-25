/**
 * One pace for the status requests of the whole page.
 *
 * The server allows each address 60 requests a minute and 10 a second, and
 * counts a new WebSocket connection as a request (see
 * src/rag_processor/middleware/security.py). So every status panel waits for a
 * turn here before it asks for its status or opens its socket:
 *
 * - at most MAX_PER_MINUTE turns in any 60 seconds, however many panels are
 *   open, which leaves the rest for uploads, downloads and the page's other
 *   requests (health checks are not counted by the server), and at most
 *   MAX_PER_SECOND in any second;
 * - spread out: up to BURST at once, then one every PACE_MS;
 * - a turn that a user is waiting for ('now') does not wait to be spread out,
 *   only for the two limits, and goes before the others;
 * - after a 429 on any request of the page, no turn for as long as the server
 *   asks.
 *
 * Other tabs, and other people behind the same address, count against the same
 * limit without being seen here. The pause after a 429 is what covers them.
 */

import axios, { type AxiosResponse } from 'axios'

export const MAX_PER_MINUTE = 45
export const MAX_PER_SECOND = 5
/**
 * Short enough that one open batch whose events never pause is on screen within
 * 2 seconds, the request included.
 */
export const PACE_MS = 1500
export const BURST = 4
/** Pause after a 429 that does not say how long. The server counts a minute. */
export const DEFAULT_RETRY_AFTER_SECONDS = 60

export type Urgency = 'now' | 'paced'

interface Turn {
  urgency: Urgency
  take: () => void
}

let waiting: Turn[] = []
/** When turns were taken in the last minute, oldest first */
let takenAt: number[] = []
/** Runs ahead of the clock by PACE_MS for every turn of the current burst */
let paceAt = 0
let pausedUntil = 0
let timer: ReturnType<typeof setTimeout> | undefined

function delayFor(urgency: Urgency, now: number): number {
  takenAt = takenAt.filter((time) => now - time < 60_000)
  const delays = [pausedUntil - now]
  if (takenAt.length >= MAX_PER_MINUTE) {
    delays.push(takenAt[takenAt.length - MAX_PER_MINUTE] + 60_000 - now)
  }
  if (takenAt.length >= MAX_PER_SECOND) {
    delays.push(takenAt[takenAt.length - MAX_PER_SECOND] + 1000 - now)
  }
  if (urgency === 'paced') delays.push(paceAt - (BURST - 1) * PACE_MS - now)
  return Math.max(0, ...delays)
}

/** Hand out every turn that is due, and set a timer for the next one. */
function handOut(): void {
  while (waiting.length > 0) {
    const turn = waiting.find((other) => other.urgency === 'now') ?? waiting[0]
    const now = performance.now()
    const delay = delayFor(turn.urgency, now)
    clearTimeout(timer)
    if (delay > 0) {
      timer = setTimeout(handOut, Math.ceil(delay))
      return
    }
    waiting = waiting.filter((other) => other !== turn)
    takenAt.push(now)
    paceAt = Math.min(Math.max(paceAt, now) + PACE_MS, now + BURST * PACE_MS)
    turn.take()
  }
}

/**
 * Call `take` when it is this request's turn, which may be at once.
 *
 * @returns Gives up the place in the queue. Does nothing after the turn.
 */
export function waitForTurn(take: () => void, urgency: Urgency = 'paced'): () => void {
  const turn = { urgency, take }
  waiting.push(turn)
  handOut()
  return () => {
    waiting = waiting.filter((other) => other !== turn)
  }
}

/**
 * The status request of one panel: never two running, never two waiting.
 */
export function pacedTask(task: () => Promise<void>) {
  let waitingAs: Urgency | null = null
  let giveUp = () => {}
  let isRunning = false
  let runAgainAs: Urgency | null = null

  const run = async () => {
    waitingAs = null
    isRunning = true
    try {
      await task()
    } finally {
      isRunning = false
      const urgency = runAgainAs
      runAgainAs = null
      if (urgency) ask(urgency)
    }
  }

  /** Make sure that the task starts, or starts again, after this call. */
  function ask(urgency: Urgency): void {
    if (isRunning) {
      if (runAgainAs !== 'now') runAgainAs = urgency
    } else if (waitingAs === null || (waitingAs === 'paced' && urgency === 'now')) {
      giveUp()
      waitingAs = urgency
      giveUp = waitForTurn(() => void run(), urgency)
    }
  }

  return {
    ask,
    /** Ask unless a run is already waiting or going on, which does as well. */
    poll(): void {
      if (!isRunning && waitingAs === null) ask('paced')
    },
    /** Drop what is waiting. A run that has started goes on. */
    cancel(): void {
      giveUp()
      waitingAs = null
      runAgainAs = null
    },
  }
}

/** Hand out no turns for this long. */
function pause(ms: number): void {
  pausedUntil = Math.max(pausedUntil, performance.now() + ms)
  // No burst when it ends: the server may still be counting what was sent before
  paceAt = Math.max(paceAt, pausedUntil + (BURST - 1) * PACE_MS)
  handOut()
}

function retryAfterSeconds(response: AxiosResponse): number {
  // The body repeats the header, which a page on another origin may not read
  const body = response.data as { retry_after?: unknown } | null | undefined
  const seconds = Number(response.headers['retry-after'] ?? body?.retry_after)
  return seconds > 0 ? seconds : DEFAULT_RETRY_AFTER_SECONDS
}

// The limit is shared, so a refused upload or download slows the panels too
axios.interceptors.response.use(undefined, (error: unknown) => {
  if (axios.isAxiosError(error) && error.response?.status === 429) {
    pause(retryAfterSeconds(error.response) * 1000)
  }
  return Promise.reject(error)
})

/** Forget everything, between tests. */
export function resetPacing(): void {
  clearTimeout(timer)
  waiting = []
  takenAt = []
  paceAt = 0
  pausedUntil = 0
}
