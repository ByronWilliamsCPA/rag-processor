/**
 * Hook for the current status of a batch.
 *
 * The REST API is the source of truth. WebSocket events only say that something
 * changed, which triggers a new request. The status is also polled: often while
 * there is no WebSocket connection, and now and then while there is one. All of
 * this stops once the batch is finished, except that a request which failed is
 * repeated until it is answered.
 *
 * Requests and new sockets of all panels take turns, see lib/pacing.ts. With
 * many panels open they therefore come less often than the intervals here.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { useWebSocket } from '@/hooks/useWebSocket'
import { getBatch, httpStatus } from '@/lib/batchApi'
import { pacedTask, waitForTurn } from '@/lib/pacing'
import { isBatchFinished, type BatchDetail, type BatchJob } from '@/types/batch'

const POLL_INTERVAL_MS = 5000

/**
 * Polling while connected. An open socket does not prove that every event
 * arrived: those published while the server had lost Redis are not sent again.
 */
const LIVE_POLL_INTERVAL_MS = 30_000

/** Events often arrive in bursts. Those within this time share one request. */
const EVENT_DELAY_MS = 300

export interface BatchStatusError {
  message: string
  /** True when asking again cannot help, so updates have stopped */
  isFinal: boolean
  /** True while the server asks to wait, so there is nothing to click */
  isRateLimited?: boolean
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
  const status = httpStatus(err)
  if (status === 429) {
    return {
      message: 'Too many requests. Waiting before trying again.',
      isFinal: false,
      isRateLimited: true,
    }
  }
  switch (status) {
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
        message: 'Could not get the latest status. Trying again shortly.',
        isFinal: false,
      }
  }
}

/** @param batchId - Must stay the same; give the component a `key` to change it. */
export function useBatchStatus(batchId: string): UseBatchStatusReturn {
  const [batch, setBatch] = useState<BatchDetail | null>(null)
  const [error, setError] = useState<BatchStatusError | null>(null)
  const requestRef = useRef<ReturnType<typeof pacedTask> | null>(null)
  const eventTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Counts retries and refreshes, to tell apart answers that were asked for before
  // the last one
  const revisionRef = useRef(0)

  useEffect(() => {
    const controller = new AbortController()
    const dropEventTimer = () => {
      if (eventTimerRef.current) clearTimeout(eventTimerRef.current)
      eventTimerRef.current = null
    }

    const request = pacedTask(async () => {
      if (controller.signal.aborted) return
      const revision = revisionRef.current
      // There is nothing more to ask for, whatever events have asked meanwhile
      const stop = () => {
        dropEventTimer()
        request.cancel()
      }
      try {
        const latest = await getBatch(batchId, controller.signal)
        // #EDGE: Timing: an answer asked for before a retry or a refresh may show
        // what they are about to change, and a finished batch is not asked for
        // again. Both have queued a request.
        // #VERIFY: drop it.
        if (controller.signal.aborted || revision !== revisionRef.current) return
        setBatch(latest)
        setError(null)
        if (isBatchFinished(latest.status)) stop()
      } catch (err) {
        if (controller.signal.aborted) return
        const failure = describeError(err)
        setError(failure)
        if (failure.isFinal && revision === revisionRef.current) stop()
      }
    })
    requestRef.current = request
    request.ask('now')

    return () => {
      controller.abort()
      request.cancel()
      dropEventTimer()
    }
  }, [batchId])

  const refetch = useCallback(() => {
    revisionRef.current += 1
    requestRef.current?.ask('now')
  }, [])

  const isStopped = error?.isFinal === true || (batch !== null && isBatchFinished(batch.status))

  const { connectionState } = useWebSocket({
    batchId,
    // Wait for the first answer: there may be no such batch, or nothing to follow
    enabled: batch !== null && !isStopped,
    // The server counts each connection as a request
    schedule: waitForTurn,
    onEvent: () => {
      // Do not restart a running timer, or a steady stream would delay it forever
      if (eventTimerRef.current) return
      eventTimerRef.current = setTimeout(() => {
        eventTimerRef.current = null
        requestRef.current?.ask('news')
      }, EVENT_DELAY_MS)
    },
    onStateChange: (state) => {
      // #ASSUME: Timing: the server only sends events that happen after the
      // connection opens, so anything between the last request and now is missed.
      // #VERIFY: ask for the status again on every (re)connect.
      if (state === 'connected') requestRef.current?.ask('routine')
    },
  })
  const isLive = connectionState === 'connected'

  // A failed request must be repeated soon even when connected, because the
  // event that caused it will not come again.
  const pollInterval = !isLive || error !== null ? POLL_INTERVAL_MS : LIVE_POLL_INTERVAL_MS
  // Also for a finished batch that could not be refreshed: nothing else would ask
  const isPolling = error ? !error.isFinal : !isStopped
  useEffect(() => {
    if (!isPolling) return
    const timer = setInterval(() => requestRef.current?.poll(), pollInterval)
    return () => clearInterval(timer)
  }, [isPolling, pollInterval])

  const applyRetriedJob = useCallback((job: BatchJob) => {
    // Shown until the request below answers. It also resumes the updates, which
    // stopped when the batch finished.
    revisionRef.current += 1
    setBatch(
      (current) =>
        current && {
          ...current,
          status: 'processing',
          time_remaining: null, // It did not count this file
          failed_files: Math.max(0, current.failed_files - 1),
          jobs: current.jobs.map((other) => (other.job_id === job.job_id ? job : other)),
        }
    )
    requestRef.current?.ask('now')
  }, [])

  return { batch, error, isLive, refetch, applyRetriedJob }
}
