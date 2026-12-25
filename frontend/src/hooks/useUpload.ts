/**
 * Hook for uploading files to the ingest API.
 */

import { useCallback } from 'react'
import { apiUrl } from '@/lib/api'
import axios, { type AxiosProgressEvent } from 'axios'
import { loadUploadLimits } from '@/hooks/useUploadLimits'
import {
  describeFailures,
  mayHaveStored,
  planRequests,
  splitReason,
  totalSize,
  type UploadFailure,
} from '@/lib/uploadRequests'
import { useUploadStore } from '@/store/uploadStore'
import type { IngestResponse, Priority } from '@/types/upload'

interface ErrorDetail {
  message?: string
  errors?: string[]
}

/**
 * Get the reason the server gave for an error, or null if it gave none (for
 * example when a proxy refused the request).
 */
function getServerMessage(detail: string | ErrorDetail | undefined): string | null {
  if (typeof detail === 'string') return detail || null
  if (!detail?.message) return null
  return detail.errors?.length ? `${detail.message}: ${detail.errors.join('; ')}` : detail.message
}

/** What to say about a refusal that came without a reason. */
function describeStatus(status: number): string {
  if (status === 413) return 'File(s) too large'
  if (status === 429) return 'Too many requests. Wait a minute, then try again.'
  if (status === 502 || status === 503 || status === 504) {
    return 'The service is not reachable right now. Try again in a few minutes.'
  }
  if (status >= 500) {
    return 'The server had a problem and did not take the upload. Try again in a few minutes.'
  }
  return 'The server did not accept the upload. Reload the page and try again.'
}

/** Say why a request failed. */
function describeError(err: unknown): string {
  if (!axios.isAxiosError<{ detail?: string | ErrorDetail }>(err)) return 'Upload failed'
  if (!err.response) {
    // The request may have arrived. Only an unchanged repeat is recognized.
    return (
      'No answer from the server, so it may already have these files. ' +
      'Check your connection and try again. Removing a file or changing the ' +
      'priority first can upload them twice.'
    )
  }

  const { status, data } = err.response
  if (status === 401) return 'Authentication required. Please log in.'
  // The server's wording for this one is about request headers
  if (status === 409) return 'The first attempt is still running. Wait a moment, then try again.'

  // For a wrong address, the framework's own text is only the status's name
  const isRoutingError = status === 404 || status === 405
  const serverMessage = isRoutingError ? null : getServerMessage(data?.detail)
  return serverMessage ?? describeStatus(status)
}

interface UploadOptions {
  priority?: Priority
}

interface UseUploadReturn {
  /** Send the selected files. The store receives the results. */
  upload: (options?: UploadOptions) => Promise<void>
  isUploading: boolean
  uploadProgress: number
  error: string | null
  canUpload: boolean
}

export function useUpload(): UseUploadReturn {
  const {
    files,
    isUploading,
    uploadProgress,
    error,
    failedRequests,
    priority: defaultPriority,
    limits,
    startUpload,
    setProgress,
    setError,
    addResponse,
    finishUpload,
  } = useUploadStore()

  const upload = useCallback(
    async (options?: UploadOptions): Promise<void> => {
      if (files.length === 0) {
        setError('No files selected')
        return
      }

      const priority = options?.priority ?? defaultPriority
      const requests = planRequests(files, priority, failedRequests, limits)
      const failures: UploadFailure[] = []
      const uploadSize = totalSize(files)
      let handledSize = 0
      const showProgress = (size: number) => {
        if (uploadSize > 0) setProgress(Math.round((size * 100) / uploadSize))
      }

      startUpload(splitReason(files, limits))

      // One after the other: together they would only compete for the connection
      for (const [index, request] of requests.entries()) {
        const requestSize = totalSize(request.files)

        const formData = new FormData()
        request.files.forEach((file) => {
          formData.append('files', file)
        })
        formData.append('priority', request.priority)

        try {
          const response = await axios.post<IngestResponse>(apiUrl('/api/v1/ingest'), formData, {
            headers: {
              'Content-Type': 'multipart/form-data',
              'Idempotency-Key': request.idempotencyKey,
            },
            withCredentials: true, // Send cookies for Cloudflare Access auth
            timeout: 300000, // 5 minute timeout for large file uploads
            onUploadProgress: ({ loaded, total }: AxiosProgressEvent) => {
              if (total) showProgress(handledSize + requestSize * (loaded / total))
            },
          })
          addResponse(response.data, request.files)
        } catch (err) {
          const message = describeError(err)
          const status = axios.isAxiosError(err) ? err.response?.status : undefined
          if (status === 401) {
            // The remaining requests would be refused as well
            failures.push(...requests.slice(index).map((request) => ({ request, message })))
            break
          }
          const mayBeStored = request.mayBeStored === true || mayHaveStored(status)
          failures.push({
            request: { ...request, tooLarge: status === 413, mayBeStored },
            message,
          })
        }

        handledSize += requestSize
        showProgress(handledSize)
      }

      // The server's limits may be lower than when the page read them. Read them
      // before "Retry" is offered, which divides the refused files by them.
      if (failures.some(({ request }) => request.tooLarge)) await loadUploadLimits()

      finishUpload(
        failures.map(({ request }) => request),
        failures.length > 0 ? describeFailures(failures, requests.length) : null
      )
    },
    [
      files,
      failedRequests,
      defaultPriority,
      limits,
      startUpload,
      setProgress,
      setError,
      addResponse,
      finishUpload,
    ]
  )

  return {
    upload,
    isUploading,
    uploadProgress,
    error,
    canUpload: files.length > 0 && !isUploading,
  }
}
