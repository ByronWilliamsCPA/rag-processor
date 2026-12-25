import { useEffect, useState } from 'react'
import axios from 'axios'
import { apiUrl } from '@/lib/api'
import './ApiStatus.css'

const POLL_INTERVAL_MS = 30_000
const REQUEST_TIMEOUT_MS = 10_000

interface ReadinessReport {
  status: 'ready' | 'unavailable'
  version?: string
  uploads_available: boolean
}

type ApiState =
  | { kind: 'checking' }
  | { kind: 'connected'; report: ReadinessReport }
  | { kind: 'no-uploads'; report: ReadinessReport }
  | { kind: 'offline'; reason: string }

/** An HTML page with status 200 is not a report, so look at the body. */
function isReadinessReport(data: unknown): data is ReadinessReport {
  return (
    typeof data === 'object' &&
    data !== null &&
    'uploads_available' in data &&
    typeof data.uploads_available === 'boolean'
  )
}

function stateFor(report: ReadinessReport): ApiState {
  return { kind: report.uploads_available ? 'connected' : 'no-uploads', report }
}

/** Say what is wrong, without the status codes and library messages. */
function describeFailure(err: unknown): string {
  const response = axios.isAxiosError(err) ? err.response : undefined
  if (!response) return 'The server could not be reached. Check your connection.'
  if (response.status === 401 || response.status === 403) {
    return 'You are signed out. Reload the page to sign in again.'
  }
  return 'The server is not available right now.'
}

async function fetchApiState(signal: AbortSignal): Promise<ApiState> {
  try {
    // Not /health/live: that answers while the dependencies of an upload are down
    const { data } = await axios.get<unknown>(apiUrl('/health/ready'), {
      signal,
      timeout: REQUEST_TIMEOUT_MS,
    })
    return isReadinessReport(data)
      ? stateFor(data)
      : { kind: 'offline', reason: 'The server did not return a health report' }
  } catch (err) {
    // A server that is not ready answers 503 with its report in `detail`
    const detail = axios.isAxiosError<{ detail?: unknown }>(err)
      ? err.response?.data?.detail
      : undefined
    return isReadinessReport(detail)
      ? stateFor(detail)
      : { kind: 'offline', reason: describeFailure(err) }
  }
}

export function ApiStatus() {
  const [state, setState] = useState<ApiState>({ kind: 'checking' })

  useEffect(() => {
    const controller = new AbortController()

    // The last result stays on screen while the next check runs.
    const checkHealth = async () => {
      const next = await fetchApiState(controller.signal)
      if (!controller.signal.aborted) {
        setState(next)
      }
    }

    void checkHealth()
    const interval = setInterval(() => void checkHealth(), POLL_INTERVAL_MS)
    return () => {
      clearInterval(interval)
      controller.abort()
    }
  }, [])

  // The live region stays mounted, so a screen reader announces a change of state.
  return (
    <div aria-live="polite">
      {state.kind === 'checking' && (
        <div className="api-status api-status--loading">
          <span className="api-status__indicator" aria-hidden="true"></span>
          <span>Checking API connection...</span>
        </div>
      )}

      {state.kind === 'offline' && (
        <div className="api-status api-status--error">
          <span className="api-status__indicator" aria-hidden="true"></span>
          <div>
            <strong>API Offline</strong>
            <p>{state.reason}</p>
            {import.meta.env.DEV && <small>Make sure the backend is running on port 8000</small>}
          </div>
        </div>
      )}

      {state.kind === 'no-uploads' && (
        <div className="api-status api-status--error">
          <span className="api-status__indicator" aria-hidden="true"></span>
          <div>
            <strong>Uploads Unavailable</strong>
            <p>
              The server cannot take uploads right now. Try again in a few minutes. If it goes on,
              tell your operator.
            </p>
            {state.report.version && <small>Version: {state.report.version}</small>}
          </div>
        </div>
      )}

      {state.kind === 'connected' && (
        <div className="api-status api-status--connected">
          <span className="api-status__indicator" aria-hidden="true"></span>
          <div>
            <strong>API Connected</strong>
            <p>Status: {state.report.status}</p>
            {state.report.version && <small>Version: {state.report.version}</small>}
          </div>
        </div>
      )}
    </div>
  )
}
