/**
 * The dev server must forward the same backend paths as nginx.conf does in
 * production. The other specs mock the API in the browser and cannot see this.
 */

import { createServer as createHttpServer } from 'node:http';
import type { AddressInfo } from 'node:net';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { createServer as createViteServer } from 'vite';

test('forwards API, health and WebSocket requests to API_PROXY_TARGET', async () => {
  const upgrades: string[] = [];
  const backend = createHttpServer((request, response) => {
    response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify({ url: request.url, host: request.headers.host }));
  });
  backend.on('upgrade', (request, socket) => {
    upgrades.push(`${request.headers.host} ${request.url}`);
    socket.destroy();
  });
  await new Promise<void>((resolve) => backend.listen(0, '127.0.0.1', resolve));

  process.env.API_PROXY_TARGET = `http://127.0.0.1:${(backend.address() as AddressInfo).port}`;
  const devServer = await createViteServer({
    configFile: path.resolve(import.meta.dirname, '../vite.config.ts'),
    root: path.resolve(import.meta.dirname, '..'),
    logLevel: 'silent',
    server: { host: '127.0.0.1', port: 0, hmr: false },
  });

  try {
    await devServer.listen();
    const host = `127.0.0.1:${(devServer.httpServer?.address() as AddressInfo).port}`;

    for (const url of ['/api/v1/user/me', '/health', '/health/live']) {
      const response = await fetch(`http://${host}${url}`);
      expect(await response.json()).toEqual({ url, host });
    }

    const socket = new WebSocket(`ws://${host}/ws/batch/1?last_event_id=2`);
    await new Promise((resolve) => socket.addEventListener('close', resolve));
    expect(upgrades).toEqual([`${host} /ws/batch/1?last_event_id=2`]);
  } finally {
    delete process.env.API_PROXY_TARGET;
    await devServer.close();
    backend.close();
  }
});
