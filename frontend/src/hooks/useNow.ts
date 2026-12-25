/**
 * Hook for the current time, updated regularly so that relative times such as
 * "5 minutes ago" stay correct.
 */

import { useEffect, useState } from 'react'

const UPDATE_INTERVAL_MS = 30_000

export function useNow(): number {
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), UPDATE_INTERVAL_MS)
    return () => clearInterval(timer)
  }, [])

  return now
}
