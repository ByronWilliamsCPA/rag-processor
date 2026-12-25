/**
 * Answers axios requests from a table of routes, so tests run the real request
 * code (URLs, parameters, error handling) without a server.
 */

import axios, { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'

export interface MockRequest {
  method: string
  path: string
  params: URLSearchParams
  data: unknown
  headers: AxiosHeaders
  withCredentials: boolean
  /** Report how much of the request has been sent, as the browser does. */
  sendProgress: (loaded: number, total: number) => void
}

export interface MockReply {
  status?: number
  body?: unknown
  headers?: Record<string, string>
}

/** A route throws this when the request gets no answer at all. */
export class NoAnswer extends Error {}

type MockRoute = MockReply | ((request: MockRequest) => MockReply | Promise<MockReply>)

const realAdapter = axios.defaults.adapter

/**
 * Install the routes, keyed by method and path, e.g. `GET /api/v1/batch/b1`.
 * A route given as an object is always answered with that object. Requests that
 * match no route get a 404. Returns the list of requests received so far.
 */
export function mockApi(routes: Record<string, MockRoute>): MockRequest[] {
  const requests: MockRequest[] = []

  axios.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
    // The base URL may be empty, meaning the page's own origin
    const url = new URL(axios.getUri(config), window.location.href)
    const request: MockRequest = {
      method: (config.method ?? 'get').toUpperCase(),
      path: url.pathname,
      params: url.searchParams,
      data: config.data as unknown,
      headers: AxiosHeaders.from(config.headers),
      withCredentials: config.withCredentials === true,
      sendProgress: (loaded, total) =>
        config.onUploadProgress?.({ loaded, total, bytes: loaded, lengthComputable: true }),
    }
    requests.push(request)

    const route = routes[`${request.method} ${request.path}`]
    let reply: MockReply
    try {
      reply = typeof route === 'function' ? await route(request) : (route ?? { status: 404 })
    } catch (err) {
      if (!(err instanceof NoAnswer)) throw err
      throw new AxiosError('Network Error', AxiosError.ERR_NETWORK, config)
    }
    if (config.signal?.aborted) throw new axios.CanceledError()

    const response = {
      status: reply.status ?? 200,
      statusText: '',
      headers: new AxiosHeaders(reply.headers),
      data: config.responseType === 'blob' ? new Blob([String(reply.body ?? '')]) : reply.body,
      config,
    }
    if (response.status >= 400) {
      throw new AxiosError(
        `Request failed with status code ${response.status}`,
        AxiosError.ERR_BAD_REQUEST,
        config,
        null,
        response
      )
    }
    return response
  }

  return requests
}

/** Make every request fail as if the network were down. */
export function mockNetworkDown(): void {
  axios.defaults.adapter = (config) =>
    Promise.reject(new AxiosError('Network Error', AxiosError.ERR_NETWORK, config))
}

/** Put back the real axios adapter. */
export function restoreApi(): void {
  axios.defaults.adapter = realAdapter
}
