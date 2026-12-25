/**
 * Save a file received from the API on the user's computer.
 */

const EXTENSIONS: Record<string, string> = {
  'application/json': '.json',
  'application/zip': '.zip',
  'text/markdown': '.md',
  'text/plain': '.txt',
}

/**
 * Read the file name from a Content-Disposition header.
 *
 * Returns null when there is none. That is also the case when the API is on
 * another origin and does not list the header in Access-Control-Expose-Headers.
 */
export function filenameFromDisposition(header: string | null | undefined): string | null {
  if (!header) return null

  const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header)?.[1]
  if (encoded) {
    try {
      return decodeURIComponent(encoded.trim())
    } catch {
      // Badly encoded, so fall through to the plain name
    }
  }
  return /filename="?([^";]+)"?/i.exec(header)?.[1].trim() ?? null
}

/** File extension for a Content-Type header, or an empty string if unknown. */
export function extensionForType(contentType: string | null | undefined): string {
  return EXTENSIONS[(contentType ?? '').split(';')[0].trim().toLowerCase()] ?? ''
}

/** Hand the data to the browser as a file download. */
export function saveBlob(data: Blob, filename: string): void {
  const url = URL.createObjectURL(data)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.append(link)
  link.click()
  link.remove()
  // Some browsers read the URL after click() returns, so do not revoke it yet
  setTimeout(() => URL.revokeObjectURL(url), 30_000)
}
