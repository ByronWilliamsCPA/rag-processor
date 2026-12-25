import { render, renderHook, screen, waitFor } from '@testing-library/react'
import axios, { AxiosError, type AxiosResponse } from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { Header } from '@/components/Header'
import { useAuth } from '@/hooks/useAuth'
import { useAuthStore } from '@/store/authStore'

const USER = { email: 'ada@example.com', user_id: 'user-1', groups: ['staff'] }
const UNREADABLE = 'Could not check your sign-in. Reload the page.'

function httpError(status: number): AxiosError {
  return new AxiosError(`status ${status}`, undefined, undefined, undefined, {
    status,
  } as AxiosResponse)
}

describe('useAuth', () => {
  const get = vi.spyOn(axios, 'get')

  beforeEach(() => {
    get.mockReset()
    useAuthStore.getState().reset()
  })

  it('signs in the user that the backend reports', async () => {
    get.mockResolvedValue({ data: USER })
    const { result } = renderHook(() => useAuth())

    await waitFor(() => expect(result.current.isAuthenticated).toBe(true))
    expect(result.current.user).toEqual(USER)
    expect(get.mock.calls[0][0]).toBe('/api/v1/user/me')
  })

  it('fills in the optional fields of a user', async () => {
    get.mockResolvedValue({ data: { email: 'ada@example.com' } })
    const { result } = renderHook(() => useAuth())

    await waitFor(() => expect(result.current.isAuthenticated).toBe(true))
    expect(result.current.user).toEqual({ email: 'ada@example.com', user_id: null, groups: [] })
  })

  it.each([
    ['an HTML page', '<!doctype html><title>RAG Processor</title>'],
    ['an object without an email', { detail: 'moved' }],
    ['an empty email', { ...USER, email: '' }],
    ['an email that is not text', { ...USER, email: 7 }],
    ['null', null],
  ])('does not sign anyone in when a 200 answer holds %s', async (_name, data) => {
    get.mockResolvedValue({ data })
    const { result } = renderHook(() => useAuth())

    await waitFor(() => expect(result.current.isLoading).toBe(false))
    expect(result.current.isAuthenticated).toBe(false)
    expect(result.current.user).toBeNull()
    expect(result.current.error).toBe(UNREADABLE)
  })

  it('drops a signed-in user when a later answer is an HTML page', async () => {
    useAuthStore.getState().setUser(USER)
    get.mockResolvedValue({ data: '<!doctype html>' })
    const { result } = renderHook(() => useAuth())

    await waitFor(() => expect(result.current.error).not.toBeNull())
    expect(result.current.isAuthenticated).toBe(false)
  })

  it('treats 401 as signed out, not as an error', async () => {
    get.mockRejectedValue(httpError(401))
    const { result } = renderHook(() => useAuth())

    await waitFor(() => expect(result.current.isLoading).toBe(false))
    expect(result.current.isAuthenticated).toBe(false)
    expect(result.current.error).toBeNull()
  })

  it.each([
    [
      'there is no answer',
      new AxiosError('Network Error'),
      'Cannot reach the server. Check your connection, then reload the page.',
    ],
    [
      'there were too many requests',
      httpError(429),
      'Too many requests. Wait a minute, then reload the page.',
    ],
    [
      'the gateway is down',
      httpError(502),
      'The server is not available. Reload the page in a few minutes.',
    ],
    [
      'the sign-in service is down',
      httpError(503),
      'The server is not available. Reload the page in a few minutes.',
    ],
    ['access is refused', httpError(403), 'You do not have access. Ask your operator.'],
    ['the address is wrong', httpError(404), UNREADABLE],
    ['something else breaks', new Error('boom'), UNREADABLE],
  ])('says what to do when %s', async (_name, failure, message) => {
    get.mockRejectedValue(failure)
    render(<Header />)

    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.queryByText(/status|Network Error|boom|Auth Error/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Reload page' })).toBeInTheDocument()
  })

  it('leaves no Logout button in the header for an HTML answer', async () => {
    get.mockResolvedValue({ data: '<!doctype html>' })
    render(<Header />)

    expect(await screen.findByText(UNREADABLE)).toBeInTheDocument()
    expect(screen.queryByText('Logout')).not.toBeInTheDocument()
  })
})
