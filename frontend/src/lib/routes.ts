/**
 * Page addresses, kept in the URL hash so links and the back button work.
 */

import { BATCH_STATUSES } from '@/types/batch'
import type { BatchStatus } from '@/types/upload'

export interface HistoryQuery {
  status: BatchStatus | null
  /** Page number, starting at 1 */
  page: number
}

export type Route =
  { view: 'upload' } | ({ view: 'history' } & HistoryQuery) | { view: 'batch'; batchId: string }

export const UPLOAD_HREF = '#/'

export function historyHref({ status, page }: Partial<HistoryQuery> = {}): string {
  const params = new URLSearchParams()
  if (status) params.set('status', status)
  if (page && page > 1) params.set('page', String(page))
  const query = params.toString()
  return query ? `#/history?${query}` : '#/history'
}

export function batchHref(batchId: string): string {
  return `#/batch/${encodeURIComponent(batchId)}`
}

/** Read a URL hash. Anything unknown opens the upload page. */
export function parseRoute(hash: string): Route {
  const [path, query] = hash.replace(/^#/, '').split('?')

  if (path === '/history') {
    const params = new URLSearchParams(query)
    const page = Number(params.get('page'))
    return {
      view: 'history',
      status: BATCH_STATUSES.find((status) => status === params.get('status')) ?? null,
      page: Number.isSafeInteger(page) && page > 0 ? page : 1,
    }
  }

  // The ID ends up in API URLs, so accept only characters an ID can have
  const batchId = /^\/batch\/([\w-]+)$/.exec(path)?.[1]
  return batchId ? { view: 'batch', batchId } : { view: 'upload' }
}
