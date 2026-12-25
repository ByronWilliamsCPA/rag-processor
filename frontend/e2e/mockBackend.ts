/**
 * In-memory stand-in for the backend: REST through page.route and live updates
 * through page.routeWebSocket.
 */

import type { Page, Route, WebSocketRoute } from '@playwright/test'

const USER = { email: 'dev@localhost', user_id: 'dev-bypass', groups: [] }

const UPLOAD_LIMITS = {
  max_file_size_mb: 100,
  max_files_per_upload: 100,
  max_upload_total_mb: 500,
  type_limits: [
    { label: 'PDF and image files', extensions: ['.pdf', '.png'], max_file_size_mb: 50 },
  ],
}

export interface MockJob {
  job_id: string
  filename: string
  pipeline: string
  status: 'queued' | 'processing' | 'completed' | 'failed'
  file_size_bytes: number
  error_code: string | null
  error_message: string | null
  suggested_action: string | null
  has_result: boolean
}

export interface MockBatch {
  batch_id: string
  created_at: string
  jobs: MockJob[]
}

export function minutesAgo(minutes: number): string {
  return new Date(Date.now() - minutes * 60_000).toISOString()
}

export function mockJob(filename: string, overrides: Partial<MockJob> = {}): MockJob {
  return {
    job_id: `job-${filename.replace(/\W/g, '-')}`,
    filename,
    pipeline: 'doc_processing',
    status: 'queued',
    file_size_bytes: 482_133,
    error_code: null,
    error_message: null,
    suggested_action: null,
    has_result: false,
    ...overrides,
  }
}

function batchStatus(jobs: MockJob[]): string {
  const count = (status: MockJob['status']) => jobs.filter((job) => job.status === status).length
  if (count('completed') === jobs.length) return 'completed'
  if (count('failed') === jobs.length) return 'failed'
  if (count('completed') + count('failed') === jobs.length) return 'partial'
  return count('queued') === jobs.length ? 'queued' : 'processing'
}

function summarize(batch: MockBatch) {
  return {
    batch_id: batch.batch_id,
    status: batchStatus(batch.jobs),
    total_files: batch.jobs.length,
    completed_files: batch.jobs.filter((job) => job.status === 'completed').length,
    failed_files: batch.jobs.filter((job) => job.status === 'failed').length,
    created_at: batch.created_at,
    updated_at: batch.created_at,
  }
}

export class MockBackend {
  /** Newest first */
  batches: MockBatch[] = []
  /** Answer to an upload */
  ingestResponse: Record<string, unknown> = {}
  /** Answers to the next uploads, used before `ingestResponse` */
  ingestReplies: Array<{ status?: number; json: Record<string, unknown> }> = []
  /** Uploads received so far */
  uploads: Array<{ idempotencyKey: string | null }> = []
  /** Close code for new sockets, or null to accept them */
  refuseSocketsWith: number | null = null
  /** Method and path of every batch request */
  requests: string[] = []

  private sockets: WebSocketRoute[] = []

  static async install(page: Page): Promise<MockBackend> {
    const backend = new MockBackend()
    await page.route(/\/api\/v1\/user\/me$/, (route) => route.fulfill({ json: USER }))
    await page.route(/\/health\/ready$/, (route) =>
      route.fulfill({ json: { status: 'ready', uploads_available: true, checks: [] } })
    )
    await page.route(/\/api\/v1\/ingest\/limits$/, (route) =>
      route.fulfill({ json: UPLOAD_LIMITS })
    )
    await page.route(/\/api\/v1\/ingest$/, async (route) => {
      backend.uploads.push({
        idempotencyKey: await route.request().headerValue('idempotency-key'),
      })
      await route.fulfill(backend.ingestReplies.shift() ?? { json: backend.ingestResponse })
    })
    await page.route(/\/api\/v1\/batch(\/|\?|$)/, (route) => backend.answer(route))
    await page.routeWebSocket(/\/ws\/batch\//, (socket) => backend.accept(socket))
    return backend
  }

  /** Change a job and tell the page that something happened. */
  update(filename: string, changes: Partial<MockJob>): void {
    for (const batch of this.batches) {
      const job = batch.jobs.find((candidate) => candidate.filename === filename)
      if (!job) continue
      Object.assign(job, changes)
      const event = {
        event_id: `event-${Math.random()}`,
        event_type: `job_${job.status}`,
        batch_id: batch.batch_id,
        job_id: job.job_id,
        status: job.status,
        message: '',
        data: {},
        timestamp: new Date().toISOString(),
      }
      this.sockets.forEach((socket) => socket.send(JSON.stringify(event)))
    }
  }

  private accept(socket: WebSocketRoute): void {
    if (this.refuseSocketsWith !== null) {
      void socket.close({ code: this.refuseSocketsWith })
      return
    }
    this.sockets.push(socket)
    socket.onMessage((message) => {
      const { type } = JSON.parse(String(message)) as { type: string }
      if (type === 'ping') socket.send(JSON.stringify({ type: 'pong' }))
    })
    socket.send(JSON.stringify({ type: 'connected' }))
  }

  private answer(route: Route): Promise<void> {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname.replace(/^\/api\/v1\/batch\/?/, '')
    this.requests.push(`${request.method()} ${path}`)

    if (path === '') return this.answerList(route, url.searchParams)

    const [, jobId, action] = /^job\/([^/]+)\/(result|retry)$/.exec(path) ?? []
    if (jobId) return this.answerJob(route, jobId, action)

    const [batchId, results] = path.split('/')
    const batch = this.batches.find((candidate) => candidate.batch_id === batchId)
    if (!batch) return route.fulfill({ status: 404, json: { detail: 'Batch not found' } })
    if (results) return route.fulfill({ contentType: 'application/zip', body: 'PK' })
    return route.fulfill({
      json: { ...summarize(batch), created_by_email: USER.email, jobs: batch.jobs },
    })
  }

  private answerList(route: Route, params: URLSearchParams): Promise<void> {
    const status = params.get('status')
    const limit = Number(params.get('limit'))
    const offset = Number(params.get('offset'))
    const matches = this.batches
      .map(summarize)
      .filter((batch) => !status || batch.status === status)
    return route.fulfill({
      json: {
        batches: matches.slice(offset, offset + limit),
        total: matches.length,
        limit,
        offset,
      },
    })
  }

  private answerJob(route: Route, jobId: string, action: string): Promise<void> {
    const job = this.batches
      .flatMap((batch) => batch.jobs)
      .find((candidate) => candidate.job_id === jobId)
    if (!job) return route.fulfill({ status: 404, json: { detail: 'Job not found' } })

    if (action === 'result') {
      return route.fulfill({
        contentType: 'text/markdown',
        // Without this the browser hides the header when the API is on another origin
        headers: {
          'Access-Control-Expose-Headers': 'Content-Disposition',
          'Content-Disposition': `attachment; filename="${job.filename}.md"`,
        },
        body: `# ${job.filename}`,
      })
    }
    if (job.status !== 'failed') {
      return route.fulfill({ status: 409, json: { detail: 'Job is not failed' } })
    }
    Object.assign(job, {
      status: 'queued',
      error_code: null,
      error_message: null,
      suggested_action: null,
    })
    return route.fulfill({ status: 202, json: job })
  }
}
