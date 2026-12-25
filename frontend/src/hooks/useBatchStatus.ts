/**
 * Hook for the current status of a batch.
 *
 * The REST API is the source of truth. WebSocket events only say that something
 * changed, which triggers a new request. The status is also polled: often while
 * there is no WebSocket connection, and now and then while there is one. All of
 * this stops once the batch is finished.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { useWebSocket } from '@/hooks/useWebSocket'
import { getBatch, httpStatus } from '@/lib/batchApi'
import { singleFlight } from '@/lib/singleFlight'
import { isBatchFinished, type BatchDetail, type BatchJob } from '@/types/batch'

const POLL_INTERVAL_MS = 5000

/**
 * Polling while connected. An open socket does not prove that every event
 * arrived: those published while the server had lost Redis are not sent again.
 */
const LIVE_POLL_INTERVAL_MS = 30_000

/** Events often arrive in bursts. Those within this time share one request. */
const EVENT_DELAY_MS = 300

/**
 * Shortest time from one request to the next one caused by an event. The server
 * allows each address 60 requests a minute, and the events of a large batch
 * hardly pause.
 */
const EVENT_MIN_GAP_MS = 3000

export interface BatchStatusError {
  message: string
  /** True when asking again cannot help, so updates have stopped */
  isFinal: boolean
}

export interface UseBatchStatusReturn {
  /** Latest known state, or null before the first answer */
  batch: BatchDetail | null
  error: BatchStatusError | null
  /** True while updates arrive over the WebSocket */
  isLive: boolean
  /** Get the status again now */
  refetch: () => void
  /** Show a job that was just put back in the queue */
  applyRetriedJob: (job: BatchJob) => void
}

function describeError(err: unknown): BatchStatusError {
  switch (httpStatus(err)) {
    case 401:
    case 403:
      return {
        message: 'You are signed out. Reload the page to sign in again.',
        isFinal: true,
      }
    case 404:
    case 422: // Not a valid batch ID
      return {
        message:
          'This batch was not found. It may have been removed, or it may belong to someone else.',
        isFinal: true,
      }
    default:
      return {
        message: 'Could not get the latest status. Trying again every 5 seconds.',
        isFinal: false,
      }
  }
}

/** @param batchId - Must stay the same; give the component a `key` to change it. */
export function useBatchStatus(batchId: string): UseBatchStatusReturn {
  const [batch, setBatch] = useState<BatchDetail | null>(null)
  const [error, setError] = useState<BatchStatusError | null>(null)
  const refetchRef = useRef<() => void>(() => {})
  const eventTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const requestedAtRef = useRef(0)
  // Counts retries, to tell apart answers that were asked for before the last one
  const revisionRef = useRef(0)

  useEffect(() => {
    const controller = new AbortController()

    refetchRef.current = singleFlight(async () => {
      if (controller.signal.aborted) return
      requestedAtRef.current = Date.now()
      const revision = revisionRef.current
      try {
        const latest = await getBatch(batchId, controller.signal)
        // #EDGE: Timing: an answer asked for before a retry would undo it, and a
        // finished batch is not asked for again. The retry has queued a request.
        // #VERIFY: drop it.
        if (controller.signal.aborted || revision !== revisionRef.current) return
        setBatch(latest)
        setError(null)
      } catch (err) {
        if (!controller.signal.aborted) setError(describeError(err))
      }
    })
    refetchRef.current()

    return () => {
      controller.abort()
      if (eventTimerRef.current) clearTimeout(eventTimerRef.current)
      eventTimerRef.current = null
    }
  }, [batchId])

  const refetch = useCallback(() => refetchRef.current(), [])

  const isStopped = error?.isFinal === true || (batch !== null && isBatchFinished(batch.status))

  const { connectionState } = useWebSocket({
    batchId,
    // Wait for the first answer: there may be no such batch, or nothing to follow
    enabled: batch !== null && !isStopped,
    onEvent: () => {
      // Do not restart a running timer, or a steady stream would delay it forever
      if (eventTimerRef.current) return
      const gapLeft = () => requestedAtRef.current + EVENT_MIN_GAP_MS - Date.now()
      const ask = () => {
        // Something else, such as a reconnect, may have asked in the meantime
        const wait = gapLeft()
        if (wait > 0) {
          eventTimerRef.current = setTimeout(ask, wait)
          return
        }
        eventTimerRef.current = null
        refetchRef.current()
      }
      eventTimerRef.current = setTimeout(ask, Math.max(EVENT_DELAY_MS, gapLeft()))
    },
    onStateChange: (state) => {
      // #ASSUME: Timing: the server only sends events that happen after the
      // connection opens, so anything between the last request and now is missed.
      // #VERIFY: ask for the status again on every (re)connect.
      if (state === 'connected') refetchRef.current()
    },
  })
  const isLive = connectionState === 'connected'

  // A failed request must be repeated soon even when connected, because the
  // event that caused it will not come again.
  const pollInterval = !isLive || error !== null ? POLL_INTERVAL_MS : LIVE_POLL_INTERVAL_MS
  useEffect(() => {
    if (isStopped) return
    const timer = setInterval(() => refetchRef.current(), pollInterval)
    return () => clearInterval(timer)
  }, [isStopped, pollInterval])

  const applyRetriedJob = useCallback((job: BatchJob) => {
    // Shown until the request below answers. It also resumes the updates, which
    // stopped when the batch finished.
    revisionRef.current += 1
    setBatch(
      (current) =>
        current && {
          ...current,
          status: 'processing',
          failed_files: Math.max(0, current.failed_files - 1),
          jobs: current.jobs.map((other) => (other.job_id === job.job_id ? job : other)),
        }
    )
    refetchRef.current()
  }, [])

  return { batch, error, isLive, refetch, applyRetriedJob }
}
