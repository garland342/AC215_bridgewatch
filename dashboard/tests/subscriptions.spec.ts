import { expect, test } from '@playwright/test'

const INSTALL_URL = 'https://github.com/apps/bridgewatch-test/installations/new'

const SUBSCRIPTIONS = {
  configured: true,
  install_url: INSTALL_URL,
  subscriptions: [
    {
      repository: 'someone/demo-app', url: 'https://github.com/someone/demo-app', integrations: ['openai'],
      since: '2026-11-26T00:00:00Z', notes: 'Subscribed by the Bridgewatch GitHub App',
      versions: { openai: '3.36.0' },
      reports: [{ event_id: 'e1', change: 'openai release v3.60.0', opened: true,
        issue_url: 'https://github.com/someone/demo-app/issues/1', reported_at: '2026-11-30T20:17:00Z' }],
    },
    {
      repository: 'someone/other', url: 'https://github.com/someone/other', integrations: ['stripe'],
      since: '2026-11-01T00:00:00Z', notes: null, reports: [],
      versions: {},
    },
  ],
}

test('lists subscribed repositories with links to their reports', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: SUBSCRIPTIONS }))
  await page.goto('/#/repositories')

  await expect(page.getByRole('heading', { name: 'Repositories', level: 1 })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Repositories', exact: true })).toHaveAttribute('aria-current', 'page')
  // The old page name is gone from the navigation, but its links (and the App's Setup URL) still work.
  await expect(page.getByRole('link', { name: 'Subscriptions' })).toHaveCount(0)
  const issue = page.getByRole('link', { name: 'openai release v3.60.0' })
  await expect(issue).toHaveAttribute('href', 'https://github.com/someone/demo-app/issues/1')
  // The name opens the repository's page; GitHub is a separate link.
  await expect(page.getByRole('link', { name: 'someone/demo-app' })).toHaveAttribute('href', '#/repositories/someone/demo-app')
  await expect(page.getByRole('row', { name: /someone\/demo-app/ }).getByRole('link', { name: 'GitHub ↗' }))
    .toHaveAttribute('href', 'https://github.com/someone/demo-app')
  await expect(page.getByRole('row', { name: /someone\/other/ }).getByText('None yet')).toBeVisible()
  // "since" is a UTC date and must not shift a day in the viewer's time zone.
  await expect(page.getByRole('row', { name: /someone\/demo-app/ })).toContainText('Nov 30, 2026')
})

test('explains an empty or unconfigured subscriber list', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { configured: false, install_url: null, subscriptions: [] } }))
  await page.goto('/#/subscriptions')
  await expect(page.getByText('No subscriber list is available to this service')).toBeVisible()
  await expect(page.locator('table.subscriptions')).toHaveCount(0)
  // No App configured: no install button, and the hand-subscribe hint instead.
  await expect(page.getByRole('link', { name: /Install GitHub App|Connect repository/ })).toHaveCount(0)
  await expect(page.getByText('bridgewatch-monitor subscribe owner/repo')).toBeVisible()
})

test('offers the GitHub App install and shows watched package counts', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: SUBSCRIPTIONS }))
  await page.goto('/#/subscriptions')

  await expect(page.getByRole('link', { name: /Connect repository/ })).toHaveAttribute('href', INSTALL_URL)
  await expect(page.getByRole('row', { name: /someone\/demo-app/ }).getByText('1 watched')).toBeVisible()
  await expect(page.getByRole('columnheader')).toHaveText(['Repository', 'Packages', 'Latest review', 'Action'])
  // How a repository was connected and how changes reach it are internal.
  await expect(page.getByRole('columnheader', { name: 'Connected via' })).toHaveCount(0)
  await expect(page.getByRole('columnheader', { name: 'Delivery' })).toHaveCount(0)
  await expect(page.getByRole('status')).toHaveCount(0)
})

test('welcomes people back from installing and reloads the list', async ({ page }) => {
  let requests = 0
  await page.route('**/api/subscriptions', (route) => {
    requests += 1
    // The webhook hasn't subscribed the repository yet on the first request.
    return route.fulfill({ json: requests === 1 ? { ...SUBSCRIPTIONS, subscriptions: [] } : SUBSCRIPTIONS })
  })
  // GitHub's Setup URL redirect adds its query before the fragment.
  await page.goto('/?installation_id=1&setup_action=install#/subscriptions')

  await expect(page.getByRole('status')).toContainText('Bridgewatch was installed')
  await expect(page.getByRole('heading', { name: 'Repositories', level: 1 })).toBeVisible()
  // GitHub's query is removed so reloading doesn't repeat the welcome.
  await expect.poll(() => page.url()).not.toContain('setup_action')
  // The scheduled reload picks up the newly subscribed repository.
  await expect(page.getByRole('link', { name: 'someone/demo-app' })).toBeVisible({ timeout: 8000 })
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

test('lists the supported packages by registry, linking to their upstream releases', async ({ page }) => {
  const supported = [
    { integration: 'axios', ecosystem: 'npm', name: 'axios', repository: 'axios/axios' },
    { integration: 'openai-node', ecosystem: 'npm', name: 'openai', repository: 'openai/openai-node' },
    { integration: 'openai', ecosystem: 'pypi', name: 'openai', repository: 'openai/openai-python' },
  ]
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, supported } }))
  await page.goto('/#/subscriptions')

  const section = page.locator('section.supported')
  const catalog = section.locator('details')
  await expect(catalog).not.toHaveAttribute('open', '')
  await catalog.locator('summary').click()
  await expect(section.getByRole('heading', { name: /JavaScript \(npm\)/ })).toContainText('2')
  await expect(section.getByRole('heading', { name: /Python \(PyPI\)/ })).toContainText('1')
  await expect(section.getByRole('link', { name: 'axios' })).toHaveAttribute('href', 'https://github.com/axios/axios/releases')
})

test('hides the supported packages when the API sends none', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: SUBSCRIPTIONS }))
  await page.goto('/#/subscriptions')
  await expect(page.getByRole('heading', { name: /Connected repositories/ })).toBeVisible()
  await expect(page.locator('section.supported')).toHaveCount(0)
})

test('Review now starts a review and the page follows it until it is done', async ({ page }) => {
  const demo = SUBSCRIPTIONS.subscriptions[0]
  let state = 'ready'
  const asked: unknown[] = []
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, subscriptions: [
    { ...demo, app_connected: true, review: { state } },
    { ...SUBSCRIPTIONS.subscriptions[1], app_connected: false, review: { state: 'ready' } },
  ] } }))
  await page.route('**/api/review', (route) => {
    asked.push(route.request().postDataJSON())
    state = 'reviewing'
    return route.fulfill({ json: { started: true, message: 'Review started: openai 3.36.0 → 3.68.0.' } })
  })
  await page.goto('/#/subscriptions')

  const row = page.getByRole('row', { name: /someone\/demo-app/ })
  await row.getByRole('button', { name: 'Review now' }).click()
  await expect(row.getByRole('button', { name: 'Reviewing…' })).toBeDisabled()
  expect(asked).toEqual([{ repository: 'someone/demo-app' }])
  // Visible progress: a banner naming the repository, and the row itself.
  await expect(page.getByRole('status').filter({ hasText: 'Bridgewatch is reviewing' })).toContainText('someone/demo-app')
  await expect(row.locator('.pending')).toHaveText('Reviewing…')

  // When the review is done, the banner goes and the button comes back.
  state = 'ready'
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await expect(row.getByRole('button', { name: 'Review now' })).toBeEnabled()
  await expect(page.getByText('Bridgewatch is reviewing')).toHaveCount(0)
  // Added by hand: no button, just why.
  const other = page.getByRole('row', { name: /someone\/other/ })
  await expect(other.getByText('App not installed')).toBeVisible()
  await expect(other.getByRole('button')).toHaveCount(0)
})

test('a cooldown disables the button, and a refusal is a short note', async ({ page }) => {
  const soon = new Date(Date.now() + 6 * 60000 - 1000).toISOString()
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, subscriptions: [
    { ...SUBSCRIPTIONS.subscriptions[0], app_connected: true, review: { state: 'cooldown', available_at: soon } },
    { ...SUBSCRIPTIONS.subscriptions[1], app_connected: true, review: { state: 'ready' } },
  ] } }))
  await page.route('**/api/review', (route) =>
    route.fulfill({ json: { started: false, message: 'Up to date: nothing to review.' } }))
  await page.goto('/#/subscriptions')

  await expect(page.getByRole('row', { name: /someone\/demo-app/ }).getByRole('button', { name: 'Available in 6 min' }))
    .toBeDisabled()
  const other = page.getByRole('row', { name: /someone\/other/ })
  await other.getByRole('button', { name: 'Review now' }).click()
  await expect(other.getByRole('status')).toHaveText('Up to date: nothing to review.')
})

test('a review of several upgrades is listed like any other report', async ({ page }) => {
  const demo = SUBSCRIPTIONS.subscriptions[0]
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, subscriptions: [
    { ...demo, reports: [{ event_id: 'onboarding', change: 'openai 3.36.0 → 3.68.0', opened: true,
      issue_url: 'https://github.com/someone/demo-app/issues/5', reported_at: '2026-12-12T15:26:00Z' }] },
  ] } }))
  await page.goto('/#/subscriptions')
  await expect(page.getByRole('link', { name: 'openai 3.36.0 → 3.68.0' })).toHaveAttribute('href', 'https://github.com/someone/demo-app/issues/5')
  await expect(page.getByText(/onboarding/i)).toHaveCount(0)
})

test('shows only the latest review and links to the full history', async ({ page }) => {
  const demo = SUBSCRIPTIONS.subscriptions[0]
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, subscriptions: [
    { ...demo, reports: [
      { event_id: 'e1', change: 'openai release v3.68.0', opened: true, kind: 'pull_request',
        issue_url: 'https://github.com/someone/demo-app/pull/9', reported_at: '2026-12-13T15:00:00Z' },
      { event_id: 'e2', change: 'httpx release 0.28.1', opened: true, kind: 'issue',
        issue_url: 'https://github.com/someone/demo-app/issues/8', reported_at: '2026-12-13T14:00:00Z' },
    ] },
  ] } }))
  await page.goto('/#/subscriptions')
  const row = page.getByRole('row', { name: /someone\/demo-app/ })
  await expect(row.getByText('Fix proposed')).toBeVisible()
  await expect(row.getByRole('link', { name: 'openai release v3.68.0' }))
    .toHaveAttribute('href', 'https://github.com/someone/demo-app/pull/9')
  await expect(row.getByRole('link', { name: 'httpx release 0.28.1' })).toHaveCount(0)
  await page.route('**/api/repositories/someone/demo-app', (route) => route.fulfill({ json: {
    repository: demo.repository, url: demo.url, since: demo.since,
    app_connected: false, review: { state: 'ready' }, packages: [], reviews: [],
  } }))
  await row.getByRole('link', { name: /View review history/ }).click()
  await expect(page.getByRole('heading', { name: 'Reviews', exact: true })).toBeFocused()
})

test('without the GitHub App there is no Review now', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: { ...SUBSCRIPTIONS, install_url: null } }))
  await page.goto('/#/subscriptions')
  await expect(page.getByRole('row', { name: /someone\/demo-app/ })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Review now' })).toHaveCount(0)
})

