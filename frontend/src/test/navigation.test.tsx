/**
 * Tests of the whole page: moving between upload, history and batch status.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import App from '@/App'
import { useUploadStore } from '@/store/uploadStore'
import type { BatchPage, BatchSummary } from '@/types/batch'
import { batch, job, summary } from './batchFixtures'
import { FakeWebSocket } from './fakeWebSocket'
import { mockApi, mockNetworkDown, restoreApi, type MockRequest } from './mockApi'

vi.mock('@/components/ApiStatus', () => ({ ApiStatus: () => null }))
vi.mock('@/components/Header', () => ({ Header: () => null }))
// The server's limits are tested in uploadLimits.test.tsx
vi.mock('@/hooks/useUploadLimits', () => ({ useUploadLimits: () => null }))

const LIST = 'GET /api/v1/batch'
const INGEST = 'POST /api/v1/ingest'

function page(batches: BatchSummary[], total = batches.length, offset = 0) {
  return { body: { batches, total, limit: 20, offset } satisfies BatchPage }
}

function open(hash: string) {
  window.location.hash = hash
  render(<App />)
}

/** Follow a link. jsdom changes the hash but announces it later. */
async function follow(name: string | RegExp) {
  fireEvent.click(screen.getByRole('link', { name }))
  await act(() => new Promise((resolve) => setTimeout(resolve, 0)))
}

function rows(): HTMLElement[] {
  return within(screen.getByRole('list', { name: 'Batches' })).getAllByRole('link')
}

function lastQuery(requests: MockRequest[]): Record<string, string> {
  return Object.fromEntries(requests[requests.length - 1].params)
}

describe('navigation', () => {
  beforeEach(() => {
    FakeWebSocket.install()
    vi.stubGlobal('scrollTo', vi.fn())
    useUploadStore.getState().reset()
  })

  afterEach(() => {
    restoreApi()
    vi.unstubAllGlobals()
    vi.useRealTimers()
    window.history.replaceState(null, '', '/')
  })

  describe('recent batches', () => {
    it('lists batches with their progress, status and age', async () => {
      vi.useFakeTimers({ now: Date.parse('2026-12-25T10:05:10Z'), toFake: ['Date'] })
      const requests = mockApi({
        [LIST]: page([
          summary({ batch_id: 'aaaa1111-2222', total_files: 1, completed_files: 1 }),
          summary({
            batch_id: 'bbbb1111-2222',
            status: 'partial',
            completed_files: 2,
            failed_files: 1,
            created_at: '2026-12-25T07:00:00+00:00',
          }),
        ]),
      })
      open('#/history')

      expect(screen.getByRole('status')).toHaveTextContent('Loading batches...')
      expect(await screen.findByText('Showing 1 to 2 of 2')).toBeInTheDocument()

      const [first, second] = rows()
      expect(first).toHaveTextContent('Batch aaaa1111')
      expect(first).toHaveTextContent('1 file • 5 minutes ago')
      expect(first).toHaveTextContent('Completed')
      expect(second).toHaveTextContent('3 files • 3 hours ago')
      expect(second).toHaveTextContent('3 of 3 finished, 1 failed')
      expect(second).toHaveTextContent('Partly failed')
      expect(lastQuery(requests)).toEqual({ limit: '20', offset: '0' })
      expect(requests[0].withCredentials).toBe(true)
    })

    it('filters by status and goes back to the first page', async () => {
      const requests = mockApi({ [LIST]: page([summary({ status: 'failed' })], 45, 20) })
      open('#/history?page=2')
      await screen.findByText('Showing 21 to 21 of 45')

      fireEvent.change(screen.getByLabelText('Status:'), { target: { value: 'failed' } })

      await waitFor(() =>
        expect(lastQuery(requests)).toEqual({ status: 'failed', limit: '20', offset: '0' })
      )
      expect(window.location.hash).toBe('#/history?status=failed')
      expect(screen.getByLabelText('Status:')).toHaveValue('failed')
    })

    it('moves between pages and stops at both ends', async () => {
      const requests = mockApi({
        [LIST]: ({ params }) => page([summary()], 25, Number(params.get('offset'))),
      })
      open('#/history')
      expect(await screen.findByText('Page 1 of 2')).toBeInTheDocument()
      const previous = screen.getByRole('button', { name: 'Previous' })
      const next = screen.getByRole('button', { name: 'Next' })
      expect(previous).toHaveAttribute('aria-disabled', 'true')
      fireEvent.click(previous)
      expect(requests).toHaveLength(1)

      fireEvent.click(next)
      expect(await screen.findByText('Page 2 of 2')).toBeInTheDocument()
      expect(await screen.findByText('Showing 21 to 21 of 25')).toBeInTheDocument()
      expect(lastQuery(requests)).toEqual({ limit: '20', offset: '20' })
      expect(next).toHaveAttribute('aria-disabled', 'true')
    })

    it('does not change page while the next filter is loading', async () => {
      mockApi({
        [LIST]: ({ params }) =>
          params.get('status') ? new Promise<never>(() => {}) : page([summary()], 45, 0),
      })
      open('#/history')
      await screen.findByText('Page 1 of 3')

      fireEvent.change(screen.getByLabelText('Status:'), { target: { value: 'failed' } })
      await waitFor(() => expect(window.location.hash).toBe('#/history?status=failed'))
      const next = screen.getByRole('button', { name: 'Next' })

      expect(next).toHaveAttribute('aria-disabled', 'true')
      fireEvent.click(next)
      expect(window.location.hash).toBe('#/history?status=failed')
    })

    it('invites to upload when there are no batches', async () => {
      mockApi({ [LIST]: page([]) })
      open('#/history')
      expect(await screen.findByText(/You have no batches yet/)).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Upload files' })).toHaveAttribute('href', '#/')
      expect(screen.queryByRole('navigation', { name: 'Pages of batches' })).toBeNull()
    })

    it('offers to show all when the filter matches nothing', async () => {
      mockApi({ [LIST]: page([]) })
      open('#/history?status=failed')
      expect(await screen.findByText(/No batches with the status “Failed”/)).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Show all' })).toHaveAttribute('href', '#/history')
    })

    it('leads back from a page that is past the end', async () => {
      mockApi({ [LIST]: page([], 5, 160) })
      open('#/history?page=9')
      expect(await screen.findByText(/no batches on this page/)).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Go to the first page' })).toBeInTheDocument()
    })

    it('explains a failure and loads the list on request', async () => {
      mockNetworkDown()
      open('#/history')
      expect(await screen.findByRole('alert')).toHaveTextContent('Could not load your batches')

      mockApi({ [LIST]: page([summary()]) })
      fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(await screen.findByText('Showing 1 to 1 of 1')).toBeInTheDocument()
    })

    it.each([
      [429, 'Too many requests. Wait a minute, then try again.'],
      [500, 'Could not load your batches. Try again in a few minutes.'],
    ])('does not blame the connection for a %i answer', async (status, message) => {
      mockApi({ [LIST]: { status } })
      open('#/history')
      expect(await screen.findByRole('alert')).toHaveTextContent(message)
    })

    it('shows the answer to the latest filter when answers arrive out of order', async () => {
      let answerFirst: () => void = () => {}
      mockApi({
        [LIST]: ({ params }) =>
          params.get('status')
            ? page([summary({ batch_id: 'failed-1', status: 'failed' })])
            : new Promise((resolve) => {
                answerFirst = () => resolve(page([summary({ batch_id: 'any-1' })]))
              }),
      })
      open('#/history')
      fireEvent.change(await screen.findByLabelText('Status:'), { target: { value: 'failed' } })
      await screen.findByText('Batch failed-1')

      await act(async () => answerFirst())
      expect(screen.getByText('Batch failed-1')).toBeInTheDocument()
      expect(screen.queryByText('Batch any-1')).not.toBeInTheDocument()
    })
  })

  it('opens a batch from the list and comes back with the browser back button', async () => {
    const id = 'aaaa1111-2222'
    mockApi({
      [LIST]: page([summary({ batch_id: id, status: 'failed' })]),
      [`GET /api/v1/batch/${id}`]: { body: batch([job()], { batch_id: id, status: 'completed' }) },
    })
    open('#/history?status=failed')
    await screen.findByText('Showing 1 to 1 of 1')
    expect(document.title).toBe('Recent batches | RAG Processor')

    await follow(/Batch aaaa1111/)
    expect(await screen.findByText('report.pdf')).toBeInTheDocument()
    expect(window.location.hash).toBe(`#/batch/${id}`)
    expect(document.title).toBe('Batch aaaa1111 | RAG Processor')
    expect(screen.getByRole('main')).toHaveFocus()

    act(() => window.history.back())
    expect(await screen.findByText('Showing 1 to 1 of 1')).toBeInTheDocument()
    expect(screen.getByLabelText('Status:')).toHaveValue('failed')
  })

  it('opens a batch directly from its link', async () => {
    mockApi({ 'GET /api/v1/batch/batch-1': { body: batch([job()]) } })
    open('#/batch/batch-1')
    expect(await screen.findByText('report.pdf')).toBeInTheDocument()
    expect(document.body).toHaveFocus() // focus moves only on a change of page
  })

  it.each(['', '#/', '#/nonsense', '#/batch/', '#/batch/../user/me', '#/batch/%2e%2e'])(
    'opens the upload page for the address "%s"',
    (hash) => {
      const requests = mockApi({})
      open(hash)
      expect(screen.getByRole('heading', { name: 'Upload Files' })).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Upload' })).toHaveAttribute('aria-current', 'page')
      expect(requests).toHaveLength(0)
    }
  )

  describe('after an upload', () => {
    async function upload(tracked: boolean) {
      const requests = mockApi({
        [INGEST]: {
          body: {
            batch_id: 'batch-1',
            status: 'queued',
            total_files: 1,
            message: 'Successfully uploaded 1 file(s)',
            jobs: [job()],
            tracked,
            rejected: [],
          },
        },
        'GET /api/v1/batch/batch-1': { body: batch([job()]) },
      })
      open('')
      fireEvent.change(document.querySelector('input[type="file"]')!, {
        target: { files: [new File(['x'], 'report.pdf', { type: 'application/pdf' })] },
      })
      await screen.findByText('Selected Files (1)')
      fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
      await screen.findByText('Successfully uploaded 1 file(s)')
      return requests
    }

    it('follows the new batch', async () => {
      await upload(true)
      const files = await screen.findByRole('list', { name: 'Files in this batch' })
      expect(files).toHaveTextContent('report.pdf')
      expect(files).toHaveTextContent('Queued')
      expect(FakeWebSocket.latest.url).toContain('/ws/batch/batch-1')
    })

    it('follows every batch when the files went in several requests', async () => {
      let count = 0
      mockApi({
        [INGEST]: () => {
          count += 1
          return {
            body: {
              batch_id: `batch-${count}`,
              status: 'queued',
              total_files: 1,
              message: 'Successfully uploaded 1 file(s)',
              jobs: [],
              tracked: true,
            },
          }
        },
        'GET /api/v1/batch/batch-1': { body: batch([job({ filename: 'first.mp4' })]) },
        'GET /api/v1/batch/batch-2': {
          body: { ...batch([job({ filename: 'second.mp4' })]), batch_id: 'batch-2' },
        },
      })
      open('')
      const files = ['first.mp4', 'second.mp4'].map((name) =>
        Object.defineProperty(new File(['x'], name, { type: 'video/mp4' }), 'size', {
          value: 60 * 1024 * 1024,
        })
      )
      fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files } })
      await screen.findByText('Selected Files (2)')
      fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

      await waitFor(() =>
        expect(screen.getAllByRole('list', { name: 'Files in this batch' })).toHaveLength(2)
      )
      const [first, second] = screen.getAllByRole('list', { name: 'Files in this batch' })
      expect(first).toHaveTextContent('first.mp4')
      expect(second).toHaveTextContent('second.mp4')
      await waitFor(() => expect(FakeWebSocket.live).toHaveLength(2))
    })

    it('opens no status panel when the batch is not tracked', async () => {
      const requests = await upload(false)
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
      expect(screen.queryByRole('heading', { name: /^Batch/ })).not.toBeInTheDocument()
      expect(requests.map((request) => request.path)).toEqual(['/api/v1/ingest'])
      expect(FakeWebSocket.instances).toHaveLength(0)
    })
  })
})
