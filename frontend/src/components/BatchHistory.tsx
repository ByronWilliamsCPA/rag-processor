/**
 * List of the user's batches, newest first.
 */

import { StatusBadge } from '@/components/StatusBadge'
import { PAGE_SIZE, useBatchList } from '@/hooks/useBatchList'
import { navigate } from '@/hooks/useHashRoute'
import { useNow } from '@/hooks/useNow'
import {
  formatCount,
  formatDateTime,
  formatProgress,
  formatRelativeTime,
  shortId,
} from '@/lib/format'
import { STATUS_LABELS } from '@/lib/labels'
import { batchHref, historyHref, UPLOAD_HREF, type HistoryQuery } from '@/lib/routes'
import { BATCH_STATUSES, type BatchPage, type BatchSummary } from '@/types/batch'
import type { BatchStatus } from '@/types/upload'
import './BatchHistory.css'

function describeList({ batches, total, offset }: BatchPage): string {
  if (batches.length === 0) return ''
  return `Showing ${offset + 1} to ${offset + batches.length} of ${total}`
}

export function BatchHistory({ status, page }: HistoryQuery) {
  const { data, error, isLoading, reload } = useBatchList({ status, page })
  const now = useNow()
  const pageCount = data ? Math.ceil(data.total / PAGE_SIZE) : 0

  const goToPage = (target: number) => navigate(historyHref({ status, page: target }))

  return (
    <div className="batch-history">
      <div className="batch-history__controls">
        <label htmlFor="batch-status-filter">Status:</label>
        <select
          id="batch-status-filter"
          value={status ?? ''}
          onChange={(event) =>
            navigate(historyHref({ status: (event.target.value || null) as BatchStatus | null }))
          }
        >
          <option value="">All</option>
          {BATCH_STATUSES.map((option) => (
            <option key={option} value={option}>
              {STATUS_LABELS[option]}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          aria-disabled={isLoading}
          onClick={() => {
            if (!isLoading) reload()
          }}
        >
          Refresh
        </button>
        <p className="batch-history__count" role="status" aria-live="polite">
          {isLoading ? 'Loading batches...' : data && describeList(data)}
        </p>
      </div>

      {error && (
        <div className="batch-history__error" role="alert">
          <p>{error}</p>
          <button type="button" className="btn btn-secondary btn-sm" onClick={reload}>
            Try again
          </button>
        </div>
      )}

      {data && data.batches.length > 0 && (
        <ul className="batch-history__list" aria-label="Batches" aria-busy={isLoading}>
          {data.batches.map((batch) => (
            <BatchRow key={batch.batch_id} batch={batch} now={now} />
          ))}
        </ul>
      )}

      {data && data.batches.length === 0 && !isLoading && (
        <EmptyList status={status} hasEarlierPages={data.total > 0} />
      )}

      {data && (pageCount > 1 || page > 1) && (
        <nav className="batch-history__pages" aria-label="Pages of batches">
          {/* While loading, the page count is still that of the previous filter */}
          <PageButton
            label="Previous"
            target={!isLoading && page > 1 ? page - 1 : null}
            onSelect={goToPage}
          />
          <span>
            Page {page} of {Math.max(pageCount, page)}
          </span>
          <PageButton
            label="Next"
            target={!isLoading && page < pageCount ? page + 1 : null}
            onSelect={goToPage}
          />
        </nav>
      )}
    </div>
  )
}

function BatchRow({ batch, now }: { batch: BatchSummary; now: number }) {
  return (
    <li>
      <a className="batch-history__item" href={batchHref(batch.batch_id)}>
        <span className="batch-history__info">
          <span className="batch-history__name">Batch {shortId(batch.batch_id)}</span>
          <span className="batch-history__meta">
            {formatCount(batch.total_files, 'file')} •{' '}
            <time dateTime={batch.created_at} title={formatDateTime(batch.created_at)}>
              {formatRelativeTime(batch.created_at, now)}
            </time>
          </span>
        </span>
        <span className="batch-history__meta">{formatProgress(batch)}</span>
        <StatusBadge status={batch.status} />
      </a>
    </li>
  )
}

function EmptyList({
  status,
  hasEarlierPages,
}: {
  status: BatchStatus | null
  hasEarlierPages: boolean
}) {
  if (hasEarlierPages) {
    return (
      <p className="batch-history__empty">
        There are no batches on this page.{' '}
        <a href={historyHref({ status })}>Go to the first page</a>
      </p>
    )
  }
  if (status) {
    return (
      <p className="batch-history__empty">
        No batches with the status “{STATUS_LABELS[status]}”. <a href={historyHref()}>Show all</a>
      </p>
    )
  }
  return (
    <p className="batch-history__empty">
      You have no batches yet. <a href={UPLOAD_HREF}>Upload files</a> to start one.
    </p>
  )
}

interface PageButtonProps {
  label: string
  /** Page to open, or null when there is none in this direction */
  target: number | null
  onSelect: (page: number) => void
}

function PageButton({ label, target, onSelect }: PageButtonProps) {
  // Not `disabled`: that would drop keyboard focus on reaching the last page
  return (
    <button
      type="button"
      className="btn btn-secondary btn-sm"
      aria-disabled={target === null}
      onClick={() => {
        if (target !== null) onSelect(target)
      }}
    >
      {label}
    </button>
  )
}
