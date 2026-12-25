/** The upload and WebSocket hooks must build their URLs through lib/api. */
import { act, renderHook } from '@testing-library/react'
import axios from 'axios'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useUpload } from '@/hooks/useUpload'
import { useWebSocket } from '@/hooks/useWebSocket'
import { useUploadStore } from '@/store/uploadStore'

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('uploads to the ingest endpoint on the page origin', async () => {
  const post = vi.spyOn(axios, 'post').mockRejectedValue(new Error('stop here'))
  useUploadStore.getState().addFiles([new File(['x'], 'a.txt', { type: 'text/plain' })])
  const { result } = renderHook(() => useUpload())

  await act(() => result.current.upload())

  expect(post.mock.calls[0][0]).toBe('/api/v1/ingest')
})

describe('useWebSocket', () => {
  it('connects to the batch stream on the page origin', () => {
    const sockets: string[] = []
    class FakeWebSocket {
      static readonly OPEN = 1
      readyState = 0
      constructor(url: string) {
        sockets.push(url)
      }
      close() {}
    }
    vi.stubGlobal('WebSocket', FakeWebSocket)

    renderHook(() => useWebSocket({ batchId: 'b-1' }))

    // No credential in the URL: the browser sends the Access cookie with the handshake
    expect(sockets).toEqual([`ws://${window.location.host}/ws/batch/b-1`])
  })
})
