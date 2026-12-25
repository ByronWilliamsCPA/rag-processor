/**
 * The drop zone checks the server's size limits, including the smaller ones of
 * the services that process some file types.
 */

import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { FileUpload } from '@/components/FileUpload'
import { UploadButton } from '@/components/UploadButton'
import { useUploadStore } from '@/store/uploadStore'
import { mockApi, NoAnswer, restoreApi } from './mockApi'

const LIMITS = 'GET /api/v1/ingest/limits'
const INGEST = 'POST /api/v1/ingest'

const limits = {
  max_file_size_mb: 100,
  max_files_per_upload: 100,
  max_upload_total_mb: 500,
  type_limits: [
    { label: 'PDF and image files', extensions: ['.pdf', '.png'], max_file_size_mb: 50 },
  ],
}

function largeFile(name: string, type: string, megabytes: number): File {
  const file = new File(['x'], name, { type })
  return Object.defineProperty(file, 'size', { value: megabytes * 1024 * 1024 })
}

function select(...files: File[]) {
  fireEvent.change(document.querySelector('input[type="file"]')!, { target: { files } })
}

describe('upload limits', () => {
  beforeEach(() => {
    useUploadStore.getState().reset()
  })

  afterEach(() => {
    restoreApi()
  })

  it('names the smaller limit in the hint', async () => {
    mockApi({ [LIMITS]: { body: limits } })
    render(<FileUpload />)

    expect(
      await screen.findByText(/^Max 90MB per file \(PDF and image files: 50MB\)\./)
    ).toBeInTheDocument()
  })

  it('refuses a document over the limit of its service before sending it', async () => {
    const requests = mockApi({ [LIMITS]: { body: limits } })
    render(<FileUpload />)
    await screen.findByText(/PDF and image files: 50MB/)

    select(largeFile('Big Scan.PDF', 'application/pdf', 60), largeFile('talk.mp4', 'video/mp4', 60))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Big Scan.PDF: this file is 60 MB. PDF and image files over 50 MB cannot be processed.'
    )
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(1))
    expect(useUploadStore.getState().files[0].name).toBe('talk.mp4')
    expect(requests.map((request) => request.method)).toEqual(['GET'])
  })

  it('names the smaller limit for a document that is over both', async () => {
    mockApi({ [LIMITS]: { body: limits } })
    render(<FileUpload />)
    await screen.findByText(/PDF and image files: 50MB/)

    select(largeFile('huge.pdf', 'application/pdf', 95))

    expect(await screen.findByRole('alert')).toHaveTextContent('over 50 MB cannot be processed')
  })

  it('follows a server limit that is smaller than the fixed one', async () => {
    mockApi({ [LIMITS]: { body: { ...limits, max_file_size_mb: 40, type_limits: [] } } })
    render(<FileUpload />)
    await screen.findByText(/^Max 40MB per file\./)

    select(largeFile('talk.mp4', 'video/mp4', 41))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'talk.mp4: this file is 41 MB. Files over 40 MB cannot be uploaded.'
    )
  })

  /** Press the button and return the names of the files in each request. */
  async function uploadWith(serverLimits: object, button: string, ...files: File[]) {
    const requests = mockApi({
      [LIMITS]: { body: { ...limits, type_limits: [], ...serverLimits } },
      [INGEST]: (request) => ({
        body: {
          batch_id: `batch-${String(request.headers.get('Idempotency-Key'))}`,
          status: 'queued',
          total_files: 1,
          message: 'Uploaded',
          tracked: true,
          jobs: [],
        },
      }),
    })
    render(
      <>
        <FileUpload />
        <UploadButton />
      </>
    )
    await waitFor(() => expect(useUploadStore.getState().limits).not.toBeNull())
    select(...files)
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(files.length))
    fireEvent.click(screen.getByRole('button', { name: button }))
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(0))
    return requests
      .filter((request) => request.method === 'POST')
      .map((request) =>
        (request.data as FormData).getAll('files').map((sent) => (sent as File).name)
      )
  }

  it('puts no more files in one request than the server takes', async () => {
    const sent = await uploadWith(
      { max_files_per_upload: 2 },
      'Upload Files',
      ...['a', 'b', 'c', 'd', 'e'].map((name) => largeFile(`${name}.mp4`, 'video/mp4', 1))
    )

    expect(sent).toEqual([['a.mp4', 'b.mp4'], ['c.mp4', 'd.mp4'], ['e.mp4']])
  })

  it('puts no more bytes in one request than the server takes', async () => {
    const sent = await uploadWith(
      { max_upload_total_mb: 40 },
      'Upload Files',
      largeFile('a.mp4', 'video/mp4', 30),
      largeFile('b.mp4', 'video/mp4', 20),
      largeFile('c.mp4', 'video/mp4', 10)
    )

    expect(sent).toEqual([['a.mp4', 'c.mp4'], ['b.mp4']])
  })

  it('keeps the fixed limits when the server allows more', async () => {
    const sent = await uploadWith(
      { max_files_per_upload: 500, max_upload_total_mb: 500 },
      'Upload Files',
      largeFile('a.mp4', 'video/mp4', 60),
      largeFile('b.mp4', 'video/mp4', 60)
    )

    expect(sent).toEqual([['a.mp4'], ['b.mp4']])
  })

  /**
   * Upload two files while the server's limit drops to one file per request,
   * with the given answers first. Returns what each upload request held.
   */
  async function uploadAcrossLowerLimit(...first: (number | 'no answer')[]) {
    let maxFiles = 100
    const answers = [...first]
    const requests = mockApi({
      [LIMITS]: () => ({
        body: { ...limits, type_limits: [], max_files_per_upload: maxFiles },
      }),
      [INGEST]: (request) => {
        const status = answers.shift()
        if (status === 'no answer') throw new NoAnswer()
        if (status !== undefined) return { status }
        const count = (request.data as FormData).getAll('files').length
        // The server was restarted with a lower limit after the page read it
        maxFiles = 1
        if (count > maxFiles) return { status: 413 }
        return {
          body: {
            batch_id: `batch-${String(request.headers.get('Idempotency-Key'))}`,
            status: 'queued',
            total_files: 1,
            message: 'Uploaded',
            tracked: true,
            jobs: [],
          },
        }
      },
    })
    render(
      <>
        <FileUpload />
        <UploadButton />
      </>
    )
    await waitFor(() => expect(useUploadStore.getState().limits).not.toBeNull())
    select(largeFile('a.mp4', 'video/mp4', 1), largeFile('b.mp4', 'video/mp4', 1))
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(2))

    const attempts = first.length + 1
    for (let attempt = 0; attempt <= attempts; attempt += 1) {
      if (useUploadStore.getState().files.length === 0) break
      const button = attempt === 0 ? 'Upload Files' : 'Retry upload'
      fireEvent.click(await screen.findByRole('button', { name: button }))
      await waitFor(() => expect(useUploadStore.getState().isUploading).toBe(false))
    }
    return requests
      .filter((request) => request.method === 'POST')
      .map((request) => ({
        files: (request.data as FormData).getAll('files').map((sent) => (sent as File).name),
        key: request.headers.get('Idempotency-Key'),
      }))
  }

  it.each([
    ['at once', []],
    ['after the service was not available', [503]],
  ])('divides refused files by the new limits, when refused %s', async (_, first) => {
    const sent = await uploadAcrossLowerLimit(...first)

    expect(sent.slice(first.length).map((request) => request.files)).toEqual([
      ['a.mp4', 'b.mp4'],
      ['a.mp4'],
      ['b.mp4'],
    ])
    expect(useUploadStore.getState().files).toHaveLength(0)
    expect(await screen.findByText(/sent in 2 parts because of their number\./)).toBeInTheDocument()
  })

  it.each([['no answer' as const], [502]])(
    'repeats a refused request unchanged if it may be stored already (%s)',
    async (first) => {
      const sent = await uploadAcrossLowerLimit(first)

      // Regrouping could store the files a second time
      expect(sent.length).toBeGreaterThanOrEqual(3)
      expect(new Set(sent.map((request) => request.files.join()))).toEqual(new Set(['a.mp4,b.mp4']))
      expect(new Set(sent.map((request) => request.key)).size).toBe(1)
    }
  )

  it('refuses a file that is over the limit for a whole upload', async () => {
    mockApi({ [LIMITS]: { body: { ...limits, max_upload_total_mb: 40, type_limits: [] } } })
    render(<FileUpload />)
    await screen.findByText(/^Max 40MB per file\./)

    select(largeFile('talk.mp4', 'video/mp4', 41))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'talk.mp4: this file is 41 MB. Files over 40 MB cannot be uploaded.'
    )
  })

  it.each([
    ['is not available', { status: 404 }],
    ['is a page from a proxy', { body: '<html>Sign in</html>' }],
  ])('keeps the fixed limit when the answer %s', async (_, reply) => {
    const requests = mockApi({ [LIMITS]: reply })
    render(<FileUpload />)
    await waitFor(() => expect(requests).toHaveLength(1))

    select(largeFile('scan.pdf', 'application/pdf', 60))

    expect(screen.getByText(/^Max 90MB per file\./)).toBeInTheDocument()
    await waitFor(() => expect(useUploadStore.getState().files).toHaveLength(1))
  })
})
