/**
 * Divide the selected files over upload requests.
 */

import {
  MAX_FILES_PER_REQUEST,
  MAX_REQUEST_SIZE_BYTES,
  type Priority,
  type SelectedFile,
} from '@/types/upload'

export interface UploadRequest {
  files: SelectedFile[]
  priority: Priority
  /** Lets the server recognize a repeated request and not store it twice */
  idempotencyKey: string
}

/** A request that failed, and why. */
export interface UploadFailure {
  request: UploadRequest
  message: string
}

/** Longest list of file names in a message. */
const MAX_NAMES = 3

export function totalSize(files: File[]): number {
  return files.reduce((total, file) => total + file.size, 0)
}

/**
 * Put each file in the first request with room for it, or in a new one.
 *
 * A request that failed before is used again when its files and priority are
 * still the same, so that it keeps its key. Files left over after a partly
 * failed upload always end up in the same requests, because each of them had no
 * room in the requests before its own.
 */
export function planRequests(
  files: SelectedFile[],
  priority: Priority,
  failedRequests: UploadRequest[]
): UploadRequest[] {
  const groups: SelectedFile[][] = []
  for (const file of files) {
    const group = groups.find(
      (group) =>
        group.length < MAX_FILES_PER_REQUEST &&
        totalSize(group) + file.size <= MAX_REQUEST_SIZE_BYTES
    )
    if (group) group.push(file)
    else groups.push([file])
  }

  return groups.map(
    (group) =>
      failedRequests.find(
        (request) => request.priority === priority && hasSameFiles(request.files, group)
      ) ?? { files: group, priority, idempotencyKey: randomUuid() }
  )
}

function hasSameFiles(a: SelectedFile[], b: SelectedFile[]): boolean {
  return a.length === b.length && a.every((file, index) => file.id === b[index].id)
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
