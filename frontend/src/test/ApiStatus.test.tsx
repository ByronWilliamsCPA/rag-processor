import { act, render, screen } from '@testing-library/react'
import axios, { AxiosError, type AxiosResponse } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiStatus } from '@/components/ApiStatus'

const HEALTHY = {
  data: { status: 'ready', version: '0.1.0', uploads_available: true, checks: [] },
}
const NO_UPLOADS = { ...HEALTHY.data, uploads_available: false }

/** Let the pending request settle, then move the clock forward. */
async function advance(milliseconds: number) {
  await act(() => vi.advanceTimersByTimeAsync(milliseconds))
}

describe('ApiStatus', () => {
  const get = vi.spyOn(axios, 'get')

  beforeEach(() => {
    vi.useFakeTimers()
    get.mockReset()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('asks the backend readiness probe, which looks at its dependencies', async () => {
    get.mockResolvedValue(HEALTHY)
    render(<ApiStatus />)
    await advance(0)

    expect(get).toHaveBeenCalledTimes(1)
    expect(get.mock.calls[0][0]).toBe('/health/ready')
  })

  it('shows connected with the version for a health report', async () => {
    get.mockResolvedValue(HEALTHY)
    render(<ApiStatus />)
    expect(screen.getByText('Checking API connection...')).toBeInTheDocument()
    await advance(0)

    expect(screen.getByText('API Connected')).toBeInTheDocument()
    expect(screen.getByText('Version: 0.1.0')).toBeInTheDocument()
  })

  it.each([
    ['answers 200', () => get.mockResolvedValue({ data: NO_UPLOADS })],
    [
      'answers 503, as when Redis is required',
      () => {
        const error = new AxiosError('Request failed with status code 503')
        const detail = { ...NO_UPLOADS, status: 'unavailable' }
        error.response = { status: 503, data: { detail } } as AxiosResponse
        get.mockRejectedValue(error)
      },
    ],
  ])('says uploads are unavailable when the server %s', async (_name, answer) => {
    answer()
    render(<ApiStatus />)
    await advance(0)

    expect(screen.getByText('Uploads Unavailable')).toBeInTheDocument()
    expect(
      screen.getByText(
        'The server cannot take uploads right now. Try again in a few minutes. ' +
          'If it goes on, tell your operator.'
      )
    ).toBeInTheDocument()
    expect(screen.queryByText('API Connected')).not.toBeInTheDocument()
  })

  it('goes back to connected once uploads work again', async () => {
    get.mockResolvedValueOnce({ data: NO_UPLOADS }).mockResolvedValue(HEALTHY)
    render(<ApiStatus />)
    await advance(30_000)

    expect(screen.getByText('API Connected')).toBeInTheDocument()
    expect(screen.queryByText('Uploads Unavailable')).not.toBeInTheDocument()
  })

  it.each([
    ['an HTML page', '<!doctype html><title>RAG Processor</title>'],
    ['another status', { status: 'error' }],
    ['an empty body', ''],
    ['null', null],
  ])('shows offline when a 200 answer holds %s', async (_name, data) => {
    get.mockResolvedValue({ data })
    render(<ApiStatus />)
    await advance(0)

    expect(screen.getByText('API Offline')).toBeInTheDocument()
    expect(screen.queryByText('API Connected')).not.toBeInTheDocument()
  })

  it.each([
    ['there is no answer', undefined, 'The server could not be reached. Check your connection.'],
    ['a proxy answers', 502, 'The server is not available right now.'],
    ['the server fails', 500, 'The server is not available right now.'],
    ['the session ended', 401, 'You are signed out. Reload the page to sign in again.'],
  ])('shows offline in plain words when %s', async (_name, status, reason) => {
    const error = new AxiosError(`Request failed with status code ${status}`)
    if (status) error.response = { status } as AxiosResponse
    get.mockRejectedValue(error)
    render(<ApiStatus />)
    await advance(0)

    expect(screen.getByText('API Offline')).toBeInTheDocument()
    expect(screen.getByText(reason)).toBeInTheDocument()
    expect(screen.queryByText(/status code/)).not.toBeInTheDocument()
  })

  it('keeps the last result on screen while the next poll runs', async () => {
    get.mockResolvedValueOnce(HEALTHY)
    render(<ApiStatus />)
    await advance(0)

    let failPoll: (reason: Error) => void = () => {}
    get.mockReturnValueOnce(new Promise((_resolve, reject) => (failPoll = reject)))
    await advance(30_000)

    expect(get).toHaveBeenCalledTimes(2)
    expect(screen.getByText('API Connected')).toBeInTheDocument()
    expect(screen.queryByText('Checking API connection...')).not.toBeInTheDocument()

    failPoll(new Error('Network Error'))
    await advance(0)
    expect(screen.getByText('API Offline')).toBeInTheDocument()
  })

  it('announces changes from a live region that stays mounted', async () => {
    get.mockResolvedValue(HEALTHY)
    render(<ApiStatus />)
    const region = screen.getByText('Checking API connection...').closest('[aria-live]')
    await advance(0)

    expect(region).toHaveAttribute('aria-live', 'polite')
    expect(region).toContainElement(screen.getByText('API Connected'))
  })

  it('stops polling and cancels the request when it is removed', async () => {
    get.mockReturnValue(new Promise(() => {}))
    const { unmount } = render(<ApiStatus />)
    await advance(0)
    const signal = get.mock.calls[0][1]?.signal

    unmount()
    await advance(60_000)

    expect(signal?.aborted).toBe(true)
    expect(get).toHaveBeenCalledTimes(1)
  })
})
