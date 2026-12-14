import { expect, test } from '@playwright/test'

for (const mode of ['Auto', 'Iterative']) {
  test(`${mode} analysis works alongside security navigation`, async ({ page }) => {
    const calls: string[] = []
    const crashes: string[] = []
    page.on('pageerror', (error) => crashes.push(error.message))
    await page.route('**/api/health', (route) => route.fulfill({ json: { status: 'ok', service: 'rag' } }))
    await page.route('**/agent/health', (route) => route.fulfill({ json: { status: 'ok', service: 'agent' } }))
    await page.route('**/api/repos', (route) => route.fulfill({
      json: route.request().method() === 'POST'
        ? { repo_id: 'uploaded' }
        : { repos: [], container: 'test', storage_dir: '/data/repos' },
    }))
    await page.route('**/api/repos/uploaded', (route) => route.fulfill({ json: {
      repo_id: 'uploaded', archive: 'pipeline.zip', path: '/data/repos/uploaded',
      uploaded_at: new Date().toISOString(), file_count: 1, total_bytes: 10,
      container: 'test', files: [{ path: 'requirements.txt', size: 10 }], truncated: false,
    } }))
    await page.route('**/api/repos/uploaded/dependencies', (route) => {
      calls.push('extract')
      return route.fulfill({ json: { versions_from: 'upstream-monitor', versions_error: null, dependencies: [{
        name: 'demo', ecosystem: 'pypi', specifier: '==1.0', version: '1.0', pinned: true,
        manifest: 'requirements.txt', latest_version: '1.1', query: 'demo breaking changes 1.0 to 1.1',
      }] } })
    })
    await page.route('**/api/search', (route) => {
      calls.push('retrieve')
      expect(route.request().postDataJSON()).toEqual({ query: 'demo breaking changes 1.0 to 1.1', package_name: 'demo', ecosystem: 'pypi', limit: 5 })
      return route.fulfill({ json: { results: [{ rank: 1, score: 1, title: 'Demo changelog', provider: null,
        source_uri: 'https://example.org/changelog', sdk_version: '1.1', content: 'Compatible release.' }] } })
    })
    await page.route('**/agent/analyze', (route) => {
      calls.push('analyze')
      expect(route.request().postDataJSON().dependencies[0].documents[0].title).toBe('Demo changelog')
      return route.fulfill({ contentType: 'application/x-ndjson', body: JSON.stringify({
        type: 'result', report: 'Validated synthetic recommendation.', recommendation: {
          overall: 'update', summary: 'Demo can be updated after validation.', dependencies: [],
        },
      }) + '\n' })
    })
    await page.route('**/api/security/reports', (route) => route.fulfill({ json: {
      schema_version: 1, status: 'not_scanned', checked_at: null, generated_at: new Date().toISOString(),
      scan_complete: false, freshness: { age_seconds: null, max_age_seconds: 900, expires_at: null },
      errors: [], feeds: [], repositories: [],
    } }))
    await page.goto('/#/upload')
    await page.getByRole('radio', { name: mode, exact: true }).click()
    await page.locator('input[type=file]').setInputFiles({ name: 'pipeline.zip', mimeType: 'application/zip', buffer: Buffer.from('fixture') })
    await page.getByRole('button', { name: 'Upload', exact: true }).click()
    await expect(page.getByRole('heading', { name: 'Pipeline', exact: true })).toBeVisible()
    if (mode === 'Iterative') {
      expect(calls).toEqual([])
      await page.getByRole('button', { name: 'Extract', exact: true }).click()
      await expect(page.getByRole('button', { name: 'Search', exact: true })).toBeEnabled()
      expect(calls).toEqual(['extract'])
      await page.getByRole('button', { name: 'Search', exact: true }).click()
      await expect(page.getByRole('button', { name: 'Analyze', exact: true })).toBeEnabled()
      expect(calls).toEqual(['extract', 'retrieve'])
      await page.getByRole('button', { name: 'Analyze', exact: true }).click()
    }
    await expect(page.getByText('Demo can be updated after validation.')).toBeVisible()
    expect(calls).toEqual(['extract', 'retrieve', 'analyze'])
    await page.getByText('Files', { exact: true }).last().click()
    await expect(page.locator('.files').getByText('requirements.txt')).toBeVisible()
    await page.getByRole('link', { name: 'Security findings', exact: true }).click()
    await expect(page.getByText('Waiting for the first scan', { exact: true })).toBeVisible()
    // The upload page is no longer in the navigation (Repositories lists connected repositories): go back.
    await page.goBack()
    await expect(page.getByRole('radio', { name: mode, exact: true })).toHaveAttribute('aria-checked', 'true')
    expect(crashes).toEqual([])
  })
}

test('a search with no passages explains why instead of showing an empty list', async ({ page }) => {
  await page.route('**/api/health', (route) => route.fulfill({ json: { status: 'ok', service: 'rag' } }))
  await page.route('**/agent/health', (route) => route.fulfill({ json: { status: 'ok', service: 'agent' } }))
  await page.route('**/api/repos', (route) => route.fulfill({
    json: route.request().method() === 'POST'
      ? { repo_id: 'uploaded' }
      : { repos: [], container: 'test', storage_dir: '/data/repos' },
  }))
  await page.route('**/api/repos/uploaded', (route) => route.fulfill({ json: {
    repo_id: 'uploaded', archive: 'empty.zip', path: '/data/repos/uploaded',
    uploaded_at: new Date().toISOString(), file_count: 1, total_bytes: 10,
    container: 'test', files: [{ path: 'requirements.txt', size: 10 }], truncated: false,
  } }))
  // One monitored package with no matching passages, one package no source covers.
  await page.route('**/api/repos/uploaded/dependencies', (route) => route.fulfill({ json: {
    versions_from: 'upstream-monitor', versions_error: null, dependencies: [
      { name: 'demo', ecosystem: 'pypi', specifier: '==1.0', version: '1.0', pinned: true,
        manifest: 'requirements.txt', latest_version: '1.1', query: 'demo breaking changes 1.0 to 1.1' },
      { name: 'requests', ecosystem: 'pypi', specifier: '==2.31.0', version: '2.31.0', pinned: true,
        manifest: 'requirements.txt', latest_version: null, query: 'requests breaking changes since 2.31.0' },
    ],
  } }))
  await page.route('**/api/search', (route) => route.fulfill({ json: { results: [] } }))
  await page.goto('/#/upload')
  await page.getByRole('radio', { name: 'Iterative', exact: true }).click()
  await page.locator('input[type=file]').setInputFiles({ name: 'empty.zip', mimeType: 'application/zip', buffer: Buffer.from('fixture') })
  await page.getByRole('button', { name: 'Upload', exact: true }).click()
  await page.getByRole('button', { name: 'Extract', exact: true }).click()
  await page.getByRole('button', { name: 'Search', exact: true }).click()

  await page.locator('.queries summary').filter({ hasText: 'demo' }).click()
  await expect(page.getByText('No indexed documentation matched this query.')).toBeVisible()
  await page.locator('.queries summary').filter({ hasText: 'requests' }).click()
  await expect(page.getByText("BridgeWatch doesn't monitor requests yet, so there is no documentation to search.")).toBeVisible()
})
