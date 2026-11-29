import { expect, test } from '@playwright/test'
import { resolve } from 'node:path'

test('a local upload retrieves indexed release notes through the dashboard', async ({ page }) => {
  test.skip(!process.env.BRIDGEWATCH_DEMO_URL, 'Requires the seeded local RAG stack')
  test.setTimeout(300_000)
  await page.goto('/#/repositories')
  await page.getByRole('radio', { name: 'Iterative', exact: true }).click()
  await page.locator('input[type=file]').setInputFiles(resolve('../examples/ex-repo.zip'))
  await page.getByRole('button', { name: 'Upload', exact: true }).click()
  await page.getByRole('button', { name: 'Extract', exact: true }).click()
  const response = page.waitForResponse(r => r.url().endsWith('/api/search') && r.status() === 200)
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  const { results } = await (await response).json()
  expect(results.length).toBeGreaterThan(0)
  for (const hit of results) {
    expect(hit.source_uri).toMatch(/^https:\/\/github\.com\/openai\/openai-python\/releases\/tag\/v/)
    expect(hit.commit_sha).toMatch(/^[a-f0-9]{40}$/)
  }
  await page.locator('.queries summary').filter({ hasText: 'openai' }).click()
  await expect(page.locator('.passages a').first()).toHaveAttribute('href', results[0].source_uri)
  const analysis = page.waitForResponse(r => r.url().endsWith('/agent/analyze') && r.status() === 200)
  await page.getByRole('button', { name: 'Analyze', exact: true }).click()
  const events = (await (await analysis).text()).trim().split('\n').map(line => JSON.parse(line))
  expect(events[0].model).toBe('qwen2.5:0.5b')
  expect(events.at(-1)?.recommendation?.dependencies[0]?.name).toBe('openai')
  await expect(page.locator('.recommendation .summary')).toBeVisible()
})
