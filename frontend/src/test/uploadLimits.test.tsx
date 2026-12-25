/**
 * The drop zone checks the server's size limits, including the smaller ones of
 * the services that process some file types.
 */

import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { FileUpload } from '@/components/FileUpload'
import { useUploadStore } from '@/store/uploadStore'
import { mockApi, restoreApi } from './mockApi'

const LIMITS = 'GET /api/v1/ingest/limits'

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
