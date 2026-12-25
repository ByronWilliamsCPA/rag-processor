/**
 * Status of a batch or job as a coloured label. The words carry the meaning;
 * the colour and symbol only make it faster to see.
 */

import { STATUS_LABELS } from '@/lib/labels'
import type { BatchStatus, JobStatus } from '@/types/upload'
import './StatusBadge.css'

const SYMBOLS: Record<BatchStatus | JobStatus, string> = {
  queued: '○',
  processing: '…',
  completed: '✓',
  partial: '!',
  failed: '✕',
}

export function StatusBadge({ status }: { status: BatchStatus | JobStatus }) {
  return (
    <span className={`status-badge status-badge--${status}`}>
      <span aria-hidden="true">{SYMBOLS[status]}</span>
      {STATUS_LABELS[status]}
    </span>
  )
}
