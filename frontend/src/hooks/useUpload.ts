/**
 * Hook for uploading files to the ingest API.
 */

import { useCallback } from 'react'
import { apiUrl } from '@/lib/api'
import axios, { type AxiosProgressEvent } from 'axios'
import { describeFailures, planRequests, totalSize, type UploadFailure } from '@/lib/uploadRequests'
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

  const serverMessage = getServerMessage(data?.detail)
  if (serverMessage) return serverMessage
  if (status === 413) return 'File(s) too large'
  return err.message || 'Upload failed'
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
      const requests = planRequests(files, priority, failedRequests)
      const failures: UploadFailure[] = []
      const uploadSize = totalSize(files)
      let handledSize = 0
      const showProgress = (size: number) => {
        if (uploadSize > 0) setProgress(Math.round((size * 100) / uploadSize))
      }

      startUpload()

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
          if (axios.isAxiosError(err) && err.response?.status === 401) {
            // The remaining requests would be refused as well
            failures.push(...requests.slice(index).map((request) => ({ request, message })))
            break
          }
          failures.push({ request, message })
        }

        handledSize += requestSize
        showProgress(handledSize)
      }

      finishUpload(
        failures.map(({ request }) => request),
        failures.length > 0 ? describeFailures(failures, requests.length) : null
      )
    },
    [
      files,
      failedRequests,
      defaultPriority,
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
