import { expect, test } from '@playwright/test'

// The repository page (packages and reviews) and a review's page (report and
// proposed fix), with the API mocked.

const REPOSITORY = {
  repository: 'someone/demo-app',
  url: 'https://github.com/someone/demo-app',
  since: '2026-12-12T15:35:03Z',
  app_connected: true,
  review: { state: 'ready' },
  packages: [
    { integration: 'openai', ecosystem: 'pypi', package: 'openai', upstream: 'openai/openai-python', pinned: '3.36.0',
      assumed: false, latest: '3.68.0', status: 'affected',
      review: { id: 'aaaaaaaaaaaaaaaa', kind: 'pull_request', issue_url: 'https://github.com/someone/demo-app/pull/13',
        reported_at: '2026-12-14T05:45:41Z', verdict: 'affected' } },
    { integration: 'pydantic', ecosystem: 'pypi', package: 'pydantic', upstream: 'pydantic/pydantic', pinned: '2.13.5',
      assumed: false, latest: '2.14.4', status: 'not_affected', review: null },
    { integration: 'express', ecosystem: 'npm', package: 'express', upstream: 'expressjs/express', pinned: '5.1.0',
      assumed: true, latest: '5.1.0', status: 'up_to_date', review: null },
    { integration: 'httpx', ecosystem: 'pypi', package: 'httpx', upstream: 'encode/httpx', pinned: '0.27.0',
      assumed: false, latest: '0.28.1', status: 'update_available', review: null },
  ],
  reviews: [
    { id: 'aaaaaaaaaaaaaaaa', event_id: 'onboarding', change: 'openai 3.36.0 → 3.68.0', kind: 'pull_request',
      issue_url: 'https://github.com/someone/demo-app/pull/13', opened: true, reported_at: '2026-12-14T05:45:41Z',
      verdict: 'affected', has_detail: true },
    { id: 'bbbbbbbbbbbbbbbb', event_id: 'e1', change: 'openai release v3.60.0', kind: 'issue',
      issue_url: 'https://github.com/someone/demo-app/issues/1', opened: true, reported_at: '2026-12-02T10:00:00Z',
      has_detail: false },
  ],
}

const REVIEW = {
  ...REPOSITORY.reviews[0],
  upgrades: [{ integration: 'openai', from: '3.36.0', to: '3.68.0' }],
  report: '## Summary\n\n`client.images.generate(user=...)` must change.\n\n<script>alert(1)</script>\n\n[bad](javascript:alert(1))\n\nVerdict: affected',
  diff: [{ path: 'app/images.py', patch: '--- a/app/images.py\n+++ b/app/images.py\n@@ -1,2 +1,2 @@\n-    user=customer_id,\n+    safety_identifier=customer_id,\n' }],
  commit: '1234567890abcdef',
  tool_calls: { compare_package_versions: 2, read_file: 4 },
}

test('the list opens a repository page with each package, its versions and status', async ({ page }) => {
  await page.route('**/api/subscriptions', (route) => route.fulfill({ json: {
    configured: true, install_url: null, subscriptions: [{ repository: 'someone/demo-app', url: REPOSITORY.url,
      integrations: ['openai'], since: REPOSITORY.since, notes: null, versions: {}, reports: [] }] } }))
  await page.route('**/api/repositories/someone/demo-app', (route) => route.fulfill({ json: REPOSITORY }))
  await page.goto('/#/repositories')
  await page.getByRole('link', { name: 'someone/demo-app' }).click()

  await expect(page).toHaveURL(/#\/repositories\/someone\/demo-app$/)
  await expect(page.getByRole('heading', { name: 'someone/demo-app', level: 1 })).toBeVisible()
  await expect(page.getByRole('link', { name: 'Repositories', exact: true }).first()).toHaveAttribute('aria-current', 'page')
  await expect(page.getByRole('columnheader')).toHaveText(['Package', 'Pinned', 'Latest', 'Status', 'Last review'])

  const openai = page.getByRole('row', { name: /openai/ }).first()
  await expect(openai).toContainText('3.36.0')
  await expect(openai.getByRole('link', { name: '3.68.0' })).toHaveAttribute('href', 'https://github.com/openai/openai-python/releases')
  await expect(openai).toContainText('Change affects you')
  await expect(openai.getByRole('link', { name: 'Dec 14, 2026' })).toHaveAttribute('href', '#/repositories/someone/demo-app/reviews/aaaaaaaaaaaaaaaa')
  await expect(page.getByRole('row', { name: /pydantic/ })).toContainText('Not affected')
  await expect(page.getByRole('row', { name: /httpx/ })).toContainText('Update available')
  // Not pinned: marked as assumed.
  await expect(page.getByRole('row', { name: /express/ })).toContainText('~5.1.0')
  await expect(page.getByRole('row', { name: /express/ })).toContainText('Up to date')
  await expect(page.getByText('1 affected')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Review now' })).toBeVisible()
})

test('the review history links to each review, and older ones to GitHub only', async ({ page }) => {
  await page.route('**/api/repositories/someone/demo-app', (route) => route.fulfill({ json: REPOSITORY }))
  await page.goto('/#/repositories/someone/demo-app')

  const history = page.locator('.review-list')
  await expect(history.getByRole('link', { name: 'openai 3.36.0 → 3.68.0' }))
    .toHaveAttribute('href', '#/repositories/someone/demo-app/reviews/aaaaaaaaaaaaaaaa')
  await expect(history.getByRole('listitem').first()).toContainText('Pull request')
  // Recorded before reports were kept: no detail page, only the issue.
  await expect(history.getByRole('link', { name: 'openai release v3.60.0' })).toHaveCount(0)
  await expect(history.getByRole('link', { name: 'Issue on GitHub' })).toHaveAttribute('href', 'https://github.com/someone/demo-app/issues/1')
})

test('a review shows its report safely and the proposed fix as a diff', async ({ page }) => {
  const dialogs: string[] = []
  page.on('dialog', (dialog) => {
    dialogs.push(dialog.message())
    void dialog.dismiss()
  })
  await page.route('**/api/repositories/someone/demo-app/reviews/aaaaaaaaaaaaaaaa', (route) => route.fulfill({ json: REVIEW }))
  await page.goto('/#/repositories/someone/demo-app/reviews/aaaaaaaaaaaaaaaa')

  await expect(page.getByRole('heading', { name: 'openai 3.36.0 → 3.68.0', level: 1 })).toBeVisible()
  await expect(page.getByRole('link', { name: 'View pull request on GitHub ↗' })).toHaveAttribute('href', 'https://github.com/someone/demo-app/pull/13')
  await expect(page.getByText('1234567')).toBeVisible()
  // The markdown is rendered (heading, code), but raw HTML and unsafe links are not.
  await expect(page.locator('.markdown h2')).toHaveText('Summary')
  await expect(page.locator('.markdown code').first()).toHaveText('client.images.generate(user=...)')
  await expect(page.locator('.markdown script')).toHaveCount(0)
  await expect(page.locator('.markdown a', { hasText: 'bad' })).not.toHaveAttribute('href', /javascript/)
  // The diff colors removed and added lines.
  await expect(page.locator('.diff .del')).toHaveText('-    user=customer_id,')
  await expect(page.locator('.diff .add')).toHaveText('+    safety_identifier=customer_id,')
  await page.getByText('Tools used', { exact: true }).click()
  await expect(page.getByText('compare_package_versions ×2, read_file ×4')).toBeVisible()
  await expect(page.getByRole('link', { name: 'someone/demo-app' })).toHaveAttribute('href', '#/repositories/someone/demo-app')
  expect(dialogs).toEqual([])
})

test('an unknown repository or review says so', async ({ page }) => {
  await page.route('**/api/repositories/someone/missing', (route) => route.fulfill({ status: 404, json: { detail: 'Repository not connected' } }))
  await page.goto('/#/repositories/someone/missing')
  await expect(page.getByRole('alert')).toContainText('not connected')
})

test('a running review is shown and the page reloads until it finishes', async ({ page }) => {
  let requests = 0
  await page.route('**/api/repositories/someone/demo-app', (route) => {
    requests += 1
    return route.fulfill({ json: requests === 1 ? { ...REPOSITORY, review: { state: 'reviewing' } } : REPOSITORY })
  })
  await page.clock.install()
  await page.goto('/#/repositories/someone/demo-app')
  await expect(page.getByRole('status')).toContainText('Bridgewatch is reviewing this repository')
  await expect(page.getByRole('button', { name: 'Reviewing…' })).toBeDisabled()
  await page.clock.fastForward(16000)
  await expect(page.getByRole('button', { name: 'Review now' })).toBeVisible()
})

test('a not-affected review posted nothing: no GitHub link, and its review page has no GitHub button', async ({ page }) => {
  const quiet = { id: 'cccccccccccccccc', event_id: 'e2', change: 'openai 3.36.0 → 3.68.0', kind: 'none',
    issue_url: null, opened: false, reported_at: '2026-12-14T07:55:00Z', verdict: 'not_affected', has_detail: true }
  await page.route('**/api/repositories/someone/demo-app', (route) =>
    route.fulfill({ json: { ...REPOSITORY, reviews: [quiet, ...REPOSITORY.reviews] } }))
  await page.route('**/api/repositories/someone/demo-app/reviews/cccccccccccccccc', (route) =>
    route.fulfill({ json: { ...quiet, report: 'Nothing breaks.\n\nVerdict: not affected', diff: [], tool_calls: {} } }))
  await page.goto('/#/repositories/someone/demo-app')

  const first = page.locator('.review-list').getByRole('listitem').first()
  await expect(first).toContainText('Not affected')
  await expect(first).toContainText('Nothing posted on GitHub')
  await expect(first.getByRole('link', { name: /on GitHub/ })).toHaveCount(0)

  await first.getByRole('link', { name: 'openai 3.36.0 → 3.68.0' }).click()
  await expect(page.getByText('Nothing breaks.')).toBeVisible()
  await expect(page.getByRole('link', { name: /View (issue|pull request) on GitHub/ })).toHaveCount(0)
})
