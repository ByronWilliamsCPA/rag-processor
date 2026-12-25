// SPDX-FileCopyrightText: 2025 Byron Williams
// SPDX-License-Identifier: MIT

/**
 * Stand-in for the FastAPI backend, for smoke-test-image.sh only.
 *
 * It reports back what nginx passed on, so the script can check the proxy
 * settings without building the backend image.
 */
import { createServer } from 'node:http'

const server = createServer(async (request, response) => {
  let bodyBytes = 0
  for await (const chunk of request) {
    bodyBytes += chunk.length
  }
  response.writeHead(200, {
    'Content-Type': 'application/json',
    // Differs from the value in nginx.conf, which must not override it.
    'X-Frame-Options': 'SAMEORIGIN',
  })
  response.end(
    JSON.stringify({ status: 'ok', url: request.url, headers: request.headers, bodyBytes })
  )
})

server.on('upgrade', (request, socket) => {
  socket.end(
    'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n' +
      `X-Seen-Url: ${request.url}\r\nX-Seen-Host: ${request.headers.host}\r\n\r\n`
  )
})

server.listen(8000, '0.0.0.0')
