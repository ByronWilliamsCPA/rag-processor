/**
 * Hook for the server's upload limits.
 */

import { useEffect } from 'react'
import axios from 'axios'
import { apiUrl } from '@/lib/api'
import { parseUploadLimits, type UploadLimits } from '@/lib/uploadLimits'
import { useUploadStore } from '@/store/uploadStore'

const REQUEST_TIMEOUT_MS = 10_000

/** Fetch the limits into the upload store, where the upload itself reads them. */
export async function loadUploadLimits(signal?: AbortSignal): Promise<void> {
  try {
    const { data } = await axios.get<unknown>(apiUrl('/api/v1/ingest/limits'), {
      withCredentials: true,
      signal,
      timeout: REQUEST_TIMEOUT_MS,
    })
    const parsed = parseUploadLimits(data)
    if (parsed && !signal?.aborted) useUploadStore.getState().setLimits(parsed)
  } catch {
    // #EDGE: External Resources: without an answer only the fixed limits, or
    // those read before, are checked here. #VERIFY: the server refuses files
    // over its own limits.
  }
}

/** @returns The limits, or null until they are known or if they cannot be had. */
export function useUploadLimits(): UploadLimits | null {
  const limits = useUploadStore((state) => state.limits)

  useEffect(() => {
    const controller = new AbortController()
    void loadUploadLimits(controller.signal)
    return () => controller.abort()
  }, [])

  return limits
}
