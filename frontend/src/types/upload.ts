/**
 * Types for file upload functionality.
 */

export type Priority = 'high' | 'normal' | 'low'

export type JobStatus = 'queued' | 'processing' | 'completed' | 'failed'

export type BatchStatus = 'queued' | 'processing' | 'completed' | 'partial' | 'failed'

/**
 * What the upload response says: 'stored' means that background processing is
 * turned off, so nothing will process the file. Older servers say 'queued' then.
 */
export type UploadStatus = 'queued' | 'stored'

export type FileClassification =
  'scanned_pdf' | 'born_digital_pdf' | 'image' | 'audio' | 'video' | 'document' | 'unknown'

export type Pipeline = 'ocr' | 'transcription' | 'doc_processing' | 'fusion' | 'none'

export interface JobResponse {
  job_id: string
  filename: string
  file_type: string
  file_size_bytes: number
  classification: FileClassification
  pipeline: Pipeline
  status: UploadStatus
}

export interface IngestResponse {
  batch_id: string
  status: UploadStatus
  total_files: number
  jobs: JobResponse[]
  message: string
  /**
   * False when the server stores files without processing them. Servers from
   * before this field was added leave it out.
   */
  tracked?: boolean
  /** Files that were not accepted. Left out by older servers. */
  rejected?: RejectedFile[]
}

export interface RejectedFile {
  filename: string
  reason: string
}

/** A file chosen for upload. Names can repeat, so each one gets its own id. */
export interface SelectedFile extends File {
  id: string
}

export interface UploadState {
  files: SelectedFile[]
  isUploading: boolean
  uploadProgress: number
  error: string | null
  responses: IngestResponse[]
}

export interface ValidationError {
  filename: string
  error: string
}

/**
 * File types offered in the browser, as MIME type to file extensions.
 *
 * Browsers disagree on MIME types (a .wav file may be audio/wav, audio/x-wav or
 * audio/wave) and sometimes report none, so a file passes when either its MIME
 * type or its extension is listed. This only spares people a pointless upload:
 * the server inspects the content and decides what is accepted.
 */
export const ACCEPTED_FILE_TYPES: Record<string, string[]> = {
  // PDF
  'application/pdf': ['.pdf'],
  // Images
  'image/png': ['.png'],
  'image/jpeg': ['.jpg', '.jpeg'],
  'image/gif': ['.gif'],
  'image/webp': ['.webp'],
  'image/tiff': ['.tif', '.tiff'],
  // Audio
  'audio/mpeg': ['.mp3'],
  'audio/mp3': ['.mp3'],
  'audio/wav': ['.wav'],
  'audio/x-wav': ['.wav'],
  'audio/wave': ['.wav'],
  'audio/vnd.wave': ['.wav'],
  'audio/mp4': ['.m4a'],
  'audio/x-m4a': ['.m4a'],
  'audio/m4a': ['.m4a'],
  'audio/ogg': ['.ogg'],
  'audio/flac': ['.flac'],
  'audio/x-flac': ['.flac'],
  // Video
  'video/mp4': ['.mp4'],
  'video/webm': ['.webm'],
  'video/quicktime': ['.mov'],
  // Documents
  'application/msword': ['.doc'],
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': ['.docx'],
  'application/vnd.ms-excel': ['.xls'],
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': ['.xlsx'],
  'application/vnd.ms-powerpoint': ['.ppt'],
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': ['.pptx'],
  // Text
  'text/plain': ['.txt'],
  'text/markdown': ['.md', '.markdown'],
  'text/x-markdown': ['.md', '.markdown'],
  'text/csv': ['.csv'],
}

/**
 * Combined size of the files in one request. Cloudflare refuses a request over
 * 100 MB before it reaches the server, and 90 leaves room for the form fields.
 */
export const MAX_REQUEST_SIZE_MB = 90
export const MAX_REQUEST_SIZE_BYTES = MAX_REQUEST_SIZE_MB * 1024 * 1024

/** The server's default limit on the number of files in one request. */
export const MAX_FILES_PER_REQUEST = 100

/** One file cannot be divided over several requests. */
export const MAX_FILE_SIZE_MB = MAX_REQUEST_SIZE_MB
