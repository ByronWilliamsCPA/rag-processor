// SPDX-FileCopyrightText: 2025 Byron Williams
// SPDX-License-Identifier: MIT

/**
 * Stand-in for the FastAPI backend, for smoke-test-image.sh only.
 *
 * It reports back what nginx passed on, so the script can check the proxy
 * settings without building the backend image.
 */
import { createHash } from 'node:crypto'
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
  const key = request.headers['sec-websocket-key']
  if (!key) {
    socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n')
    return
  }
  // RFC 6455 fixes SHA-1 and this GUID for the handshake; neither protects a secret.
  const accept = createHash('sha1')
    .update(`${key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
    .digest('base64')
  socket.end(
    'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n' +
      `Sec-WebSocket-Accept: ${accept}\r\n` +
      `X-Seen-Url: ${request.url}\r\nX-Seen-Host: ${request.headers.host}\r\n\r\n`
  )
})

server.listen(8000, '0.0.0.0')
