/**
 * Batch and job data as the API returns it.
 */

import type { BatchDetail, BatchJob, BatchSummary } from '@/types/batch'

export function job(overrides: Partial<BatchJob> = {}): BatchJob {
  return {
    job_id: 'job-1',
    batch_id: 'batch-1',
    filename: 'report.pdf',
    file_type: 'application/pdf',
    file_size_bytes: 2048,
    classification: 'born_digital_pdf',
    pipeline: 'doc_processing',
    status: 'queued',
    error_code: null,
    error_message: null,
    suggested_action: null,
    has_result: false,
    warnings: [],
    retry_count: 0,
    retryable: false,
    previous_attempts: [],
    created_at: '2026-12-25T10:00:00+00:00',
    started_at: null,
    completed_at: null,
    ...overrides,
  }
}

/** A failed job, with the explanation the API gives. */
export function failedJob(overrides: Partial<BatchJob> = {}): BatchJob {
  return job({
    status: 'failed',
    retryable: true,
    error_code: 'timeout',
    error_message: 'Processing took longer than 10 minutes and was stopped.',
    suggested_action: 'Split the file into smaller parts and upload them again.',
    ...overrides,
  })
}

/** A batch whose counts follow from its jobs. */
export function batch(jobs: BatchJob[], overrides: Partial<BatchDetail> = {}): BatchDetail {
  return {
    batch_id: 'batch-1',
    created_by_email: 'user@example.com',
    status: 'processing',
    total_files: jobs.length,
    completed_files: jobs.filter((item) => item.status === 'completed').length,
    failed_files: jobs.filter((item) => item.status === 'failed').length,
    created_at: '2026-12-25T10:00:00+00:00',
    jobs,
    ...overrides,
  }
}

export function summary(overrides: Partial<BatchSummary> = {}): BatchSummary {
  return {
    batch_id: 'batch-1',
    status: 'completed',
    total_files: 3,
    completed_files: 3,
    failed_files: 0,
    created_at: '2026-12-25T10:00:00+00:00',
    updated_at: '2026-12-25T10:01:00+00:00',
    ...overrides,
  }
}
