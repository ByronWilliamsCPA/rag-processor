/**
 * Make sure a task never overlaps itself.
 *
 * A call made while the task is running does not start a second run. It makes
 * the task run once more afterwards, however many such calls there were, so the
 * last run always starts after the last call.
 */
export function singleFlight(task: () => Promise<void>): () => void {
  let isRunning = false
  let shouldRunAgain = false

  const run = async () => {
    if (isRunning) {
      shouldRunAgain = true
      return
    }
    isRunning = true
    try {
      do {
        shouldRunAgain = false
        await task()
      } while (shouldRunAgain)
    } finally {
      isRunning = false
    }
  }

  return () => void run()
}
