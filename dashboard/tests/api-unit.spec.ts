import { test, expect } from '@playwright/test'
import { getJson } from '../src/api'

test('API client preserves server errors and handles a non-JSON proxy response', async () => {
  const fetch = globalThis.fetch
  try {
    globalThis.fetch = async () => Response.json({ detail: 'Repository not found' }, { status: 404 })
    await expect(getJson('/api/repos/missing')).rejects.toThrow('Repository not found')
    globalThis.fetch = async () => new Response('bad gateway', { status: 502 })
    await expect(getJson('/api/health')).rejects.toThrow('HTTP 502')
  } finally {
    globalThis.fetch = fetch
  }
})
