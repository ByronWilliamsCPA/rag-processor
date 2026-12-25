/**
 * Hook for the server's upload limits.
 */

import { useEffect } from 'react'
import axios from 'axios'
import { apiUrl } from '@/lib/api'
import { parseUploadLimits, type UploadLimits } from '@/lib/uploadLimits'
import { useUploadStore } from '@/store/uploadStore'

const REQUEST_TIMEOUT_MS = 10_000

/**
 * Fetch the limits into the upload store, where the upload itself reads them.
 *
 * @returns The limits, or null until they are known or if they cannot be had.
 */
export function useUploadLimits(): UploadLimits | null {
  const limits = useUploadStore((state) => state.limits)
  const setLimits = useUploadStore((state) => state.setLimits)

  useEffect(() => {
    const controller = new AbortController()
    axios
      .get<unknown>(apiUrl('/api/v1/ingest/limits'), {
        withCredentials: true,
        signal: controller.signal,
        timeout: REQUEST_TIMEOUT_MS,
      })
      .then(({ data }) => {
        const parsed = parseUploadLimits(data)
        if (parsed && !controller.signal.aborted) setLimits(parsed)
      })
      // #EDGE: External Resources: without an answer only the fixed limit is
      // checked here. #VERIFY: the server refuses files over its own limits.
      .catch(() => {})
    return () => controller.abort()
  }, [setLimits])

  return limits
}
