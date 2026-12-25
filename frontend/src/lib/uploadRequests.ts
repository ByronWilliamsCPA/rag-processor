/**
 * Divide the selected files over upload requests.
 */

import { maxFilesPerRequest, maxRequestSizeMb, MIB, type UploadLimits } from '@/lib/uploadLimits'
import type { Priority, SelectedFile } from '@/types/upload'

export interface UploadRequest {
  files: SelectedFile[]
  priority: Priority
  /** Lets the server recognize a repeated request and not store it twice */
  idempotencyKey: string
  /** The last attempt was refused as too large */
  tooLarge?: boolean
  /** An attempt ended without saying whether the files were stored */
  mayBeStored?: boolean
}

/** A request that failed, and why. */
export interface UploadFailure {
  request: UploadRequest
  message: string
}

/** Which limits on a single request an upload is over. */
export interface SplitReason {
  number: boolean
  size: boolean
}

/** Longest list of file names in a message. */
const MAX_NAMES = 3

/**
 * Whether the files of a failed request may be stored all the same. The server
 * answers 4xx or 503 before it keeps anything; 409 means that an earlier attempt
 * is still running.
 */
export function mayHaveStored(status: number | undefined): boolean {
  return status === undefined || status === 409 || (status >= 500 && status !== 503)
}

export function totalSize(files: File[]): number {
  return files.reduce((total, file) => total + file.size, 0)
}

/**
 * Why these files cannot all go in one request. Neither is true when they could,
 * even if `planRequests` keeps some apart to repeat a failed request.
 */
export function splitReason(files: SelectedFile[], limits: UploadLimits | null): SplitReason {
  return {
    number: files.length > maxFilesPerRequest(limits),
    size: totalSize(files) > maxRequestSizeMb(limits) * MIB,
  }
}

/**
 * Put each file in the first request with room for it, or in a new one.
 *
 * A request that failed is sent again as it was, with its key, as long as all of
 * its files are still selected with the same priority. Files added since then go
 * into requests of their own. One that was refused as too large, and cannot have
 * stored anything, is divided again, because the limits may have changed.
 */
export function planRequests(
  files: SelectedFile[],
  priority: Priority,
  failedRequests: UploadRequest[],
  limits: UploadLimits | null = null
): UploadRequest[] {
  const maxFiles = maxFilesPerRequest(limits)
  const maxBytes = maxRequestSizeMb(limits) * MIB
  // #CRITICAL: Data integrity: a request that got no answer may have been stored.
  // #VERIFY: never regroup its files, or they are stored a second time.
  const selected = new Set(files.map((file) => file.id))
  const repeated = failedRequests.filter(
    (request) =>
      !(request.tooLarge && !request.mayBeStored) &&
      request.priority === priority &&
      request.files.every((file) => selected.has(file.id))
  )
  const repeatedIds = new Set(repeated.flatMap((request) => request.files.map((file) => file.id)))

  const groups: SelectedFile[][] = []
  for (const file of files.filter((file) => !repeatedIds.has(file.id))) {
    const group = groups.find(
      (group) => group.length < maxFiles && totalSize(group) + file.size <= maxBytes
    )
    if (group) group.push(file)
    else groups.push([file])
  }

  return [
    ...repeated,
    ...groups.map((group) => ({ files: group, priority, idempotencyKey: randomUuid() })),
  ]
}

/**
 * Say what went wrong, with one line per reason. The files are only named when
 * it is not simply all of them for the same reason.
 */
export function describeFailures(failures: UploadFailure[], requestCount: number): string {
  const filesByMessage = new Map<string, SelectedFile[]>()
  for (const { request, message } of failures) {
    filesByMessage.set(message, [...(filesByMessage.get(message) ?? []), ...request.files])
  }
  if (filesByMessage.size === 1 && failures.length === requestCount) return failures[0].message

  return Array.from(
    filesByMessage,
    ([message, files]) => `Not uploaded: ${listNames(files)}. ${message}`
  ).join('\n')
}

function listNames(files: File[]): string {
  const names = files.slice(0, MAX_NAMES).map((file) => file.name)
  const rest = files.length - names.length
  return names.join(', ') + (rest > 0 ? ` and ${rest} more` : '')
}

/**
 * Random UUID (version 4). `crypto.randomUUID` is missing on plain http pages,
 * other than localhost.
 */
function randomUuid(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40 // Version
  bytes[8] = (bytes[8] & 0x3f) | 0x80 // Variant
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5')
}
