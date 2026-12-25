/**
 * FileUpload component with drag-and-drop support.
 */

import { useCallback, useId, useMemo, useState } from 'react'
import { ErrorCode, useDropzone, type FileRejection } from 'react-dropzone'
import { useUploadStore } from '@/store/uploadStore'
import { useUpload } from '@/hooks/useUpload'
import { useUploadLimits } from '@/hooks/useUploadLimits'
import { formatFileSize } from '@/lib/format'
import { describeLimits, maxFileSizeMb, MIB, typeLimitFor } from '@/lib/uploadLimits'
import type { SplitReason } from '@/lib/uploadRequests'
import { ACCEPTED_FILE_TYPES, type IngestResponse } from '@/types/upload'
import './FileUpload.css'

/** Error code for a file over the limit of the service that processes it. */
const TOO_LARGE_FOR_TYPE = 'too-large-for-type'

/**
 * Say why a file was refused. The library's own text lists every accepted type.
 */
function describeRejection({ file, errors }: FileRejection, maxMb: number): string {
  // It names the smaller limit, so it says more than the general one
  const forType = errors.find((error) => error.code === TOO_LARGE_FOR_TYPE)
  if (forType) return `${file.name}: ${forType.message}`

  switch (errors[0]?.code) {
    case ErrorCode.FileInvalidType:
      return `${file.name}: this file type is not supported`
    case ErrorCode.FileTooLarge:
      return `${file.name}: this file is ${formatFileSize(file.size)}. Files over ${maxMb} MB cannot be uploaded.`
    default:
      return `${file.name}: ${errors[0]?.message || 'Invalid file'}`
  }
}

/** Say that an upload became several batches, and why if a limit did it. */
function describeParts(count: number, { number, size }: SplitReason): string {
  const causes = [number && 'number', size && 'size'].filter(Boolean)
  const because = causes.length > 0 ? ` because of their ${causes.join(' and ')}` : ''
  return `The files were sent in ${count} parts${because}. Each part is a batch of its own.`
}

/**
 * Get file type icon based on MIME type.
 */
function getFileIcon(mimeType: string): string {
  if (mimeType.startsWith('image/')) return '🖼️'
  if (mimeType.startsWith('audio/')) return '🎵'
  if (mimeType.startsWith('video/')) return '🎬'
  if (mimeType === 'application/pdf') return '📄'
  if (mimeType.includes('word') || mimeType.includes('document')) return '📝'
  if (mimeType.includes('excel') || mimeType.includes('spreadsheet')) return '📊'
  if (mimeType.includes('powerpoint') || mimeType.includes('presentation')) return '📽️'
  if (mimeType.startsWith('text/')) return '📃'
  return '📁'
}

export function FileUpload() {
  const {
    files,
    isUploading,
    uploadProgress,
    error,
    responses,
    splitReason,
    addFiles,
    removeFile,
    clearFiles,
    setError,
  } = useUploadStore()

  const { upload } = useUpload()
  const limits = useUploadLimits()
  const maxMb = maxFileSizeMb(limits)

  const checkTypeLimit = useCallback(
    (file: File) => {
      const limit = typeLimitFor(limits, file.name)
      if (!limit || file.size <= limit.max_file_size_mb * MIB) return null
      return {
        code: TOO_LARGE_FOR_TYPE,
        message: `this file is ${formatFileSize(file.size)}. ${limit.label} over ${limit.max_file_size_mb} MB cannot be processed.`,
      }
    },
    [limits]
  )

  // Why files of the last choice were left out, one line for each
  const [refusal, setRefusal] = useState<string | null>(null)

  const handleRetry = useCallback(() => {
    // Clear the error and retry the upload
    setError(null)
    upload()
  }, [setError, upload])

  const onDrop = useCallback(
    (acceptedFiles: File[], fileRejections: FileRejection[]) => {
      const lines = fileRejections.map((rejection) => describeRejection(rejection, maxMb))
      setRefusal(lines.join('\n') || null)
      if (acceptedFiles.length > 0) addFiles(acceptedFiles)
    },
    [addFiles, maxMb]
  )

  const { getRootProps, getInputProps, isDragActive, isDragReject } = useDropzone({
    onDrop,
    accept: ACCEPTED_FILE_TYPES,
    maxSize: maxMb * MIB,
    validator: checkTypeLimit,
    disabled: isUploading,
  })

  const totalSize = useMemo(() => files.reduce((acc, f) => acc + f.size, 0), [files])

  const dropzoneClassName = useMemo(() => {
    const classes = ['dropzone']
    if (isDragActive) classes.push('dropzone--active')
    if (isDragReject) classes.push('dropzone--reject')
    if (isUploading) classes.push('dropzone--disabled')
    return classes.join(' ')
  }, [isDragActive, isDragReject, isUploading])

  return (
    <div className="file-upload">
      <div {...getRootProps()} className={dropzoneClassName}>
        <input {...getInputProps()} />
        <div className="dropzone-content">
          <div className="dropzone-icon">📁</div>
          {isDragActive ? (
            <p>Drop the files here...</p>
          ) : (
            <>
              <p>Drag and drop files here, or click to select files</p>
              <span className="dropzone-hint">
                {describeLimits(limits)}. Supported: PDF, images, audio, video, documents
              </span>
            </>
          )}
        </div>
      </div>

      {refusal && <ProblemAlert message={refusal} onDismiss={() => setRefusal(null)} />}
      {error && (
        <ProblemAlert
          message={error}
          onDismiss={() => setError(null)}
          onRetry={files.length > 0 ? handleRetry : undefined}
        />
      )}

      {files.length > 0 && (
        <div className="file-list">
          <div className="file-list-header">
            <h4>Selected Files ({files.length})</h4>
            <span className="file-list-size">Total: {formatFileSize(totalSize)}</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={clearFiles}
              disabled={isUploading}
            >
              Clear All
            </button>
          </div>

          <ul className="file-items">
            {files.map((file) => (
              <li key={file.id} className="file-item">
                <span className="file-icon">{getFileIcon(file.type)}</span>
                <div className="file-info">
                  <span className="file-name" title={file.name}>
                    {file.name}
                  </span>
                  <span className="file-meta">
                    {file.type || 'Unknown type'} • {formatFileSize(file.size)}
                  </span>
                </div>
                <button
                  type="button"
                  className="file-remove"
                  onClick={() => removeFile(file.id)}
                  disabled={isUploading}
                  aria-label={`Remove ${file.name}`}
                >
                  ×
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {isUploading && (
        <div className="upload-progress">
          <div className="progress-bar">
            <div className="progress-fill" style={{ width: `${uploadProgress}%` }} />
          </div>
          <span className="progress-text">Uploading... {uploadProgress}%</span>
        </div>
      )}

      {responses.length > 0 && (
        <div className="upload-success" role="status">
          <span className="success-icon">✓</span>
          <div className="success-content">
            {responses.length > 1 && <p>{describeParts(responses.length, splitReason)}</p>}
            {responses.map((response) => (
              <UploadResult key={response.batch_id} response={response} />
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

interface ProblemAlertProps {
  message: string
  onDismiss: () => void
  /** Leave out when there is nothing to repeat */
  onRetry?: () => void
}

function ProblemAlert({ message, onDismiss, onRetry }: ProblemAlertProps) {
  return (
    <div className="upload-error" role="alert">
      <span className="error-icon">⚠️</span>
      <div className="error-content">
        <span className="error-message">{message}</span>
        {onRetry && (
          <button
            type="button"
            className="btn btn-retry"
            onClick={onRetry}
            aria-label="Retry upload"
          >
            Retry
          </button>
        )}
      </div>
      <button
        type="button"
        className="error-dismiss"
        onClick={onDismiss}
        aria-label="Dismiss error"
      >
        ×
      </button>
    </div>
  )
}

function UploadResult({ response }: { response: IngestResponse }) {
  const rejectedTitleId = useId()

  return (
    <div className="upload-result">
      <strong>{response.message}</strong>
      <p>Batch ID: {response.batch_id}</p>
      {response.tracked === false && (
        <p>
          The files were stored, but background processing is turned off on this server. They will
          not be processed now.
        </p>
      )}
      {response.rejected && response.rejected.length > 0 && (
        <div className="rejected-files">
          <p id={rejectedTitleId}>Files not accepted</p>
          <ul className="job-list" aria-labelledby={rejectedTitleId}>
            {response.rejected.map((file, index) => (
              // Names can repeat and the list never changes
              <li key={index}>
                {file.filename}: {file.reason}
              </li>
            ))}
          </ul>
        </div>
      )}
      {/* For a tracked batch, the status panel lists the files */}
      {!response.tracked && (
        <ul className="job-list">
          {response.jobs.map((job) => (
            <li key={job.job_id}>
              {job.filename} - {response.tracked === false ? 'stored' : job.status}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
