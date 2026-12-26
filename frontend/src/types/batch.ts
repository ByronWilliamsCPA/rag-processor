/**
 * Types for batch and job status, as returned by /api/v1/batch.
 */

import type { BatchStatus, FileClassification, JobStatus, Pipeline } from '@/types/upload'

/** Something a completed result is missing, e.g. pages that were not processed. */
export interface JobWarning {
  code: string
  message: string
  suggested_action: string
}

/** A failed run of a job that was then retried. */
export interface JobAttempt {
  attempt: number
  trace_id: string
  error_code: string | null
  error_message: string | null
  started_at: string | null
  completed_at: string | null
}

export interface BatchJob {
  job_id: string
  batch_id: string
  filename: string
  file_type: string
  file_size_bytes: number
  classification: FileClassification
  pipeline: Pipeline
  status: JobStatus
  error_code: string | null
  error_message: string | null
  suggested_action: string | null
  has_result: boolean
  /** Absent on answers from a server that does not report warnings yet */
  warnings?: JobWarning[]
  retry_count: number
  /** False when running the failed job again would fail the same way */
  retryable?: boolean
  previous_attempts?: JobAttempt[]
  created_at: string
  started_at: string | null
  completed_at: string | null
}

/**
 * How long an unfinished batch is expected to take from now: a range, from how
 * long recent files like these took and what is queued ahead.
 */
export interface TimeRemaining {
  low_seconds: number
  high_seconds: number
}

export interface BatchDetail {
  batch_id: string
  created_by_email: string
  status: BatchStatus
  total_files: number
  completed_files: number
  failed_files: number
  /** Completed files whose result is missing something */
  warning_files?: number
  created_at: string
  jobs: BatchJob[]
  /** Null when it cannot be said; absent on a server that does not estimate */
  time_remaining?: TimeRemaining | null
}

export interface BatchSummary {
  batch_id: string
  status: BatchStatus
  total_files: number
  completed_files: number
  failed_files: number
  warning_files?: number
  created_at: string
  updated_at: string
}

export interface BatchPage {
  batches: BatchSummary[]
  total: number
  limit: number
  offset: number
}

export const BATCH_STATUSES: readonly BatchStatus[] = [
  'queued',
  'processing',
  'completed',
  'partial',
  'failed',
]

/** True when nothing more will happen to the batch unless a job is retried. */
export function isBatchFinished(status: BatchStatus): boolean {
  return status === 'completed' || status === 'partial' || status === 'failed'
}
