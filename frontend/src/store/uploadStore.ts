/**
 * Zustand store for file upload state management.
 */

import { create } from 'zustand'
import type { UploadLimits } from '@/lib/uploadLimits'
import type { SplitReason, UploadRequest } from '@/lib/uploadRequests'
import type { IngestResponse, Priority, SelectedFile } from '@/types/upload'

interface UploadStore {
  // State
  files: SelectedFile[]
  isUploading: boolean
  uploadProgress: number
  error: string | null
  /** One for each request of the last upload that succeeded */
  responses: IngestResponse[]
  /** Requests of the last upload that failed, to repeat them as they were */
  failedRequests: UploadRequest[]
  /** Why the last upload needed more than one request */
  splitReason: SplitReason
  priority: Priority
  /** The server's limits, or null while they are not known */
  limits: UploadLimits | null

  // Actions
  addFiles: (files: File[]) => void
  removeFile: (id: string) => void
  clearFiles: () => void
  startUpload: (reason: SplitReason) => void
  setProgress: (progress: number) => void
  setError: (error: string | null) => void
  addResponse: (response: IngestResponse, sentFiles: SelectedFile[]) => void
  finishUpload: (failedRequests: UploadRequest[], error: string | null) => void
  setPriority: (priority: Priority) => void
  setLimits: (limits: UploadLimits) => void
  reset: () => void
}

const initialState = {
  files: [],
  isUploading: false,
  uploadProgress: 0,
  error: null,
  responses: [],
  failedRequests: [],
  splitReason: { number: false, size: false },
  priority: 'normal' as const,
  limits: null,
}

let nextFileId = 0

function withId(file: File): SelectedFile {
  nextFileId += 1
  return Object.assign(file, { id: `file-${nextFileId}` })
}

export const useUploadStore = create<UploadStore>((set) => ({
  ...initialState,

  addFiles: (newFiles) =>
    set((state) => ({
      files: [...state.files, ...newFiles.map(withId)],
      error: null,
    })),

  removeFile: (id) =>
    set((state) => ({
      files: state.files.filter((f) => f.id !== id),
    })),

  // Leaves the responses alone: they belong to files that were already uploaded
  clearFiles: () =>
    set({
      files: [],
      error: null,
    }),

  startUpload: (reason) =>
    set((state) => {
      // Files left over from a failed request continue the same upload, so keep
      // showing the part that succeeded
      const responses = state.failedRequests.some(({ files }) =>
        files.some((file) => state.files.includes(file))
      )
        ? state.responses
        : []
      // While earlier parts are shown, what divided them still counts
      const earlier = responses.length > 0 ? state.splitReason : initialState.splitReason
      return {
        isUploading: true,
        uploadProgress: 0,
        error: null,
        responses,
        splitReason: {
          number: earlier.number || reason.number,
          size: earlier.size || reason.size,
        },
      }
    }),

  setProgress: (progress) =>
    set({
      uploadProgress: progress,
    }),

  setError: (error) =>
    set({
      error,
      isUploading: false,
    }),

  addResponse: (response, sentFiles) =>
    set((state) => ({
      responses: [...state.responses, response],
      files: state.files.filter((file) => !sentFiles.includes(file)),
    })),

  finishUpload: (failedRequests, error) =>
    set({
      failedRequests,
      error,
      isUploading: false,
    }),

  setPriority: (priority) =>
    set({
      priority,
    }),

  setLimits: (limits) => set({ limits }),

  reset: () => set(initialState),
}))
