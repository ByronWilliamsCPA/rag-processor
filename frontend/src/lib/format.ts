/**
 * Turn raw values into text for people.
 */

/** Format a file size, e.g. `1536` as `1.5 KB`. */
export function formatFileSize(bytes: number): string {
  if (bytes <= 0) return '0 Bytes'

  const k = 1024
  const sizes = ['Bytes', 'KB', 'MB', 'GB']
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(k)), sizes.length - 1)

  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i]
}

/** First part of an ID, enough for a person to tell batches apart. */
export function shortId(id: string): string {
  return id.slice(0, 8)
}

/** Count with its noun, e.g. `1 file` or `3 files`. */
export function formatCount(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

interface FileCounts {
  total_files: number
  completed_files: number
  failed_files: number
  warning_files?: number
}

/** Files that are done, whether they succeeded or failed. */
export function countFinished(batch: FileCounts): number {
  return Math.min(batch.completed_files + batch.failed_files, batch.total_files)
}

/** Progress in words, e.g. `3 of 5 finished, 1 failed, 1 incomplete`. */
export function formatProgress(batch: FileCounts): string {
  const parts = [`${countFinished(batch)} of ${batch.total_files} finished`]
  if (batch.failed_files > 0) parts.push(`${batch.failed_files} failed`)
  if (batch.warning_files) parts.push(`${batch.warning_files} incomplete`)
  return parts.join(', ')
}

const DATE_TIME = new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short' })
const RELATIVE_TIME = new Intl.RelativeTimeFormat('en', { numeric: 'auto' })

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

/** Date and time in the user's time zone, e.g. `Dec 25, 2026, 10:00 AM`. */
export function formatDateTime(iso: string): string {
  const time = Date.parse(iso)
  return Number.isNaN(time) ? 'Unknown time' : DATE_TIME.format(time)
}

/** Time since, e.g. `5 minutes ago`. After a week it gives the date instead. */
export function formatRelativeTime(iso: string, now: number): string {
  const age = now - Date.parse(iso)
  if (Number.isNaN(age) || age >= 7 * DAY) return formatDateTime(iso)
  // The server clock can be slightly ahead of this computer's clock
  if (age < MINUTE) return 'just now'
  if (age < HOUR) return RELATIVE_TIME.format(-Math.floor(age / MINUTE), 'minute')
  if (age < DAY) return RELATIVE_TIME.format(-Math.floor(age / HOUR), 'hour')
  return RELATIVE_TIME.format(-Math.floor(age / DAY), 'day')
}
