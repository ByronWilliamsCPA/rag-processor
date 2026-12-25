/**
 * The size limits the browser checks before anything is sent.
 *
 * The server enforces its own limits; this only spares people a long upload that
 * would be refused.
 */

import { MAX_FILE_SIZE_MB, MAX_FILES_PER_REQUEST, MAX_REQUEST_SIZE_MB } from '@/types/upload'

/** A smaller limit for some file types, set by the service that processes them. */
export interface TypeLimit {
  label: string
  /** Lower case, with the dot */
  extensions: string[]
  max_file_size_mb: number
}

/** As returned by GET /api/v1/ingest/limits. */
export interface UploadLimits {
  max_file_size_mb: number
  /** Most files in one request */
  max_files_per_upload: number
  /** Largest combined size of the files in one request */
  max_upload_total_mb: number
  type_limits: TypeLimit[]
}

export const MIB = 1024 * 1024

function isTypeLimit(value: unknown): value is TypeLimit {
  if (typeof value !== 'object' || value === null) return false
  const { label, extensions, max_file_size_mb } = value as Partial<TypeLimit>
  return typeof label === 'string' && Array.isArray(extensions) && Number(max_file_size_mb) > 0
}

/** A proxy can answer with a page of its own, so look at what came back. */
export function parseUploadLimits(data: unknown): UploadLimits | null {
  if (typeof data !== 'object' || data === null) return null
  const { max_file_size_mb, max_files_per_upload, max_upload_total_mb, type_limits } =
    data as Partial<UploadLimits>
  if (!(Number(max_file_size_mb) > 0) || !Array.isArray(type_limits)) return null
  return {
    max_file_size_mb: Number(max_file_size_mb),
    max_files_per_upload: positiveOr(max_files_per_upload, MAX_FILES_PER_REQUEST),
    max_upload_total_mb: positiveOr(max_upload_total_mb, MAX_REQUEST_SIZE_MB),
    type_limits: type_limits.filter(isTypeLimit),
  }
}

function positiveOr(value: unknown, fallback: number): number {
  return Number(value) > 0 ? Number(value) : fallback
}

/** Most files to put in one request. */
export function maxFilesPerRequest(limits: UploadLimits | null): number {
  return Math.min(MAX_FILES_PER_REQUEST, limits?.max_files_per_upload ?? MAX_FILES_PER_REQUEST)
}

/** Largest combined size of the files to put in one request. */
export function maxRequestSizeMb(limits: UploadLimits | null): number {
  return Math.min(MAX_REQUEST_SIZE_MB, limits?.max_upload_total_mb ?? MAX_REQUEST_SIZE_MB)
}

/** Largest file that can be sent, whatever its type. */
export function maxFileSizeMb(limits: UploadLimits | null): number {
  // A file that is over the limit for a whole request cannot be sent either
  return Math.min(
    MAX_FILE_SIZE_MB,
    limits?.max_file_size_mb ?? MAX_FILE_SIZE_MB,
    maxRequestSizeMb(limits)
  )
}

/** The smaller limit that applies to a file of this name, if any. */
export function typeLimitFor(limits: UploadLimits | null, filename: string): TypeLimit | null {
  const name = filename.toLowerCase()
  const found = limits?.type_limits.find((limit) =>
    limit.extensions.some((extension) => name.endsWith(extension))
  )
  return found && found.max_file_size_mb < maxFileSizeMb(limits) ? found : null
}

/** The limits in words, e.g. `Max 90MB per file (PDF and image files: 50MB)`. */
export function describeLimits(limits: UploadLimits | null): string {
  const maximum = maxFileSizeMb(limits)
  const smaller = (limits?.type_limits ?? [])
    .filter((limit) => limit.max_file_size_mb < maximum)
    .map((limit) => `${limit.label}: ${limit.max_file_size_mb}MB`)
  const general = `Max ${maximum}MB per file`
  return smaller.length > 0 ? `${general} (${smaller.join('; ')})` : general
}
