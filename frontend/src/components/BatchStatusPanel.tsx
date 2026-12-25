/**
 * Live status of one batch and its files.
 */

import { useId, useRef } from 'react'
import { StatusBadge } from '@/components/StatusBadge'
import { useAsyncAction } from '@/hooks/useAsyncAction'
import { useBatchStatus } from '@/hooks/useBatchStatus'
import { downloadBatchResults, downloadJobResult, httpStatus, retryJob } from '@/lib/batchApi'
import { formatTimeRemaining } from '@/lib/estimate'
import {
  countFinished,
  formatDateTime,
  formatFileSize,
  formatProgress,
  shortId,
} from '@/lib/format'
import { PIPELINE_LABELS } from '@/lib/labels'
import { isBatchFinished, type BatchDetail, type BatchJob, type JobAttempt } from '@/types/batch'
import './BatchStatusPanel.css'

/** Answers that mean the same for every button. */
function describeRefusal(status: number): string | null {
  if (status === 401) return 'You are signed out. Reload the page to sign in again.'
  if (status === 429) return 'Too many requests. Wait a minute, then try again.'
  return null
}

function describeDownloadError(status: number | undefined): string {
  if (status === undefined) return 'The download failed. Check your connection and try again.'
  if (status === 403) {
    return 'The server refused the download. Reload the page and check who is signed in.'
  }
  if (status === 404) return 'There is nothing to download. The result may have been removed.'
  if (status >= 500) return 'The server could not send the file. Try again in a few minutes.'
  return describeRefusal(status) ?? 'The download failed. Reload the page and try again.'
}

function describeRetryError(status: number | undefined): string {
  if (status === undefined) return 'The retry failed. Check your connection and try again.'
  if (status === 403) {
    return 'The server refused the retry. Reload the page and check who is signed in.'
  }
  if (status === 404) return 'This file is no longer stored. Reload the page to see what is left.'
  if (status === 409) return 'This file is no longer marked as failed.'
  if (status === 503) {
    return 'The processing queue is not available right now. Try again in a few minutes.'
  }
  if (status >= 500) return 'The server could not retry the file. Try again in a few minutes.'
  return describeRefusal(status) ?? 'The retry failed. Reload the page and try again.'
}

export function BatchStatusPanel({ batchId }: { batchId: string }) {
  // The key drops all state of the previous batch when the ID changes
  return <BatchStatus key={batchId} batchId={batchId} />
}

function BatchStatus({ batchId }: { batchId: string }) {
  const headingId = useId()
  const { batch, error, isLive, refetch, applyRetriedJob } = useBatchStatus(batchId)
  const isFinished = batch !== null && isBatchFinished(batch.status)

  return (
    <section className="batch-status" aria-labelledby={headingId}>
      <div className="batch-status__header">
        <h3 id={headingId} title={batchId}>
          Batch {shortId(batchId)}
        </h3>
        {batch && <StatusBadge status={batch.status} />}
        {batch?.jobs.some((job) => job.has_result) && <DownloadAllButton batchId={batchId} />}
      </div>

      {batch && (
        <>
          <p className="batch-status__meta">
            Uploaded <time dateTime={batch.created_at}>{formatDateTime(batch.created_at)}</time>
          </p>
          <p className="batch-status__meta batch-status__id">Batch ID: {batchId}</p>
        </>
      )}

      {/* Always present, so that screen readers announce changes to it */}
      <p className="batch-status__summary" role="status" aria-live="polite">
        {batch ? formatProgress(batch) : !error && 'Loading status...'}
      </p>

      {batch && <ProgressBar batch={batch} />}

      {/* Not announced: it changes with every answer. Hidden once it may be stale. */}
      {batch?.time_remaining && !isFinished && !error && (
        <p className="batch-status__meta">
          {formatTimeRemaining(batch.time_remaining)}, judging by similar files processed recently.
        </p>
      )}

      {isFinished && batch.jobs.length < batch.total_files && (
        <p className="batch-status__meta">
          Some files are no longer stored here, so they are not listed. Upload them again if you
          still need their results.
        </p>
      )}

      {batch && !isFinished && !error && (
        <p className="batch-status__meta">
          {isLive ? 'Updating live.' : 'Checking for updates regularly.'}
        </p>
      )}

      {error && (
        <div className="batch-status__error" role="alert">
          <p>{error.message}</p>
          {!error.isRateLimited && (
            <button type="button" className="btn btn-secondary btn-sm" onClick={refetch}>
              Try again
            </button>
          )}
        </div>
      )}

      {batch && (
        <ul className="batch-jobs" aria-label="Files in this batch">
          {batch.jobs.map((job) => (
            <JobRow key={job.job_id} job={job} onRetried={applyRetriedJob} onOutdated={refetch} />
          ))}
        </ul>
      )}
    </section>
  )
}

function ProgressBar({ batch }: { batch: BatchDetail }) {
  const finished = countFinished(batch)
  const percent = batch.total_files > 0 ? (finished / batch.total_files) * 100 : 0

  return (
    <div
      className="progress-bar"
      role="progressbar"
      aria-label="Files finished"
      aria-valuemin={0}
      aria-valuemax={batch.total_files}
      aria-valuenow={finished}
      aria-valuetext={formatProgress(batch)}
    >
      <div className="progress-fill" style={{ width: `${percent}%` }} />
    </div>
  )
}

function DownloadAllButton({ batchId }: { batchId: string }) {
  const download = useAsyncAction(() => downloadBatchResults(batchId), describeDownloadError)

  return (
    <div className="batch-status__download">
      <button
        type="button"
        className="btn btn-secondary btn-sm"
        aria-disabled={download.isPending}
        onClick={download.run}
      >
        {download.isPending ? 'Downloading...' : 'Download all (ZIP)'}
      </button>
      {download.error && (
        <p className="batch-status__action-error" role="alert">
          {download.error}
        </p>
      )}
    </div>
  )
}

function AttemptHistory({ attempts }: { attempts: JobAttempt[] }) {
  return (
    <details className="batch-job__history">
      <summary>Earlier attempts ({attempts.length})</summary>
      <ol>
        {attempts.map((attempt) => (
          <li key={attempt.attempt} value={attempt.attempt}>
            {attempt.completed_at && (
              <>
                <time dateTime={attempt.completed_at}>{formatDateTime(attempt.completed_at)}</time>
                {': '}
              </>
            )}
            {attempt.error_message ?? 'This file could not be processed.'}
          </li>
        ))}
      </ol>
    </details>
  )
}

interface JobRowProps {
  job: BatchJob
  onRetried: (job: BatchJob) => void
  /** The server says the job is not in the state shown here */
  onOutdated: () => void
}

function JobRow({ job, onRetried, onOutdated }: JobRowProps) {
  const rowRef = useRef<HTMLLIElement>(null)
  const isFailed = job.status === 'failed'
  const canRetry = isFailed && job.retryable !== false

  const download = useAsyncAction(() => downloadJobResult(job), describeDownloadError)
  const retry = useAsyncAction(async () => {
    try {
      const updated = await retryJob(job.job_id)
      // The button is about to disappear, so keep keyboard users in this row
      rowRef.current?.focus()
      onRetried(updated)
    } catch (err) {
      if (httpStatus(err) === 409) onOutdated()
      throw err
    }
  }, describeRetryError)
  const actionError = download.error ?? (isFailed ? retry.error : null)

  return (
    <li className="batch-job" ref={rowRef} tabIndex={-1}>
      <div className="batch-job__info">
        <span className="batch-job__name" title={job.filename}>
          {job.filename}
        </span>
        <span className="batch-job__meta">
          {PIPELINE_LABELS[job.pipeline]} •{' '}
          <span className="batch-job__size">{formatFileSize(job.file_size_bytes)}</span>
        </span>
      </div>

      <StatusBadge status={job.status} />

      {job.warnings && job.warnings.length > 0 && (
        <div className="batch-job__warning">
          {job.warnings.map((warning) => (
            <div key={warning.code}>
              <p>
                <strong>Incomplete result:</strong> {warning.message}
              </p>
              <p>What to do: {warning.suggested_action}</p>
            </div>
          ))}
        </div>
      )}

      {isFailed && (
        <div className="batch-job__problem">
          <p>{job.error_message ?? 'This file could not be processed.'}</p>
          {job.suggested_action && <p>What to do: {job.suggested_action}</p>}
        </div>
      )}

      {job.previous_attempts && job.previous_attempts.length > 0 && (
        <AttemptHistory attempts={job.previous_attempts} />
      )}

      {(canRetry || job.has_result) && (
        <div className="batch-job__actions">
          {job.has_result && (
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              aria-label={`Download result for ${job.filename}`}
              aria-disabled={download.isPending}
              onClick={download.run}
            >
              {download.isPending ? 'Downloading...' : 'Download result'}
            </button>
          )}
          {canRetry && (
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              aria-label={`Retry ${job.filename}`}
              aria-disabled={retry.isPending}
              onClick={retry.run}
            >
              {retry.isPending ? 'Retrying...' : 'Retry'}
            </button>
          )}
        </div>
      )}

      {actionError && (
        <p className="batch-job__action-error" role="alert">
          {actionError}
        </p>
      )}
    </li>
  )
}
