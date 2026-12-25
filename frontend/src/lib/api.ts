/**
 * Where the backend lives. Every request and WebSocket URL is built here.
 *
 * By default the UI and the API share one origin: the Vite dev server and the
 * production nginx both proxy /api, /health and /ws to the backend. Set
 * VITE_API_URL only when the API is served from another origin.
 */

/** A path on the backend, starting with a slash. */
export type ApiPath = `/${string}`

/**
 * Turn the configured API URL into an origin, or '' for the page's own origin.
 *
 * Callers append full paths such as /api/v1/ingest, so a value with a path of
 * its own (for example "/api") would produce /api/api/v1/ingest. Such a value is
 * reported and ignored, which leaves the same-origin default in place.
 */
export function resolveApiOrigin(configured: string | undefined): string {
  const value = configured?.trim() ?? ''
  if (value === '') {
    return ''
  }

  const url = URL.canParse(value) ? new URL(value) : null
  const isBareOrigin =
    url !== null &&
    (url.protocol === 'http:' || url.protocol === 'https:') &&
    url.pathname === '/' &&
    !(url.search || url.hash || url.username || url.password)

  if (!isBareOrigin) {
    console.error(
      `VITE_API_URL must be an origin such as https://api.example.com, got "${value}". ` +
        'Ignoring it and calling the API on the origin that serves this page.'
    )
    return ''
  }
  return url.origin
}

const API_ORIGIN = resolveApiOrigin(import.meta.env.VITE_API_URL)

/** URL for an HTTP request to the backend. */
export function apiUrl(path: ApiPath): string {
  return `${API_ORIGIN}${path}`
}

/** URL for a WebSocket connection to the backend: wss for https, ws for http. */
export function wsUrl(path: ApiPath): string {
  const url = new URL(path, API_ORIGIN || window.location.origin)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  return url.toString()
}
