/**
 * Names shown to the user for values used by the API.
 */

import type { BatchStatus, JobStatus, Pipeline } from '@/types/upload'

export const STATUS_LABELS: Record<BatchStatus | JobStatus, string> = {
  queued: 'Queued',
  processing: 'Processing',
  completed: 'Completed',
  partial: 'Partly failed',
  failed: 'Failed',
}

export const PIPELINE_LABELS: Record<Pipeline, string> = {
  ocr: 'Text recognition (OCR)',
  transcription: 'Transcription',
  doc_processing: 'Document processing',
  fusion: 'Combined processing',
  none: 'No processing',
}
