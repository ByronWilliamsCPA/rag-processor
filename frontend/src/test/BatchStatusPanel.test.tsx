import { StrictMode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { BatchStatusPanel } from '@/components/BatchStatusPanel'
import { batch, failedJob, job } from './batchFixtures'
import { batchEvent, FakeWebSocket } from './fakeWebSocket'
import { mockApi, mockNetworkDown, restoreApi, type MockReply } from './mockApi'

const SECOND = 1000
const GET_BATCH = 'GET /api/v1/batch/batch-1'

/** Let time pass, including requests that finish on the way. */
async function advance(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms))
}

async function renderPanel() {
  render(<BatchStatusPanel batchId="batch-1" />)
  await advance(0)
}

function row(filename: string): HTMLElement {
  return screen.getByText(filename).closest('li')!
}

describe('BatchStatusPanel', () => {
  let reply: MockReply

  beforeEach(() => {
    vi.useFakeTimers()
    FakeWebSocket.install()
    reply = {
      body: batch([
        job({ job_id: 'job-1', filename: 'report.pdf', status: 'completed', has_result: true }),
        job({
          job_id: 'job-2',
          filename: 'voice.wav',
          status: 'processing',
          pipeline: 'transcription',
        }),
        job({ job_id: 'job-3', filename: 'scan.pdf', status: 'queued', pipeline: 'ocr' }),
      ]),
    }
  })

  afterEach(() => {
    restoreApi()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  describe('contents', () => {
    it('shows the Batch ID in full, to be copied into a support request', async () => {
      mockApi({ [GET_BATCH]: { body: batch([job()]) } })
      await renderPanel()

      expect(screen.getByText('Batch ID: batch-1')).toBeInTheDocument()
    })

    it('shows progress and every file with its pipeline and status', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(screen.getByRole('status')).toHaveTextContent('1 of 3 finished')
      expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '1')
      expect(row('report.pdf')).toHaveTextContent('Document processing')
      expect(row('report.pdf')).toHaveTextContent('Completed')
      expect(row('voice.wav')).toHaveTextContent('Transcription')
      expect(row('voice.wav')).toHaveTextContent('Processing')
      expect(row('scan.pdf')).toHaveTextContent('Queued')
      expect(requests[0].withCredentials).toBe(true)
    })

    it('shows the explanation of a failure as the server sent it', async () => {
      reply = { body: batch([failedJob({ error_code: 'some_new_code' })], { status: 'failed' }) }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(screen.getByRole('status')).toHaveTextContent('1 of 1 finished, 1 failed')
      expect(row('report.pdf')).toHaveTextContent(
        'Processing took longer than 10 minutes and was stopped.'
      )
      expect(row('report.pdf')).toHaveTextContent(
        'Split the file into smaller parts and upload them again.'
      )
    })

    it('explains when the batch does not exist, and stops asking', async () => {
      const requests = mockApi({})
      await renderPanel()

      expect(screen.getByRole('alert')).toHaveTextContent('This batch was not found')
      await advance(60 * SECOND)
      expect(requests).toHaveLength(1)
      expect(FakeWebSocket.instances).toHaveLength(0)
    })

    it('tries again on request', async () => {
      reply = { status: 401 }
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      expect(screen.getByRole('alert')).toHaveTextContent('You are signed out')

      reply = { body: batch([job()]) }
      fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
      await advance(0)

      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(row('report.pdf')).toHaveTextContent('Queued')
      expect(requests).toHaveLength(2)
    })
  })

  describe('time left', () => {
    const waiting = () => batch([job({ status: 'processing' })])
    const estimate = { low_seconds: 120, high_seconds: 240 }
    const words = /minutes left, judging by similar files processed recently/

    it('shows the estimate of the server while the batch is unfinished', async () => {
      mockApi({ [GET_BATCH]: { body: { ...waiting(), time_remaining: estimate } } })
      await renderPanel()

      expect(screen.getByText(words)).toHaveTextContent('About 2 to 4 minutes left')
    })

    it.each([
      ['there is none', { time_remaining: null }],
      ['the server does not send one', {}],
      ['the batch is finished', { time_remaining: estimate, status: 'completed' as const }],
    ])('shows nothing when %s', async (_, fields) => {
      mockApi({ [GET_BATCH]: { body: { ...waiting(), ...fields } } })
      await renderPanel()

      expect(screen.queryByText(/ left/)).not.toBeInTheDocument()
    })

    it('hides an estimate that can no longer be refreshed', async () => {
      let answer: MockReply = { body: { ...waiting(), time_remaining: estimate } }
      mockApi({ [GET_BATCH]: () => answer })
      await renderPanel()
      answer = { status: 500 }

      await advance(5 * SECOND)

      expect(screen.getByRole('alert')).toBeInTheDocument()
      expect(screen.queryByText(words)).not.toBeInTheDocument()
    })

    it('drops the estimate on a retry, which it did not count', async () => {
      const failed = batch(
        [failedJob({ job_id: 'job-1' }), job({ job_id: 'job-2', status: 'processing' })],
        { time_remaining: estimate }
      )
      let answered = false
      mockApi({
        [GET_BATCH]: () => {
          // Only the first answer: the one after the retry never arrives
          if (answered) return new Promise<MockReply>(() => {})
          answered = true
          return { body: failed }
        },
        'POST /api/v1/batch/job/job-1/retry': {
          status: 202,
          body: job({ job_id: 'job-1', status: 'queued' }),
        },
      })
      await renderPanel()
      expect(screen.getByText(words)).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Retry report.pdf' }))
      await advance(0)

      expect(screen.queryByText(words)).not.toBeInTheDocument()
    })
  })

  describe('files that are no longer stored', () => {
    const MESSAGE =
      'Some files are no longer stored here, so they are not listed. ' +
      'Upload them again if you still need their results.'

    it('says why a finished batch lists fewer files than it counts', async () => {
      const left = [job({ status: 'completed' })]
      mockApi({
        [GET_BATCH]: {
          body: batch(left, { status: 'partial', total_files: 2, failed_files: 1 }),
        },
      })
      await renderPanel()

      expect(screen.getByText(MESSAGE)).toBeInTheDocument()
    })

    it('says nothing while every file is listed', async () => {
      mockApi({ [GET_BATCH]: { body: batch([job({ status: 'completed' })]) } })
      await renderPanel()

      expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument()
    })
  })

  describe('incomplete results', () => {
    const warning = {
      code: 'pages_truncated',
      message:
        'Only the first 100 of 130 pages were processed. The other 30 page(s) are not in the result.',
      suggested_action: 'Split the document into smaller files and upload them again.',
    }

    it('says what a completed file is missing and keeps the download', async () => {
      reply = {
        body: batch([job({ status: 'completed', has_result: true, warnings: [warning] })], {
          status: 'completed',
          warning_files: 1,
        }),
      }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(screen.getByRole('status')).toHaveTextContent('1 of 1 finished, 1 incomplete')
      expect(row('report.pdf')).toHaveTextContent(`Incomplete result: ${warning.message}`)
      expect(row('report.pdf')).toHaveTextContent(warning.suggested_action)
      expect(
        screen.getByRole('button', { name: 'Download result for report.pdf' })
      ).toBeInTheDocument()
    })

    it('says nothing about a complete result', async () => {
      reply = {
        body: batch([job({ status: 'completed', has_result: true })], {
          status: 'completed',
          warning_files: 0,
        }),
      }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(row('report.pdf')).not.toHaveTextContent('Incomplete result')
      expect(screen.getByRole('status')).not.toHaveTextContent('incomplete')
    })
  })

  describe('updates', () => {
    it('polls every 5 seconds until the socket is connected', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      expect(requests).toHaveLength(1)
      expect(screen.getByText('Checking for updates regularly.')).toBeInTheDocument()

      await advance(5 * SECOND)
      expect(requests).toHaveLength(2)

      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      expect(requests).toHaveLength(3) // catches up on what happened before
      expect(screen.getByText('Updating live.')).toBeInTheDocument()

      await advance(20 * SECOND)
      expect(requests).toHaveLength(3)
    })

    it('gets the status again on every reconnect', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      vi.spyOn(Math, 'random').mockReturnValue(0)
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      expect(requests).toHaveLength(2)

      act(() => FakeWebSocket.latest.drop())
      await advance(SECOND)
      act(() => FakeWebSocket.latest.accept())
      await advance(SECOND / 2) // the new socket took the turn that was free
      expect(requests).toHaveLength(3)
    })

    it('keeps polling on time while the socket keeps failing', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      vi.spyOn(Math, 'random').mockReturnValue(0)
      await renderPanel()

      for (let second = 0; second < 15; second += 1) {
        if (FakeWebSocket.latest.readyState === FakeWebSocket.CONNECTING) {
          act(() => FakeWebSocket.latest.drop())
        }
        await advance(SECOND)
      }
      expect(FakeWebSocket.instances.length).toBeGreaterThan(3)
      expect(requests).toHaveLength(4) // first load, then at 5, 10 and 15 seconds
    })

    it('polls when the server refuses the socket', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.drop(4401))
      await advance(10 * SECOND)

      expect(requests).toHaveLength(3)
      expect(FakeWebSocket.instances).toHaveLength(1)
    })

    it('asks once for a burst of events and shows the new state', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      const before = requests.length

      reply = {
        body: batch([job({ status: 'completed' }), job({ job_id: 'job-2', status: 'completed' })]),
      }
      act(() => {
        for (let i = 0; i < 5; i += 1) FakeWebSocket.latest.receive(batchEvent())
      })
      await advance(3 * SECOND)

      expect(requests).toHaveLength(before + 1)
      expect(screen.getByRole('status')).toHaveTextContent('2 of 2 finished')
    })

    it('checks now and then while connected, in case an event was lost', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      const before = requests.length

      // Finished, and no event about it
      reply = { body: batch([job({ status: 'completed' })], { status: 'completed' }) }
      await advance(29 * SECOND)
      expect(requests).toHaveLength(before)
      await advance(SECOND)
      expect(screen.getByRole('status')).toHaveTextContent('1 of 1 finished')
      await advance(60 * SECOND)
      expect(requests).toHaveLength(before + 1)
    })

    it('asks once for an event and a reconnect that wait for the same turn', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      vi.spyOn(Math, 'random').mockReturnValue(0)
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      act(() => FakeWebSocket.latest.drop())
      await advance(SECOND)
      const before = requests.length

      // Both want the next turn, half a second from now
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(3 * SECOND)
      expect(requests).toHaveLength(before + 1)
    })

    it('does not show a page that is not from the API as a batch', async () => {
      mockApi({ [GET_BATCH]: () => ({ body: '<!doctype html><title>Sign in</title>' }) })
      await renderPanel()
      expect(screen.getByRole('alert')).toHaveTextContent('Could not get the latest status')
    })

    it('asks soon after a single event', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(10 * SECOND)
      const before = requests.length

      act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(300)

      expect(requests).toHaveLength(before + 1)
    })

    it('asks no more than once in 1.5 seconds when events never pause', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(10 * SECOND)
      const before = requests.length

      for (let i = 0; i < 300; i += 1) {
        act(() => FakeWebSocket.latest.receive(batchEvent()))
        await advance(100)
      }

      // 30 seconds: one every 1.5 seconds, and a few at once at the start
      expect(requests.length - before).toBeGreaterThanOrEqual(20)
      expect(requests.length - before).toBeLessThanOrEqual(24)
    })

    it('asks again when something changed during a request', async () => {
      const answers: Array<(answer: MockReply) => void> = []
      const requests = mockApi({
        [GET_BATCH]: () => new Promise<MockReply>((resolve) => answers.push(resolve)),
      })
      await renderPanel()
      answers[0](reply)
      await advance(0)
      act(() => FakeWebSocket.latest.accept())
      await advance(0)
      expect(requests).toHaveLength(2) // still waiting for the answer

      act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(3 * SECOND)
      expect(requests).toHaveLength(2) // never two at the same time

      answers[1](reply)
      await advance(0)
      expect(requests).toHaveLength(3)
    })

    it('repeats a request that failed while connected', async () => {
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      act(() => FakeWebSocket.latest.accept())
      await advance(0)

      reply = { status: 500 }
      act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(3 * SECOND)
      expect(screen.getByRole('alert')).toHaveTextContent('Trying again shortly')
      expect(row('report.pdf')).toBeInTheDocument() // the last known state stays

      reply = { body: batch([job({ status: 'completed' })], { status: 'completed' }) }
      await advance(5 * SECOND)
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByRole('status')).toHaveTextContent('1 of 1 finished')
    })

    it('recovers when the first request fails', async () => {
      mockNetworkDown()
      await renderPanel()
      expect(screen.getByRole('alert')).toBeInTheDocument()

      mockApi({ [GET_BATCH]: () => reply })
      await advance(5 * SECOND)
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(row('report.pdf')).toBeInTheDocument()
    })

    it('drops what was to be asked when the answer says the batch is finished', async () => {
      const answers: Array<(answer: MockReply) => void> = []
      const requests = mockApi({
        [GET_BATCH]: () => new Promise<MockReply>((resolve) => answers.push(resolve)),
      })
      await renderPanel()
      answers[0](reply)
      await advance(0)
      act(() => FakeWebSocket.latest.accept()) // asks, no answer yet
      act(() => FakeWebSocket.latest.receive(batchEvent()))
      await advance(SECOND) // the event asks for one more run after this one

      answers[1]({ body: batch([job({ status: 'completed' })], { status: 'completed' }) })
      await advance(0)
      await advance(60 * SECOND)

      expect(requests).toHaveLength(2)
    })

    it.each(['completed', 'partial', 'failed'] as const)(
      'stops listening and polling once the batch is %s',
      async (status) => {
        const requests = mockApi({ [GET_BATCH]: () => reply })
        await renderPanel()
        act(() => FakeWebSocket.latest.accept())
        await advance(0)

        reply = { body: batch([job({ status: 'completed' })], { status }) }
        act(() =>
          FakeWebSocket.latest.receive(batchEvent({ event_type: 'batch_completed', status }))
        )
        await advance(3 * SECOND)
        const before = requests.length
        expect(FakeWebSocket.live).toHaveLength(0)

        await advance(60 * SECOND)
        expect(requests).toHaveLength(before)
        expect(FakeWebSocket.instances).toHaveLength(1)
        expect(screen.queryByText('Updating live.')).not.toBeInTheDocument()
      }
    )

    it('does not subscribe to a batch that is already finished', async () => {
      reply = { body: batch([job({ status: 'completed' })], { status: 'completed' }) }
      const requests = mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      await advance(60 * SECOND)
      expect(requests).toHaveLength(1)
      expect(FakeWebSocket.instances).toHaveLength(0)
    })

    it('stops everything when it is closed', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply })
      const { unmount } = render(<BatchStatusPanel batchId="batch-1" />)
      await advance(0)
      act(() => FakeWebSocket.latest.accept())
      act(() => FakeWebSocket.latest.receive(batchEvent()))
      unmount()
      const before = requests.length

      await advance(60 * SECOND)
      expect(requests).toHaveLength(before)
      expect(FakeWebSocket.live).toHaveLength(0)
    })

    it('loads under StrictMode', async () => {
      mockApi({ [GET_BATCH]: () => reply })
      render(<BatchStatusPanel batchId="batch-1" />, { wrapper: StrictMode })
      await advance(0)
      expect(row('report.pdf')).toBeInTheDocument()
      expect(FakeWebSocket.live).toHaveLength(1)
    })

    it('shows nothing of the previous batch while the next one loads', async () => {
      mockApi({
        [GET_BATCH]: () => reply,
        'GET /api/v1/batch/batch-2': () => new Promise<MockReply>(() => {}),
      })
      const { rerender } = render(<BatchStatusPanel batchId="batch-1" />)
      await advance(0)
      expect(screen.getByText('report.pdf')).toBeInTheDocument()

      rerender(<BatchStatusPanel batchId="batch-2" />)
      await advance(0)
      expect(screen.queryByText('report.pdf')).not.toBeInTheDocument()
      expect(screen.getByRole('status')).toHaveTextContent('Loading status...')
    })

    it('ignores a late answer for the previous batch', async () => {
      let answerFirst: (answer: MockReply) => void = () => {}
      mockApi({
        [GET_BATCH]: () =>
          new Promise<MockReply>((resolve) => {
            answerFirst = resolve
          }),
        'GET /api/v1/batch/batch-2': {
          body: batch([job({ filename: 'second.pdf' })], { batch_id: 'batch-2' }),
        },
      })
      const { rerender } = render(<BatchStatusPanel batchId="batch-1" />)
      await advance(0)
      rerender(<BatchStatusPanel batchId="batch-2" />)
      await advance(0)

      answerFirst(reply)
      await advance(0)
      expect(screen.getByText('second.pdf')).toBeInTheDocument()
      expect(screen.queryByText('report.pdf')).not.toBeInTheDocument()
    })
  })

  describe('downloads', () => {
    let saved: Array<{ name: string; size: number }>

    beforeEach(() => {
      saved = []
      let latest: Blob
      vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
        this: HTMLAnchorElement
      ) {
        saved.push({ name: this.download, size: latest.size })
      })
      // jsdom does not have these
      URL.createObjectURL = vi.fn((blob: Blob) => {
        latest = blob
        return 'blob:test'
      })
      URL.revokeObjectURL = vi.fn()
    })

    it('downloads the result of a file under the name given by the server', async () => {
      mockApi({
        [GET_BATCH]: () => reply,
        'GET /api/v1/batch/job/job-1/result': {
          body: '# Report',
          headers: { 'content-disposition': 'attachment; filename="report.md"' },
        },
      })
      await renderPanel()
      expect(within(row('voice.wav')).queryByRole('button')).not.toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Download result for report.pdf' }))
      await advance(0)

      expect(saved).toEqual([{ name: 'report.md', size: '# Report'.length }])
      await advance(60 * SECOND)
      expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1)
    })

    it('makes up a name when the browser may not read the server one', async () => {
      mockApi({
        [GET_BATCH]: () => reply,
        'GET /api/v1/batch/job/job-1/result': {
          body: '{}',
          headers: { 'content-type': 'application/json; charset=utf-8' },
        },
      })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Download result for report.pdf' }))
      await advance(0)
      expect(saved.map((file) => file.name)).toEqual(['report.pdf-result.json'])
    })

    it.each([
      ['the server name', { 'content-disposition': 'attachment; filename="talk.zip"' }, 'talk.zip'],
      ['a name of its own', {}, 'talk.mp3-result.zip'],
    ])('saves a result of several files as a ZIP under %s', async (_, headers, expected) => {
      reply = {
        body: batch([
          job({ job_id: 'job-1', filename: 'talk.mp3', status: 'completed', has_result: true }),
        ]),
      }
      mockApi({
        [GET_BATCH]: () => reply,
        'GET /api/v1/batch/job/job-1/result': {
          body: 'PK',
          headers: { 'content-type': 'application/zip', ...headers },
        },
      })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Download result for talk.mp3' }))
      await advance(0)
      expect(saved.map((file) => file.name)).toEqual([expected])
    })

    it('downloads all results as a ZIP', async () => {
      mockApi({ [GET_BATCH]: () => reply, 'GET /api/v1/batch/batch-1/results': { body: 'zip' } })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Download all (ZIP)' }))
      await advance(0)
      expect(saved.map((file) => file.name)).toEqual(['batch-batch-1-results.zip'])
    })

    it('offers no ZIP when there are no results', async () => {
      reply = { body: batch([job({ status: 'processing' })]) }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      expect(screen.queryByRole('button', { name: /Download/ })).not.toBeInTheDocument()
    })

    it('says so when the result is gone', async () => {
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Download result for report.pdf' }))
      await advance(0)
      expect(within(row('report.pdf')).getByRole('alert')).toHaveTextContent(
        'There is nothing to download'
      )
      expect(saved).toHaveLength(0)
    })

    it.each([
      [401, 'You are signed out. Reload the page to sign in again.'],
      [403, 'The server refused the download. Reload the page and check who is signed in.'],
      [429, 'Too many requests. Wait a minute, then try again.'],
      [500, 'The server could not send the file. Try again in a few minutes.'],
      [502, 'The server could not send the file. Try again in a few minutes.'],
      [400, 'The download failed. Reload the page and try again.'],
    ])('says what to do when a download is answered with %i', async (status, message) => {
      mockApi({ [GET_BATCH]: () => reply, 'GET /api/v1/batch/job/job-1/result': { status } })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Download result for report.pdf' }))
      await advance(0)

      expect(within(row('report.pdf')).getByRole('alert')).toHaveTextContent(message)
    })

    it('asks to check the connection only when there is no answer', async () => {
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      mockNetworkDown()
      fireEvent.click(screen.getByRole('button', { name: 'Download all (ZIP)' }))
      await advance(0)

      expect(screen.getByRole('alert')).toHaveTextContent(
        'The download failed. Check your connection and try again.'
      )
    })
  })

  describe('after a failure', () => {
    it('offers no retry when it would fail the same way again', async () => {
      reply = {
        body: batch(
          [
            failedJob({
              filename: 'sheet.xlsx',
              retryable: false,
              error_code: 'unsupported_file_type',
              error_message: 'This type of file cannot be processed yet.',
              suggested_action: 'Convert the file to PDF and upload it again.',
            }),
          ],
          { status: 'failed' }
        ),
      }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(row('sheet.xlsx')).toHaveTextContent('Convert the file to PDF and upload it again.')
      expect(screen.queryByRole('button', { name: 'Retry sheet.xlsx' })).not.toBeInTheDocument()
    })

    it('shows what happened in earlier attempts', async () => {
      const attempt = {
        attempt: 1,
        trace_id: 'trace-1',
        error_code: 'service_unavailable',
        error_message: 'The processing service is not available right now.',
        started_at: '2026-12-25T10:00:00Z',
        completed_at: '2026-12-25T10:01:00Z',
      }
      reply = {
        body: batch([failedJob({ retry_count: 1, previous_attempts: [attempt] })], {
          status: 'failed',
        }),
      }
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()

      expect(row('report.pdf')).toHaveTextContent('Earlier attempts (1)')
      expect(row('report.pdf')).toHaveTextContent(attempt.error_message)
      expect(screen.getByRole('button', { name: 'Retry report.pdf' })).toBeInTheDocument()
    })
  })

  describe('retry', () => {
    const RETRY = 'POST /api/v1/batch/job/job-1/retry'
    const other = job({ job_id: 'job-2', filename: 'other.pdf', status: 'completed' })

    beforeEach(() => {
      reply = { body: batch([failedJob({ filename: 'long.pdf' }), other], { status: 'partial' }) }
    })

    it('puts the file back in the queue and follows the batch again', async () => {
      const requests = mockApi({
        [GET_BATCH]: () => reply,
        [RETRY]: () => {
          const queued = job({ filename: 'long.pdf', retry_count: 1 })
          reply = { body: batch([queued, other]) }
          return { status: 202, body: queued }
        },
      })
      await renderPanel()
      expect(FakeWebSocket.instances).toHaveLength(0)

      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)

      expect(row('long.pdf')).toHaveTextContent('Queued')
      expect(row('long.pdf')).not.toHaveTextContent('Processing took longer')
      expect(row('long.pdf')).toHaveFocus()
      expect(screen.getByRole('status')).toHaveTextContent('1 of 2 finished')
      expect(FakeWebSocket.live).toHaveLength(1)
      const before = requests.length
      await advance(5 * SECOND)
      expect(requests).toHaveLength(before + 1)
    })

    it('ignores an answer that was asked for before the retry', async () => {
      const running = job({ job_id: 'job-2', filename: 'other.pdf', status: 'processing' })
      const answers: Array<(answer: MockReply) => void> = []
      mockApi({
        [GET_BATCH]: () => new Promise<MockReply>((resolve) => answers.push(resolve)),
        [RETRY]: () => ({ status: 202, body: job({ filename: 'long.pdf', retry_count: 1 }) }),
      })
      await renderPanel()
      answers[0]({ body: batch([failedJob({ filename: 'long.pdf' }), running]) })
      await advance(0)
      act(() => FakeWebSocket.latest.accept()) // asks again, no answer yet
      await advance(0)

      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)
      answers[1]({ body: reply.body }) // the batch as it was before the retry
      await advance(0)

      expect(row('long.pdf')).toHaveTextContent('Queued')
      expect(answers).toHaveLength(3)
    })

    it('sends only one retry for a double click', async () => {
      const requests = mockApi({ [GET_BATCH]: () => reply, [RETRY]: { status: 503 } })
      await renderPanel()
      const button = screen.getByRole('button', { name: 'Retry long.pdf' })
      fireEvent.click(button)
      fireEvent.click(button)
      await advance(0)
      expect(requests.filter((request) => request.method === 'POST')).toHaveLength(1)
    })

    it('says when the queue is not available', async () => {
      mockApi({ [GET_BATCH]: () => reply, [RETRY]: { status: 503 } })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)
      expect(within(row('long.pdf')).getByRole('alert')).toHaveTextContent(
        'The processing queue is not available right now'
      )
      expect(screen.getByRole('button', { name: 'Retry long.pdf' })).toBeInTheDocument()
    })

    it.each([
      [401, 'You are signed out. Reload the page to sign in again.'],
      [403, 'The server refused the retry. Reload the page and check who is signed in.'],
      [404, 'This file is no longer stored. Reload the page to see what is left.'],
      [429, 'Too many requests. Wait a minute, then try again.'],
      [500, 'The server could not retry the file. Try again in a few minutes.'],
      [400, 'The retry failed. Reload the page and try again.'],
    ])('says what to do when a retry is answered with %i', async (status, message) => {
      mockApi({ [GET_BATCH]: () => reply, [RETRY]: { status } })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)

      expect(within(row('long.pdf')).getByRole('alert')).toHaveTextContent(message)
    })

    it('asks to check the connection only when a retry gets no answer', async () => {
      mockApi({ [GET_BATCH]: () => reply })
      await renderPanel()
      mockNetworkDown()
      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)

      expect(within(row('long.pdf')).getByRole('alert')).toHaveTextContent(
        'The retry failed. Check your connection and try again.'
      )
    })

    it('shows the real state when the file was not failed any more', async () => {
      mockApi({
        [GET_BATCH]: () => reply,
        [RETRY]: () => {
          const done = job({ filename: 'long.pdf', status: 'completed' })
          reply = { body: batch([done, other], { status: 'completed' }) }
          return { status: 409 }
        },
      })
      await renderPanel()
      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)
      expect(row('long.pdf')).toHaveTextContent('Completed')
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })

    it.each([
      [429, 'Too many requests. Waiting before trying again.'],
      [500, 'Could not get the latest status. Trying again shortly.'],
    ])(
      'asks until it gets the real state of a finished batch after a %i',
      async (status, message) => {
        let isRefused = false
        const requests = mockApi({
          [GET_BATCH]: () => (isRefused ? { status } : reply),
          // Someone else has retried the file, so the panel asks for the batch
          [RETRY]: () => {
            isRefused = true
            return { status: 409 }
          },
        })
        await renderPanel()
        fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
        await advance(0)
        expect(screen.getByText(message)).toBeInTheDocument()

        isRefused = false
        reply = { body: batch([job({ filename: 'long.pdf' }), other]) }
        // Past the minute that a 429 without a time pauses for, and the next turn
        await advance(63 * SECOND)
        expect(screen.queryByText(message)).not.toBeInTheDocument()
        expect(row('long.pdf')).toHaveTextContent('Queued')
        expect(FakeWebSocket.live).toHaveLength(1)

        reply = {
          body: batch([job({ filename: 'long.pdf', status: 'completed' }), other], {
            status: 'completed',
          }),
        }
        await advance(31 * SECOND)
        const before = requests.length
        await advance(60 * SECOND)
        expect(requests).toHaveLength(before)
      }
    )

    it('asks again when the file was not failed and an older answer arrives after that', async () => {
      const running = job({ job_id: 'job-2', filename: 'other.pdf', status: 'processing' })
      const failed = failedJob({ filename: 'long.pdf' })
      const answers: Array<(answer: MockReply) => void> = []
      mockApi({
        [GET_BATCH]: () => new Promise<MockReply>((resolve) => answers.push(resolve)),
        [RETRY]: { status: 409 },
      })
      await renderPanel()
      answers[0]({ body: batch([failed, running]) })
      await advance(0)
      act(() => FakeWebSocket.latest.accept()) // asks again, no answer yet
      await advance(0)

      fireEvent.click(screen.getByRole('button', { name: 'Retry long.pdf' }))
      await advance(0)
      // Sent before the other retry: everything finished, this file failed
      answers[1]({ body: batch([failed, other], { status: 'partial' }) })
      await advance(2 * SECOND)

      expect(answers).toHaveLength(3)
      answers[2]({ body: batch([job({ filename: 'long.pdf' }), other]) })
      await advance(0)
      expect(row('long.pdf')).toHaveTextContent('Queued')
    })
  })
})
