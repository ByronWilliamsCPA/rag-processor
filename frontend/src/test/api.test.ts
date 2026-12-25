import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolveApiOrigin } from '@/lib/api'

/** Load the module again with a different build-time VITE_API_URL. */
async function loadApi(configured: string | undefined) {
  vi.resetModules()
  vi.stubEnv('VITE_API_URL', configured)
  return import('@/lib/api')
}

afterEach(() => {
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
})

describe('resolveApiOrigin', () => {
  it.each([undefined, '', '   '])('uses the page origin when unset (%j)', (value) => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {})
    expect(resolveApiOrigin(value)).toBe('')
    expect(error).not.toHaveBeenCalled()
  })

  it.each([
    ['https://api.example.com', 'https://api.example.com'],
    ['https://api.example.com/', 'https://api.example.com'],
    ['http://localhost:8000', 'http://localhost:8000'],
    [' http://localhost:8000/ ', 'http://localhost:8000'],
    ['HTTPS://API.example.com', 'https://api.example.com'],
  ])('accepts the origin %j', (value, origin) => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {})
    expect(resolveApiOrigin(value)).toBe(origin)
    expect(error).not.toHaveBeenCalled()
  })

  it.each([
    '/api',
    'api.example.com',
    'localhost:8000',
    'https://api.example.com/api',
    'https://api.example.com?x=1',
    'https://user@api.example.com',
    'ftp://api.example.com',
  ])('reports and ignores %j', (value) => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {})
    expect(resolveApiOrigin(value)).toBe('')
    expect(error).toHaveBeenCalledTimes(1)
    expect(error.mock.calls[0][0]).toContain('VITE_API_URL must be an origin')
  })
})

describe('apiUrl', () => {
  it.each([
    [undefined, '/api/v1/ingest'],
    ['https://api.example.com/', 'https://api.example.com/api/v1/ingest'],
  ])('with VITE_API_URL=%j returns %j', async (configured, expected) => {
    const { apiUrl } = await loadApi(configured)
    expect(apiUrl('/api/v1/ingest')).toBe(expected)
  })

  it('never doubles the /api prefix', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const { apiUrl } = await loadApi('/api')
    expect(apiUrl('/api/v1/user/me')).toBe('/api/v1/user/me')
  })
})

describe('wsUrl', () => {
  it.each([
    [undefined, `ws://${window.location.host}/ws/batch/b-1`],
    ['http://localhost:8000', 'ws://localhost:8000/ws/batch/b-1'],
    ['https://api.example.com/', 'wss://api.example.com/ws/batch/b-1'],
  ])('with VITE_API_URL=%j returns %j', async (configured, expected) => {
    const { wsUrl } = await loadApi(configured)
    expect(wsUrl('/ws/batch/b-1')).toBe(expected)
  })
})
