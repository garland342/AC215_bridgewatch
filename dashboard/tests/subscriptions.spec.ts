import { expect, test } from '@playwright/test'

const SUBSCRIPTIONS = {
  configured: true,
  subscriptions: [
    {
      repository: 'someone/demo-app', url: 'https://github.com/someone/demo-app', integrations: ['openai'],
      delivery: 'hosted', since: '2026-11-26T00:00:00Z', notes: 'Subscribed by subscribe',
      reports: [{ event_id: 'e1', change: 'openai release v3.60.0', opened: true,
        issue_url: 'https://github.com/someone/demo-app/issues/1', reported_at: '2026-11-30T20:17:00Z' }],
    },
    {
      repository: 'someone/other', url: 'https://github.com/someone/other', integrations: ['stripe'],
      delivery: 'dispatch', since: '2026-11-01T00:00:00Z', notes: null, reports: [],
    },
  ],
}

test('lists subscribed repositories with links to their reports', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: SUBSCRIPTIONS }))
  await page.goto('/#/subscriptions')

  await expect(page.getByRole('heading', { name: 'Subscriptions', level: 1 })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Subscriptions' })).toHaveAttribute('aria-current', 'page')
  const issue = page.getByRole('link', { name: 'openai release v3.60.0' })
  await expect(issue).toHaveAttribute('href', 'https://github.com/someone/demo-app/issues/1')
  await expect(page.getByRole('link', { name: 'someone/demo-app' })).toHaveAttribute('href', 'https://github.com/someone/demo-app')
  await expect(page.getByRole('row', { name: /someone\/other/ }).getByText('None yet')).toBeVisible()
  // "since" is a UTC date and must not shift a day in the viewer's time zone.
  await expect(page.getByRole('row', { name: /someone\/demo-app/ })).toContainText('Nov 26, 2026')
})

test('explains an empty or unconfigured subscriber list', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { configured: false, subscriptions: [] } }))
  await page.goto('/#/subscriptions')
  await expect(page.getByText('No subscriber list is available to this service')).toBeVisible()
  await expect(page.locator('table.subscriptions')).toHaveCount(0)
})

test('shows an error and recovers on refresh', async ({ page }) => {
  let fail = true
  await page.route('**/api/subscriptions', (route) => fail
    ? route.fulfill({ status: 503, json: { detail: 'The subscriber list is unavailable' } })
    : route.fulfill({ json: SUBSCRIPTIONS }))
  await page.goto('/#/subscriptions')
  await expect(page.getByRole('alert')).toContainText('The subscriber list is unavailable')

  fail = false
  await page.getByRole('button', { name: 'Refresh' }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'openai release v3.60.0' })).toBeVisible()
})
