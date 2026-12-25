/**
 * Requests to the batch API.
 *
 * This is the only place that builds batch URLs.
 */

import axios, { type AxiosResponse } from 'axios'
import { apiUrl } from '@/lib/api'
import { extensionForType, filenameFromDisposition, saveBlob } from '@/lib/download'
import { shortId } from '@/lib/format'
import type { BatchDetail, BatchJob, BatchPage } from '@/types/batch'
import type { BatchStatus } from '@/types/upload'

const BATCHES_URL = apiUrl('/api/v1/batch')

const REQUEST_OPTIONS = {
  withCredentials: true, // Send cookies for Cloudflare Access auth
  timeout: 10_000,
}
const DOWNLOAD_OPTIONS = {
  withCredentials: true,
  timeout: 300_000,
  responseType: 'blob',
} as const

/**
 * A proxy or a sign-in page can answer 200 with something other than the API's
 * answer. Fail the request then, instead of the page that renders it.
 */
function withList<T extends object>(data: T, key: keyof T): T {
  if (!Array.isArray(data?.[key])) throw new Error('The answer did not come from the API')
  return data
}

export interface ListBatchesQuery {
  status: BatchStatus | null
  limit: number
  offset: number
}

/** List the user's batches, newest first. */
export async function listBatches(
  { status, limit, offset }: ListBatchesQuery,
  signal?: AbortSignal
): Promise<BatchPage> {
  const response = await axios.get<BatchPage>(BATCHES_URL, {
    ...REQUEST_OPTIONS,
    params: { status: status ?? undefined, limit, offset },
    signal,
  })
  return withList(response.data, 'batches')
}

/** Get one batch with its jobs. */
export async function getBatch(batchId: string, signal?: AbortSignal): Promise<BatchDetail> {
  const response = await axios.get<BatchDetail>(`${BATCHES_URL}/${encodeURIComponent(batchId)}`, {
    ...REQUEST_OPTIONS,
    signal,
  })
  return withList(response.data, 'jobs')
}

/** Put a failed job back in the queue. Returns the updated job. */
export async function retryJob(jobId: string): Promise<BatchJob> {
  const response = await axios.post<BatchJob>(
    `${BATCHES_URL}/job/${encodeURIComponent(jobId)}/retry`,
    null,
    REQUEST_OPTIONS
  )
  return response.data
}

/** Download the result of one finished job. */
export async function downloadJobResult(job: BatchJob): Promise<void> {
  const response = await axios.get<Blob>(
    `${BATCHES_URL}/job/${encodeURIComponent(job.job_id)}/result`,
    DOWNLOAD_OPTIONS
  )
  saveResponse(response, `${job.filename}-result`)
}

/** Download the results of all finished jobs in a batch as a ZIP file. */
export async function downloadBatchResults(batchId: string): Promise<void> {
  const response = await axios.get<Blob>(
    `${BATCHES_URL}/${encodeURIComponent(batchId)}/results`,
    DOWNLOAD_OPTIONS
  )
  saveResponse(response, `batch-${shortId(batchId)}-results`, '.zip')
}

function saveResponse(response: AxiosResponse<Blob>, basename: string, extension?: string): void {
  const header = (name: string) => response.headers[name] as string | undefined
  saveBlob(
    response.data,
    filenameFromDisposition(header('content-disposition')) ??
      basename + (extension ?? extensionForType(header('content-type')))
  )
}

/** HTTP status of a failed request, or undefined if there was no answer. */
export function httpStatus(err: unknown): number | undefined {
  return axios.isAxiosError(err) ? err.response?.status : undefined
}
