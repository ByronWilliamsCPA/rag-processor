import { useEffect, useState } from 'react'
import axios from 'axios'
import { apiUrl } from '@/lib/api'
import './ApiStatus.css'

const POLL_INTERVAL_MS = 30_000
const REQUEST_TIMEOUT_MS = 10_000

interface HealthReport {
  status: 'ok'
  version?: string
}

type ApiState =
  | { kind: 'checking' }
  | { kind: 'connected'; health: HealthReport }
  | { kind: 'offline'; reason: string }

/** An HTML page with status 200 is not a health report, so look at the body. */
function isHealthReport(data: unknown): data is HealthReport {
  return typeof data === 'object' && data !== null && 'status' in data && data.status === 'ok'
}

async function fetchApiState(signal: AbortSignal): Promise<ApiState> {
  try {
    const { data } = await axios.get<unknown>(apiUrl('/health/live'), {
      signal,
      timeout: REQUEST_TIMEOUT_MS,
    })
    return isHealthReport(data)
      ? { kind: 'connected', health: data }
      : { kind: 'offline', reason: 'The server did not return a health report' }
  } catch (err) {
    return {
      kind: 'offline',
      reason: err instanceof Error ? err.message : 'Failed to connect to API',
    }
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

      {state.kind === 'connected' && (
        <div className="api-status api-status--connected">
          <span className="api-status__indicator" aria-hidden="true"></span>
          <div>
            <strong>API Connected</strong>
            <p>Status: {state.health.status}</p>
            {state.health.version && <small>Version: {state.health.version}</small>}
          </div>
        </div>
      )}
    </div>
  )
}
