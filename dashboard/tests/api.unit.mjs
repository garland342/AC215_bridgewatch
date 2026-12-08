import assert from 'node:assert/strict'
import { mock, test } from 'node:test'
import { getJson } from '../src/api.ts'

test('API client decodes successes and surfaces JSON and proxy errors', async () => {
  const request = mock.method(globalThis, 'fetch')
  try {
    request.mock.mockImplementationOnce(async () => Response.json({ status: 'ok' }))
    assert.deepEqual(await getJson('/api/health'), { status: 'ok' })
    request.mock.mockImplementationOnce(async () => Response.json({ detail: 'missing' }, { status: 404 }))
    await assert.rejects(getJson('/api/repos/missing'), /missing/)
    request.mock.mockImplementationOnce(async () => new Response('bad gateway', { status: 502 }))
    await assert.rejects(getJson('/api/health'), /HTTP 502/)
  } finally {
    request.mock.restore()
  }
})
