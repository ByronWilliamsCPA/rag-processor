/**
 * Hook for the page selected in the URL hash.
 */

import { useMemo, useSyncExternalStore } from 'react'
import { parseRoute, type Route } from '@/lib/routes'

function subscribe(onChange: () => void): () => void {
  window.addEventListener('hashchange', onChange)
  return () => window.removeEventListener('hashchange', onChange)
}

export function useHashRoute(): Route {
  const hash = useSyncExternalStore(subscribe, () => window.location.hash)
  return useMemo(() => parseRoute(hash), [hash])
}

/** Go to another page. For links, use an `href` instead. */
export function navigate(href: string): void {
  window.location.hash = href
}
