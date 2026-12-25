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
 * - a panel that has heard of a change ('news') does not queue behind those
 *   that only check ('routine': polls and new sockets): while both wait they
 *   take turns, news first, so that neither waits for ever. Checks also leave
 *   KEPT_FOR_NEWS turns of each minute unused, and news and checks together
 *   leave KEPT_FOR_USERS, so that a click is answered while panels are busy;
 * - after a 429 on any request of the page, no turn for as long as the server
 *   asks, up to MAX_RETRY_AFTER_SECONDS.
 *
 * Other tabs, and other people behind the same address, count against the same
 * limit without being seen here. The pause after a 429 is what covers them.
 */

import axios, { type AxiosResponse } from 'axios'

// #ASSUME: External Resources: the server's limits are those above. They are
// written down here, not read from it.
// #VERIFY: a 429 pauses every turn, so a lower limit slows the page down.
export const MAX_PER_MINUTE = 45
export const MAX_PER_SECOND = 5
/**
 * Short enough that one open batch whose events never pause is on screen within
 * 2 seconds, the request included.
 */
export const PACE_MS = 1500
export const BURST = 4
export const KEPT_FOR_NEWS = 5
/** Few, so that one batch whose events never pause is not held back by them */
export const KEPT_FOR_USERS = 2
/** Pause after a 429 that does not say how long. The server counts a minute. */
export const DEFAULT_RETRY_AFTER_SECONDS = 60
/**
 * No pause is longer. Something in front of the server could ask for hours, or
 * for longer than a timer can wait, and the panels would not update again.
 */
export const MAX_RETRY_AFTER_SECONDS = 300

export type Urgency = 'now' | 'news' | 'routine'

const LEVEL: Record<Urgency, number> = { routine: 0, news: 1, now: 2 }

/** How many turns of each minute a turn of this kind leaves to others */
const LEAVES: Record<Urgency, number> = { routine: KEPT_FOR_NEWS, news: KEPT_FOR_USERS, now: 0 }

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
/** True after news has gone ahead of a waiting routine check */
let isCheckDue = false
let timer: ReturnType<typeof setTimeout> | undefined

/** The waiting turns in the order they should go, as far as the limits allow. */
function inOrder(): Turn[] {
  const place = (turn: Turn) => {
    if (turn.urgency === 'now') return 0
    return (turn.urgency === 'routine') === isCheckDue ? 1 : 2
  }
  // The sort is stable: within each group, turns go in the order they came
  return [...waiting].sort((a, b) => place(a) - place(b))
}

function delayFor(urgency: Urgency, now: number): number {
  takenAt = takenAt.filter((time) => now - time < 60_000)
  const perMinute = MAX_PER_MINUTE - LEAVES[urgency]
  const delays = [pausedUntil - now]
  if (takenAt.length >= perMinute) {
    delays.push(takenAt[takenAt.length - perMinute] + 60_000 - now)
  }
  if (takenAt.length >= MAX_PER_SECOND) {
    delays.push(takenAt[takenAt.length - MAX_PER_SECOND] + 1000 - now)
  }
  if (urgency !== 'now') delays.push(paceAt - (BURST - 1) * PACE_MS - now)
  return Math.max(0, ...delays)
}

/** Hand out every turn that is due, and set a timer for the next one. */
function handOut(): void {
  while (waiting.length > 0) {
    const now = performance.now()
    const ordered = inOrder()
    const delays = ordered.map((turn) => delayFor(turn.urgency, now))
    const turn = ordered[delays.indexOf(0)]
    clearTimeout(timer)
    if (!turn) {
      timer = setTimeout(handOut, Math.ceil(Math.min(...delays)))
      return
    }
    leave(turn)
    takenAt.push(now)
    if (turn.urgency !== 'now') {
      isCheckDue = turn.urgency === 'news' && waiting.some((other) => other.urgency === 'routine')
    }
    paceAt = Math.min(Math.max(paceAt, now) + PACE_MS, now + BURST * PACE_MS)
    turn.take()
  }
}

function join(turn: Turn): void {
  waiting.push(turn)
  handOut()
}

function leave(turn: Turn): void {
  waiting = waiting.filter((other) => other !== turn)
}

/**
 * Move a waiting turn up, to the back of those it joins: news goes in the order
 * it came, not the order in which the checks before it were asked for.
 */
function hurry(turn: Turn, urgency: Urgency): void {
  if (LEVEL[urgency] <= LEVEL[turn.urgency]) return
  leave(turn)
  turn.urgency = urgency
  join(turn)
}

/**
 * Call `take` when it is this request's turn, which may be at once.
 *
 * @returns Gives up the place in the queue. Does nothing after the turn.
 */
export function waitForTurn(take: () => void, urgency: Urgency = 'routine'): () => void {
  const turn = { urgency, take }
  join(turn)
  return () => leave(turn)
}

/**
 * The status request of one panel: never two running, never two waiting.
 */
export function pacedTask(task: () => Promise<void>) {
  let queued: Turn | null = null
  let isRunning = false
  let runAgainAs: Urgency | null = null

  const run = async () => {
    queued = null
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
      if (!runAgainAs || LEVEL[urgency] > LEVEL[runAgainAs]) runAgainAs = urgency
    } else if (queued) {
      hurry(queued, urgency)
    } else {
      // Set before joining, which may run the task at once
      queued = { urgency, take: () => void run() }
      join(queued)
    }
  }

  return {
    ask,
    /** Ask unless a run is already waiting or going on, which does as well. */
    poll(): void {
      if (!isRunning && !queued) ask('routine')
    },
    /** Drop what is waiting. A run that has started goes on. */
    cancel(): void {
      if (queued) leave(queued)
      queued = null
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
  return seconds > 0 ? Math.min(seconds, MAX_RETRY_AFTER_SECONDS) : DEFAULT_RETRY_AFTER_SECONDS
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
  isCheckDue = false
}
