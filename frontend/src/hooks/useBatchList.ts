/**
 * Hook for one page of the user's batches.
 */

import { useEffect, useState } from 'react'
import { httpStatus, listBatches } from '@/lib/batchApi'
import type { HistoryQuery } from '@/lib/routes'
import type { BatchPage } from '@/types/batch'

export const PAGE_SIZE = 20

interface Result {
  /** The request this is the answer to */
  requestKey: string
  data: BatchPage | null
  error: string | null
}

export interface UseBatchListReturn {
  /** The last page received. It stays available while another page loads. */
  data: BatchPage | null
  error: string | null
  isLoading: boolean
  reload: () => void
}

function describeError(err: unknown): string {
  const status = httpStatus(err)
  if (status === undefined) {
    return 'Could not load your batches. Check your connection and try again.'
  }
  if (status === 401 || status === 403) {
    return 'You are signed out. Reload the page to sign in again.'
  }
  if (status === 429) return 'Too many requests. Wait a minute, then try again.'
  return 'Could not load your batches. Try again in a few minutes.'
}

export function useBatchList({ status, page }: HistoryQuery): UseBatchListReturn {
  const [reloads, setReloads] = useState(0)
  const [result, setResult] = useState<Result | null>(null)
  const requestKey = `${status ?? 'all'}/${page}/${reloads}`

  useEffect(() => {
    const controller = new AbortController()

    const load = async () => {
      let answer: Omit<Result, 'requestKey'>
      try {
        const query = { status, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }
        answer = { data: await listBatches(query, controller.signal), error: null }
      } catch (err) {
        answer = { data: null, error: describeError(err) }
      }
      if (!controller.signal.aborted) setResult({ requestKey, ...answer })
    }
    void load()

    return () => controller.abort()
  }, [status, page, requestKey])

  const isLoading = result?.requestKey !== requestKey
  return {
    data: result?.data ?? null,
    error: isLoading ? null : (result?.error ?? null),
    isLoading,
    reload: () => setReloads((count) => count + 1),
  }
}
