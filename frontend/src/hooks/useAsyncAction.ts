/**
 * Hook for a button that sends a request: tracks whether it is running and what
 * went wrong.
 */

import { useState } from 'react'
import { httpStatus } from '@/lib/batchApi'

interface UseAsyncActionReturn {
  /** Start the action. Does nothing while it is already running. */
  run: () => void
  isPending: boolean
  /** What to tell the user about the last failure */
  error: string | null
}

/**
 * @param action - The request to make
 * @param describeError - Turns the HTTP status (undefined if there was no
 *   answer) into text for the user
 */
export function useAsyncAction(
  action: () => Promise<void>,
  describeError: (status: number | undefined) => string
): UseAsyncActionReturn {
  const [isPending, setIsPending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const start = async () => {
    setIsPending(true)
    setError(null)
    try {
      await action()
    } catch (err) {
      setError(describeError(httpStatus(err)))
    } finally {
      setIsPending(false)
    }
  }

  return {
    run: () => {
      if (!isPending) void start()
    },
    isPending,
    error,
  }
}
