/**
 * The estimate of the time a batch still needs, in words.
 */

import type { TimeRemaining } from '@/types/batch'

const MINUTE = 60
const HOUR = 60 * MINUTE

/**
 * A range in words, e.g. `About 3 to 5 minutes left`. Rounded outwards, so that
 * the words never promise less than the range does.
 */
export function formatTimeRemaining({ low_seconds, high_seconds }: TimeRemaining): string {
  if (high_seconds <= MINUTE) return 'Less than a minute left'
  const inHours = high_seconds >= 2 * HOUR
  const unit = inHours ? HOUR : MINUTE
  const name = inHours ? 'hours' : 'minutes'
  const low = Math.floor(low_seconds / unit)
  const high = Math.ceil(high_seconds / unit)
  if (low < 1) return `Up to about ${high} ${name} left`
  if (low === high) return `About ${high} ${name} left`
  return `About ${low} to ${high} ${name} left`
}
