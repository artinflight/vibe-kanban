import { test } from 'node:test';
import assert from 'node:assert/strict';
import { serveWorkspaceQueue } from './workspace-queue.mjs';

test('reject direct or foreign requests before accessing the queue', async () => {
  const headers = {
    host: 'vibe.local',
    'x-forwarded-proto': 'https',
    'sec-fetch-site': 'same-origin',
    'x-vk-queue': '1',
  };
  for (const patch of [
    { method: 'POST' },
    { socket: { remoteAddress: '192.0.2.1' } },
    { headers: { ...headers, 'sec-fetch-site': 'cross-site' } },
    { headers: { ...headers, host: 'example.org' } },
    { headers: { ...headers, 'x-vk-queue': undefined } },
  ]) {
    let status;
    let body;
    await serveWorkspaceQueue(
      {
        method: 'GET',
        headers,
        socket: { remoteAddress: '127.0.0.1' },
        ...patch,
      },
      {
        setHeader() {},
        writeHead(code) {
          status = code;
          return this;
        },
        end(data) {
          body = data;
        },
      }
    );
    assert.equal(status, 403);
    assert.equal(body, '[]');
  }
});
