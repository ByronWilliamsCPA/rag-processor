/**
 * Upload tests with the real store and the real drop zone. Only the server is
 * replaced.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { FileUpload } from '@/components/FileUpload'
import { UploadButton } from '@/components/UploadButton'
import { useUploadStore } from '@/store/uploadStore'
import type { IngestResponse } from '@/types/upload'
import { mockApi, NoAnswer, restoreApi, type MockReply, type MockRequest } from './mockApi'

// The server's limits are tested in uploadLimits.test.tsx
vi.mock('@/hooks/useUploadLimits', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useUploadLimits')>()),
  useUploadLimits: () => null,
}))

const INGEST = 'POST /api/v1/ingest'

const ingestResponse = {
  batch_id: 'batch-1',
  status: 'queued',
  total_files: 1,
  message: 'Successfully uploaded 1 file(s)',
  tracked: true,
  jobs: [
    {
      job_id: 'job-1',
      filename: 'report.pdf',
      file_type: 'application/pdf',
      file_size_bytes: 1024,
      classification: 'born_digital_pdf',
      pipeline: 'doc_processing',
      status: 'queued',
    },
  ],
} satisfies IngestResponse

function file(name: string, type: string, size = 10): File {
  return new File(['x'.repeat(size)], name, { type })
}

/** A file that reports a size without taking up that much memory. */
function largeFile(name: string, megabytes: number): File {
  const type = 'video/mp4'
  return Object.defineProperty(file(name, type), 'size', { value: megabytes * 1024 * 1024 })
}

async function selectFiles(...files: File[]) {
  const before = document.querySelector('.file-upload')!.textContent
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files } })
  await waitFor(() => expect(document.querySelector('.file-upload')!.textContent).not.toBe(before))
}

function renderUpload() {
  render(
    <>
      <FileUpload />
      <UploadButton />
    </>
  )
}

function selectedFiles(): HTMLElement[] {
  return screen.queryAllByRole('listitem')
}

describe('uploading files', () => {
  beforeEach(() => {
    useUploadStore.getState().reset()
  })

  afterEach(() => {
    restoreApi()
    vi.restoreAllMocks()
  })

  it('confirms a successful upload', async () => {
    mockApi({ [INGEST]: { body: ingestResponse } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))

    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    expect(await screen.findByText('Successfully uploaded 1 file(s)')).toBeInTheDocument()
    expect(screen.getByText(/Batch ID: batch-1/)).toBeInTheDocument()
    expect(screen.queryByText(/Selected Files/)).not.toBeInTheDocument()
  })

  it('keeps the confirmation while the next files are being chosen', async () => {
    mockApi({ [INGEST]: { body: ingestResponse } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
    await screen.findByText('Successfully uploaded 1 file(s)')

    await selectFiles(file('next.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Clear All' }))

    expect(screen.getByText('Successfully uploaded 1 file(s)')).toBeInTheDocument()
  })

  it('removes the old confirmation when the next upload fails', async () => {
    const replies = [{ body: ingestResponse }, { status: 413 }]
    mockApi({ [INGEST]: () => replies.shift()! })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
    await screen.findByText('Successfully uploaded 1 file(s)')

    await selectFiles(file('huge.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    expect(await screen.findByText('File(s) too large')).toBeInTheDocument()
    expect(screen.queryByText('Successfully uploaded 1 file(s)')).not.toBeInTheDocument()
  })

  it('names the files the server rejected, with the reason', async () => {
    mockApi({
      [INGEST]: {
        body: {
          ...ingestResponse,
          rejected: [
            { filename: 'empty.pdf', reason: 'The file is empty.' },
            { filename: 'renamed.pdf', reason: 'File type is not allowed.' },
          ],
        },
      },
    })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    const rejected = await screen.findByRole('list', { name: 'Files not accepted' })
    expect(rejected).toHaveTextContent('empty.pdf: The file is empty.')
    expect(rejected).toHaveTextContent('renamed.pdf: File type is not allowed.')
  })

  it('mentions no rejected files when all were accepted', async () => {
    mockApi({ [INGEST]: { body: { ...ingestResponse, rejected: [] } } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
    await screen.findByText('Successfully uploaded 1 file(s)')
    expect(screen.queryByText('Files not accepted')).not.toBeInTheDocument()
  })

  it.each([
    ['a server that says stored', 'stored' as const],
    ['an older server that says queued', 'queued' as const],
  ])('says when stored files will not be processed, from %s', async (_, status) => {
    const jobs = ingestResponse.jobs.map((job) => ({ ...job, status }))
    mockApi({ [INGEST]: { body: { ...ingestResponse, status, jobs, tracked: false } } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    const result = await screen.findByRole('status')
    expect(result).toHaveTextContent('Successfully uploaded 1 file(s)')
    expect(result).toHaveTextContent('background processing is turned off')
    expect(result).toHaveTextContent('report.pdf - stored')
    expect(result).not.toHaveTextContent('queued')
  })

  it.each([
    [413, 'Too many files: 101 were sent and the limit is 100.'],
    [413, { message: 'The files are larger than 500 MB in total.' }],
    [503, 'The processing queue is not available.'],
  ])('shows the reason the server gives for a %i', async (status, detail) => {
    mockApi({ [INGEST]: { status, body: { detail } } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    const expected = typeof detail === 'string' ? detail : detail.message
    expect(await screen.findByRole('alert')).toHaveTextContent(expected)
  })

  it.each([
    [500, { error: 'InternalServerError', message: 'Internal server error' }, /had a problem/],
    [502, '<html><body>502 Bad Gateway</body></html>', /not reachable right now/],
    [504, '', /not reachable right now/],
    [429, { error: 'Too Many Requests', message: 'Rate limit exceeded' }, /Too many requests/],
    [422, { detail: [{ loc: ['body', 'files'], msg: 'Field required' }] }, /did not accept/],
    [404, { detail: 'Not Found' }, /did not accept/],
    [400, undefined, /did not accept/],
  ])('explains a %i without a reason in plain words', async (status, body, expected) => {
    mockApi({ [INGEST]: { status, body } })
    renderUpload()
    await selectFiles(file('report.pdf', 'application/pdf'))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(expected)
    expect(alert).not.toHaveTextContent(/status code|Not Found|\b[45]\d\d\b/)
  })

  it.each([
    ['report.pdf', 'application/pdf'],
    ['voice.wav', 'audio/wav'],
    ['voice.wav', 'audio/x-wav'],
    ['voice.wav', 'audio/wave'],
    ['voice.wav', 'audio/vnd.wave'],
    ['memo.m4a', 'audio/mp4'],
    ['memo.m4a', 'audio/x-m4a'],
    ['song.mp3', 'audio/mp3'],
    ['song.flac', 'audio/x-flac'],
    ['notes.md', 'text/markdown'],
    ['notes.md', 'text/x-markdown'],
    ['notes.md', ''],
    ['NOTES.MD', ''],
    ['data.csv', 'application/vnd.ms-excel'],
    ['data.csv', ''],
    ['clip.mov', ''],
    ['scan.tif', ''],
  ])('accepts %s reported as "%s"', async (name, type) => {
    renderUpload()
    await selectFiles(file(name, type))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByText(name)).toBeInTheDocument()
  })

  it('refuses other files with a short reason', async () => {
    renderUpload()
    await selectFiles(file('setup.exe', 'application/x-msdownload'))
    expect(screen.getByRole('alert')).toHaveTextContent(
      'setup.exe: this file type is not supported'
    )
    expect(selectedFiles()).toHaveLength(0)
  })

  it('treats two files with the same name as separate files', async () => {
    const consoleError = vi.spyOn(console, 'error')
    renderUpload()
    await selectFiles(
      file('report.pdf', 'application/pdf', 100),
      file('report.pdf', 'application/pdf', 200)
    )
    expect(selectedFiles()).toHaveLength(2)

    const second = selectedFiles()[1]
    expect(second).toHaveTextContent('200 Bytes')
    fireEvent.click(within(second).getByRole('button', { name: 'Remove report.pdf' }))

    expect(selectedFiles()).toHaveLength(1)
    expect(selectedFiles()[0]).toHaveTextContent('100 Bytes')
    expect(consoleError).not.toHaveBeenCalled()
  })

  it('leaves no object URL behind', async () => {
    const live = new Set<string>()
    vi.stubGlobal(
      'URL',
      Object.assign(class extends URL {}, {
        createObjectURL: () => {
          const url = `blob:${live.size}`
          live.add(url)
          return url
        },
        revokeObjectURL: (url: string) => live.delete(url),
      })
    )
    mockApi({ [INGEST]: { body: ingestResponse } })
    renderUpload()
    await selectFiles(file('removed.png', 'image/png'), file('uploaded.png', 'image/png'))

    fireEvent.click(screen.getByRole('button', { name: 'Remove removed.png' }))
    fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(0))

    expect(live.size).toBe(0)
    vi.unstubAllGlobals()
  })

  describe('files that are too large', () => {
    it('says which file cannot be sent and keeps the others', async () => {
      const requests = mockApi({})
      renderUpload()
      await selectFiles(largeFile('talk.mp4', 91), largeFile('short.mp4', 90))

      expect(screen.getByRole('alert')).toHaveTextContent(
        'talk.mp4: this file is 91 MB. Files over 90 MB cannot be uploaded.'
      )
      expect(selectedFiles()).toHaveLength(1)
      expect(selectedFiles()[0]).toHaveTextContent('short.mp4')
      expect(requests).toHaveLength(0)
    })

    it('does not offer to repeat an upload that was never tried', async () => {
      renderUpload()
      await selectFiles(largeFile('talk.mp4', 91), file('report.pdf', 'application/pdf'))
      expect(screen.queryByRole('button', { name: 'Retry upload' })).not.toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Dismiss error' }))
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(selectedFiles()).toHaveLength(1)
    })

    it('forgets the message when the next files are fine', async () => {
      renderUpload()
      await selectFiles(largeFile('talk.mp4', 91))
      await selectFiles(file('report.pdf', 'application/pdf'))
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
  })

  describe('in several requests', () => {
    /** Answers to the next uploads. After these, every upload succeeds. */
    let replies: Array<MockReply | 'success' | 'no answer'>
    let requests: MockRequest[]

    function sentFiles(request: MockRequest): string[] {
      return (request.data as FormData).getAll('files').map((sent) => (sent as File).name)
    }

    function sentKeys(): unknown[] {
      return requests.map((request) => request.headers.get('Idempotency-Key'))
    }

    function success(request: MockRequest): MockReply {
      const names = sentFiles(request)
      return {
        body: {
          ...ingestResponse,
          batch_id: `batch-of-${names[0]}`,
          total_files: names.length,
          message: `Successfully uploaded ${names.length} file(s)`,
        },
      }
    }

    async function upload(button = 'Upload Files') {
      fireEvent.click(screen.getByRole('button', { name: button }))
      await waitFor(() => expect(useUploadStore.getState().isUploading).toBe(false))
    }

    beforeEach(() => {
      replies = []
      requests = mockApi({
        [INGEST]: (request) => {
          const reply = replies.shift() ?? 'success'
          if (reply === 'no answer') throw new NoAnswer()
          return reply === 'success' ? success(request) : reply
        },
      })
    })

    it('sends everything in one request when it fits', async () => {
      renderUpload()
      await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 30))
      await upload()
      expect(requests.map(sentFiles)).toEqual([['a.mp4', 'b.mp4']])
      expect(screen.getByText('Batch ID: batch-of-a.mp4')).toBeInTheDocument()
      expect(screen.queryByText(/parts/)).not.toBeInTheDocument()
    })

    it('fills each request up to 90 MB and shows all batches together', async () => {
      renderUpload()
      fireEvent.change(screen.getByLabelText('Priority:'), { target: { value: 'high' } })
      await selectFiles(
        largeFile('a.mp4', 50),
        largeFile('b.mp4', 60),
        largeFile('c.mp4', 40),
        largeFile('d.mp4', 80)
      )
      await upload()

      expect(requests.map(sentFiles)).toEqual([['a.mp4', 'c.mp4'], ['b.mp4'], ['d.mp4']])
      requests.forEach((request) => expect((request.data as FormData).get('priority')).toBe('high'))
      const result = screen.getByRole('status')
      expect(result).toHaveTextContent('sent in 3 parts because of their size.')
      expect(result).toHaveTextContent('Batch ID: batch-of-a.mp4')
      expect(result).toHaveTextContent('Batch ID: batch-of-b.mp4')
      expect(result).toHaveTextContent('Batch ID: batch-of-d.mp4')
      expect(screen.queryByText(/Selected Files/)).not.toBeInTheDocument()
    })

    it('puts no more than 100 files in one request', async () => {
      renderUpload()
      await selectFiles(
        ...Array.from({ length: 101 }, (_, index) => file(`${index}.pdf`, 'application/pdf'))
      )
      await upload()

      expect(requests.map((request) => sentFiles(request).length)).toEqual([100, 1])
      expect(screen.getByRole('status')).toHaveTextContent(
        'sent in 2 parts because of their number.'
      )
    })

    it('names both reasons when there are too many files and too many bytes', async () => {
      renderUpload()
      await selectFiles(
        largeFile('big.mp4', 90),
        ...Array.from({ length: 101 }, (_, index) => file(`${index}.pdf`, 'application/pdf'))
      )
      await upload()

      expect(screen.getByRole('status')).toHaveTextContent(
        'parts because of their number and size.'
      )
    })

    it('keeps the reason while a failed part is sent again', async () => {
      replies = ['success', { status: 503 }]
      renderUpload()
      await selectFiles(
        ...Array.from({ length: 101 }, (_, index) => file(`${index}.pdf`, 'application/pdf'))
      )
      await upload()
      await upload('Retry upload')

      expect(screen.getByRole('status')).toHaveTextContent(
        'sent in 2 parts because of their number.'
      )
    })

    it('claims no reason when the parts come from repeating a failed upload', async () => {
      replies = [{ status: 503 }]
      renderUpload()
      await selectFiles(largeFile('a.mp4', 10))
      await upload()
      await selectFiles(largeFile('b.mp4', 10))
      await upload()

      const result = screen.getByRole('status')
      expect(result).toHaveTextContent('The files were sent in 2 parts. Each part is a batch')
      expect(result).not.toHaveTextContent('because')
    })

    it('forgets the reason of an earlier upload', async () => {
      renderUpload()
      await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 60))
      await upload()
      replies = [{ status: 503 }]
      await selectFiles(largeFile('c.mp4', 10))
      await upload()
      await selectFiles(largeFile('d.mp4', 10))
      await upload()

      expect(screen.getByRole('status')).not.toHaveTextContent('because')
    })

    it('keeps the batches that worked when another request fails', async () => {
      replies = [{ status: 503, body: { detail: 'The processing queue is not available.' } }]
      renderUpload()
      await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 20), largeFile('c.mp4', 70))
      await upload()

      expect(requests.map(sentFiles)).toEqual([['a.mp4', 'b.mp4'], ['c.mp4']])
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Not uploaded: a.mp4, b.mp4. The processing queue is not available.'
      )
      expect(screen.getByRole('status')).toHaveTextContent('Batch ID: batch-of-c.mp4')
      expect(screen.getByText('Selected Files (2)')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Remove c.mp4' })).not.toBeInTheDocument()

      await upload('Retry upload')

      expect(requests.slice(2).map(sentFiles)).toEqual([['a.mp4', 'b.mp4']])
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByRole('status')).toHaveTextContent('Batch ID: batch-of-c.mp4')
      expect(screen.getByRole('status')).toHaveTextContent('Batch ID: batch-of-a.mp4')
    })

    it('gives the reason for each request that failed', async () => {
      replies = [{ status: 503, body: { detail: 'The queue is full.' } }, 'no answer']
      renderUpload()
      await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 60))
      await upload()
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Not uploaded: a\.mp4\. The queue is full\. Not uploaded: b\.mp4\. No answer/
      )
    })

    it('shortens a long list of files that failed', async () => {
      replies = [{ status: 503, body: { detail: 'The queue is full.' } }]
      renderUpload()
      await selectFiles(
        ...['a', 'b', 'c', 'd', 'e'].map((name) => largeFile(`${name}.mp4`, 10)),
        largeFile('large.mp4', 80)
      )
      await upload()
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Not uploaded: a.mp4, b.mp4, c.mp4 and 2 more. The queue is full.'
      )
    })

    it('sends nothing more after the session has ended', async () => {
      replies = ['success', { status: 401 }]
      renderUpload()
      await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 60), largeFile('c.mp4', 60))
      await upload()

      expect(requests).toHaveLength(2)
      expect(screen.getByRole('alert')).toHaveTextContent(
        'Not uploaded: b.mp4, c.mp4. Authentication required. Please log in.'
      )
      expect(screen.getByText('Selected Files (2)')).toBeInTheDocument()
    })

    it('shows one progress value for all requests', async () => {
      const finish: Array<() => void> = []
      requests = mockApi({
        [INGEST]: async (request) => {
          await new Promise<void>((resolve) => finish.push(resolve))
          return success(request)
        },
      })
      renderUpload()
      await selectFiles(largeFile('a.mp4', 75), largeFile('b.mp4', 25))
      fireEvent.click(screen.getByRole('button', { name: 'Upload Files' }))
      await waitFor(() => expect(requests).toHaveLength(1))

      act(() => requests[0].sendProgress(50, 100))
      expect(screen.getByText('Uploading... 38%')).toBeInTheDocument()

      await act(async () => finish[0]())
      await waitFor(() => expect(requests).toHaveLength(2))
      expect(screen.getByText('Uploading... 75%')).toBeInTheDocument()
      // The first batch is already there while the rest is on its way
      expect(screen.getByText('Batch ID: batch-of-a.mp4')).toBeInTheDocument()

      act(() => requests[1].sendProgress(100, 100))
      expect(screen.getByText('Uploading... 100%')).toBeInTheDocument()
      await act(async () => finish[1]())
      expect(screen.queryByText(/Uploading/)).not.toBeInTheDocument()
    })

    describe('idempotency keys', () => {
      const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/

      it('gives every request its own random UUID', async () => {
        renderUpload()
        await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 60))
        await upload()
        const [first, second] = sentKeys()
        expect(first).toMatch(UUID)
        expect(second).toMatch(UUID)
        expect(second).not.toBe(first)
      })

      it('works where the browser has no randomUUID, as on plain http', async () => {
        vi.spyOn(crypto, 'randomUUID').mockImplementation(() => {
          throw new TypeError('crypto.randomUUID is not a function')
        })
        renderUpload()
        await selectFiles(largeFile('a.mp4', 10))
        await upload()
        expect(sentKeys()[0]).toMatch(UUID)
      })

      it.each([
        ['a network error', 'no answer', 'changing the priority first can upload them twice'],
        [
          'a 409',
          {
            status: 409,
            body: { detail: 'The first request with this Idempotency-Key is still running.' },
          },
          'The first attempt is still running',
        ],
      ] as const)('sends the same key again after %s', async (_, reply, message) => {
        replies = [reply]
        renderUpload()
        await selectFiles(largeFile('a.mp4', 10))
        await upload()
        expect(screen.getByRole('alert')).toHaveTextContent(message)

        await upload('Retry upload')
        await selectFiles(largeFile('b.mp4', 10))
        await upload()

        const [first, retry, next] = sentKeys()
        expect(retry).toBe(first)
        expect(next).not.toBe(first)
      })

      it('repeats a request with no answer unchanged after files are added', async () => {
        replies = ['no answer', 'success']
        renderUpload()
        await selectFiles(largeFile('a.mp4', 60), largeFile('b.mp4', 60))
        await upload()
        await selectFiles(largeFile('c.mp4', 10))
        await upload()

        // a.mp4 may have been stored, so c.mp4 must not join it
        expect(requests.map(sentFiles)).toEqual([['a.mp4'], ['b.mp4'], ['a.mp4'], ['c.mp4']])
        const [first, second, again, added] = sentKeys()
        expect(again).toBe(first)
        expect([first, second]).not.toContain(added)
      })

      it('keeps the keys of all failed requests, also with the upload button', async () => {
        replies = ['no answer', 'success', 'no answer']
        renderUpload()
        await selectFiles(
          largeFile('a.mp4', 50),
          largeFile('b.mp4', 60),
          largeFile('c.mp4', 70),
          largeFile('d.mp4', 40)
        )
        await upload()
        await upload()

        expect(requests.map(sentFiles)).toEqual([
          ['a.mp4', 'd.mp4'],
          ['b.mp4'],
          ['c.mp4'],
          ['a.mp4', 'd.mp4'],
          ['c.mp4'],
        ])
        const keys = sentKeys()
        expect(keys[3]).toBe(keys[0])
        expect(keys[4]).toBe(keys[2])
      })

      it.each([
        ['a file is removed', () => fireEvent.click(screen.getByLabelText('Remove b.mp4'))],
        [
          'the priority is changed',
          () => fireEvent.change(screen.getByLabelText('Priority:'), { target: { value: 'low' } }),
        ],
      ])('uses a new key when %s', async (_, change) => {
        replies = ['no answer']
        renderUpload()
        await selectFiles(largeFile('a.mp4', 10), largeFile('b.mp4', 10))
        await upload()
        await change()
        await upload()

        const [first, second] = sentKeys()
        expect(second).toMatch(UUID)
        expect(second).not.toBe(first)
      })
    })
  })
})
