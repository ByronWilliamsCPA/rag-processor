/**
 * Hook for the server's upload limits.
 */

import { useEffect, useState } from 'react'
import axios from 'axios'
import { apiUrl } from '@/lib/api'
import { parseUploadLimits, type UploadLimits } from '@/lib/uploadLimits'

const REQUEST_TIMEOUT_MS = 10_000

/** @returns The limits, or null until they are known or if they cannot be had. */
export function useUploadLimits(): UploadLimits | null {
  const [limits, setLimits] = useState<UploadLimits | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    axios
      .get<unknown>(apiUrl('/api/v1/ingest/limits'), {
        withCredentials: true,
        signal: controller.signal,
        timeout: REQUEST_TIMEOUT_MS,
      })
      .then(({ data }) => {
        if (!controller.signal.aborted) setLimits(parseUploadLimits(data))
      })
      // #EDGE: External Resources: without an answer only the fixed limit is
      // checked here. #VERIFY: the server refuses files over its own limits.
      .catch(() => {})
    return () => controller.abort()
  }, [])

  return limits
}
