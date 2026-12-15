import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import type { SecurityReport, SecurityRepositoryReport } from '../src/types/security'

function repository(
  id: string,
  now: string,
  status: SecurityRepositoryReport['status'],
): SecurityRepositoryReport {
  return {
    repo_id: id,
    checked_at: now,
    status,
    scan_complete: status === 'complete',
    errors: [],
    inventory: { package_versions: 20, lockfiles: 1 },
    summary: {
      findings: 0,
      finding_occurrences: 0,
      known_exploited: 0,
      by_priority: { emergency: 0, expedite: 0, investigate: 0, review: 0 },
      by_severity: { critical: 0, high: 0, medium: 0, low: 0, unknown: 0 },
    },
    findings: [],
  }
}

function fixture(): SecurityReport {
  const now = new Date().toISOString()
  const affected = repository('test-repo', now, 'incomplete')
  affected.inventory = {
    package_versions: 2,
    lockfiles: 0,
    manifests: 1,
    coverage: 'partial',
    issues: [
      { file: 'requirements.txt', reason: 'Transitive dependencies are not resolved.' },
      {
        file: 'requirements.txt',
        package: 'requests',
        requirement: '>=2',
        reason: 'No exact version is known.',
      },
    ],
  }
  affected.errors = [{ source: 'inventory', error: 'Partial dependency coverage' }]
  affected.summary.findings = 1
  affected.summary.finding_occurrences = 1
  affected.summary.by_priority.emergency = 1
  affected.summary.by_severity.critical = 1
  affected.findings = [
    {
      id: 'finding-one',
      advisory_id: 'GHSA-demo',
      aliases: ['GHSA-demo'],
      title: 'A synthetic certificate issue',
      package: {
        name: 'demo-package',
        ecosystem: 'PyPI',
        installed_version: '1.0',
        version_basis: 'declared',
      },
      severity: 'critical',
      priority: 'emergency',
      applicability: 'affected',
      known_exploited: false,
      locations: ['requirements.txt'],
      occurrence_count: 1,
      reported_fixed_versions: ['1.1'],
      action: {
        code: 'validate_patch',
        label: 'Test a reported fixed version',
        bypass_wait: true,
        validation_required: true,
        automatic_update: false,
      },
      sources: [{ id: 'osv', label: 'OSV', advisory_id: 'GHSA-demo', updated_at: now }],
      references: [
        'https://example.org/advisory',
        'javascript:alert(1)',
        'https://user:secret@example.org',
      ],
    },
  ]
  const missing = repository('missing-lock', now, 'incomplete')
  missing.inventory = { package_versions: 0, lockfiles: 0 }
  missing.errors = [{ source: 'inventory', error: 'No supported dependency files found.' }]
  const historical = structuredClone(affected)
  historical.repo_id = 'historical'
  historical.status = 'inactive'
  historical.summary.by_priority.emergency = 8
  return {
    schema_version: 1,
    checked_at: now,
    generated_at: now,
    scan_complete: false,
    status: 'incomplete',
    freshness: {
      age_seconds: 0,
      max_age_seconds: 900,
      expires_at: new Date(Date.now() + 900000).toISOString(),
    },
    errors: [],
    feeds: ['cve', 'osv', 'github', 'kev'].map((id) => ({
      id,
      label: id.toUpperCase(),
      status: 'ok',
      last_success_at: now,
      error: null,
    })),
    repositories: [affected, missing, historical],
  }
}

async function uploads(page: Page, fail = false) {
  await page.route('**/api/repos', (route) =>
    route.fulfill({
      status: fail ? 503 : 200,
      json: {
        repos: [
          { repo_id: 'test-repo', archive: 'payments-service.zip' },
          { repo_id: 'missing-lock', archive: 'no-dependencies.zip' },
          { repo_id: 'pending', archive: 'new-upload.zip' },
        ],
      },
    }),
  )
}

test('groups findings by repo, excludes history from totals, and exposes actionable evidence', async ({
  page,
}, testInfo) => {
  const crashes: string[] = []
  page.on('pageerror', (error) => crashes.push(error.message))
  await uploads(page)
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: fixture() }))
  await page.goto('/#/security')
  await expect(page.getByRole('heading', { name: 'Security findings', exact: true })).toBeVisible()
  await expect(page.locator('.emergency-stat > strong')).toHaveText('1')
  await expect(page.getByRole('heading', { name: 'payments-service.zip' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'historical', exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Show scan details for new-upload.zip' }).click()
  await expect(page.getByText('Waiting for the first security scan')).toBeVisible()
  await page.getByRole('button', { name: 'Show scan details for no-dependencies.zip' }).click()
  await expect(
    page.getByText('Coverage is incomplete or not current; this is not a clean security result.'),
  ).toBeVisible()
  const card = page.getByRole('article', { name: 'payments-service.zip security findings' })
  await expect(card.locator('.finding > summary')).toBeVisible()
  await page.getByRole('button', { name: /Emergency findings/ }).click()
  await expect(page.getByLabel('Filter', { exact: true })).toHaveValue('emergency')
  await expect(page.locator('.repository-security')).toHaveCount(1)
  await page.getByRole('button', { name: /Emergency findings/ }).click()
  await card.getByRole('button', { name: /Show scan details/ }).click()
  await card.locator('.coverage-details > summary').click()
  await expect(card.getByText('No exact version is known.')).toBeVisible()
  await card.locator('.finding > summary').click()
  await expect(card.getByText('Declared in a manifest')).toBeVisible()
  await expect(card.getByText(/Candidate validation is still required/)).toBeVisible()
  await expect(card.getByRole('link', { name: /https:\/\/example.org\/advisory/ })).toHaveAttribute(
    'rel',
    'noopener noreferrer',
  )
  await expect(card.locator('a[href^="javascript:"]')).toHaveCount(0)
  await expect(card.locator('a[href*="secret"]')).toHaveCount(0)
  await page.screenshot({ path: testInfo.outputPath('security-details.png'), fullPage: true })
  await page.getByLabel(/Show inactive scans/).check()
  await expect(page.getByRole('heading', { name: 'historical', exact: true })).toBeVisible()
  await expect(page.locator('.emergency-stat > strong')).toHaveText('1')
  await page.getByLabel(/Show inactive scans/).uncheck()
  await page.getByRole('searchbox').fill('demo-package')
  await expect(page.locator('.repository-security')).toHaveCount(1)
  await page.getByLabel('Filter', { exact: true }).selectOption('investigate')
  await expect(page.getByText('No matching repositories or findings')).toBeVisible()
  await page.getByRole('button', { name: 'Clear filters' }).click()
  await expect(page.locator('.repository-security')).toHaveCount(3)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
  await page.screenshot({ path: testInfo.outputPath('security-light.png'), fullPage: true })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.screenshot({ path: testInfo.outputPath('security-dark.png'), fullPage: true })
  expect(crashes).toEqual([])
})

test('expires saved scans even when refresh fails and retains the previous findings', async ({
  page,
}) => {
  const report = fixture()
  report.scan_complete = true
  report.status = 'complete'
  report.freshness.max_age_seconds = 10
  let fail = false
  await uploads(page)
  await page.route('**/api/security/reports', (route) =>
    route.fulfill(fail ? { status: 503, json: { detail: 'Unavailable' } } : { json: report }),
  )
  await page.clock.install()
  await page.goto('/#/security')
  await expect(page.getByText('Latest scan complete', { exact: true })).toBeVisible()
  fail = true
  await page.clock.fastForward(20000)
  await expect(page.getByText('Monitoring results are out of date')).toBeVisible()
  await page.getByRole('button', { name: 'Refresh reports' }).click()
  await expect(page.getByRole('alert')).toContainText('Showing the last received data')
  await expect(page.getByRole('heading', { name: 'payments-service.zip' })).toBeVisible()
})

test('reports remain available when repository-name lookup fails', async ({ page }) => {
  await uploads(page, true)
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: fixture() }))
  await page.goto('/#/security')
  await expect(page.getByRole('heading', { name: 'test-repo', exact: true })).toBeVisible()
  await expect(page.getByText(/Repository names could not be refreshed/)).toBeVisible()
})

test('handles loading, unavailable data, retry, and unscanned repositories', async ({ page }) => {
  await uploads(page)
  let release: () => void = () => {}
  const gate = new Promise<void>((resolve) => {
    release = resolve
  })
  let first = true
  await page.route('**/api/security/reports', async (route) => {
    if (first) {
      first = false
      await gate
      await route.fulfill({ status: 503, json: {} })
      return
    }
    const report = fixture()
    report.checked_at = null
    report.status = 'not_scanned'
    report.repositories = []
    report.feeds = []
    await route.fulfill({ json: report })
  })
  await page.goto('/#/security')
  await expect(page.getByRole('status')).toHaveText('Loading security reports…')
  release()
  await expect(page.getByRole('alert')).toContainText('Security reports could not be refreshed')
  await page.getByRole('button', { name: 'Refresh reports' }).click()
  await expect(page.getByText('Waiting for the first scan', { exact: true })).toBeVisible()
  await expect(page.locator('.emergency-stat > strong')).toHaveText('—')
  await expect(page.locator('.repository-security')).toHaveCount(3)
})

test('malformed reports display an error without crashing', async ({ page }) => {
  await uploads(page)
  const report = fixture()
  await page.route('**/api/security/reports', (route) =>
    route.fulfill({ json: { ...report, repositories: [null] } }),
  )
  await page.goto('/#/security')
  await expect(page.getByRole('alert')).toContainText('unsupported report')
  await expect(page.locator('.security-stats')).toHaveCount(0)
})

test('repository navigation and upload still work', async ({ page }) => {
  await page.route('**/api/health', (route) =>
    route.fulfill({ json: { status: 'ok', service: 'rag' } }),
  )
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: fixture() }))
  await page.route('**/api/repos', (route) =>
    route.fulfill({
      json:
        route.request().method() === 'POST'
          ? { repo_id: 'uploaded' }
          : { repos: [], container: 'test', storage_dir: '/data/repos' },
    }),
  )
  await page.route('**/api/repos/uploaded', (route) =>
    route.fulfill({
      json: {
        repo_id: 'uploaded',
        archive: 'test.zip',
        path: '/data/repos/uploaded',
        uploaded_at: new Date().toISOString(),
        file_count: 1,
        total_bytes: 10,
        container: 'test',
        files: [{ path: 'requirements.txt', size: 10 }],
        truncated: false,
      },
    }),
  )
  await page.goto('/#/upload')
  await page
    .locator('input[type=file]')
    .setInputFiles({
      name: 'test.zip',
      mimeType: 'application/zip',
      buffer: Buffer.from('fixture'),
    })
  await page.getByRole('button', { name: 'Upload', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'test.zip' })).toBeVisible()
  await page.getByRole('link', { name: 'Security findings', exact: true }).click()
  await expect(page).toHaveURL(/#\/security/)
  await page.goBack()
  await expect(page.getByRole('heading', { name: 'Upload', level: 1 })).toBeVisible()
})

test('GitHub findings follow the connected roster without using upload storage', async ({ page }) => {
  const report = fixture()
  const repo = 'team/payments'
  report.repositories[0].repo_id = repo
  report.github_repositories = [repo, 'team/pending']
  let uploadsRequested = false
  await page.route('**/api/repos', (route) => {
    uploadsRequested = true
    return route.abort()
  })
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: report }))
  await page.route('**/api/security/reports/team/payments', (route) => route.fulfill({
    json: { ...report, repositories: [report.repositories[0]] },
  }))
  await page.route('**/api/repositories/team/payments', (route) => route.fulfill({ json: {
    repository: repo, url: 'https://github.com/team/payments', since: report.checked_at,
    app_connected: true, review: { state: 'ready' }, packages: [], reviews: [],
  } }))
  await page.goto('/#/security')
  await expect(page.locator('.repository-security')).toHaveCount(2)
  await expect(page.getByRole('article', { name: 'team/pending security findings' })).toContainText('Awaiting scan')
  const card = page.getByRole('article', { name: 'team/payments security findings' })
  await expect(card).toContainText('demo-package')
  await expect(card.getByRole('link', { name: /Open on GitHub/ }))
    .toHaveAttribute('href', 'https://github.com/team/payments')
  await card.getByRole('link', { name: 'View in Bridgewatch' }).click()
  await page.getByRole('link', { name: /1 security finding/ }).click()
  await expect(page.getByRole('searchbox')).toHaveValue(repo)
  await expect(page.locator('.repository-security')).toHaveCount(1)
  expect(uploadsRequested).toBe(false)
})

test('shows aggregate version evidence and separates possible exposure from emergencies', async ({ page }) => {
  const report = fixture()
  const row = report.repositories[0]
  row.repo_id = 'team/service'
  report.github_repositories = [row.repo_id]
  report.repositories = [row]
  row.inventory.version_counts = { resolved: 4, declared: 2, sbom: 1, estimated: 2, unresolved: 1 }
  Object.assign(row.inventory, { github_sbom: 'unavailable' }) // Previous worker snapshot
  row.summary.by_priority.emergency = 0
  row.summary.by_priority.investigate = 1
  row.summary.potential = 1
  const finding = row.findings[0]
  finding.package.version_basis = 'range'
  finding.package.installed_version = '>=1,<3'
  finding.applicability = 'potential'
  finding.priority = 'investigate'
  finding.action.bypass_wait = false
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: report }))
  await page.goto('/#/security')
  await expect(page.locator('.finding > summary')).toBeHidden()
  await page.getByRole('button', { name: /Show scan details/ }).click()
  const coverage = page.getByRole('region', { name: 'Version evidence' })
  await expect(coverage).toContainText('7 of 10 identified versions recorded')
  await expect(coverage).toContainText('Unresolved 1')
  await expect(coverage).toContainText('Estimated 2')
  await expect(coverage).not.toContainText('GitHub SBOM')
  await expect(page.locator('.coverage-banner')).toHaveCount(0)
  await expect(page.locator('.emergency-stat > strong')).toHaveText('0')
  await expect(page.locator('.finding > summary')).toContainText('Potentially affected')
  await page.locator('.finding > summary').click()
  await expect(page.getByText(/Check the deployed version/)).toBeVisible()
  await expect(page.locator('[download]')).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

test('an App access failure only affects its own repository', async ({ page }) => {
  const report = fixture()
  const healthy = repository('team/healthy', report.checked_at!, 'complete')
  const blocked = repository('team/blocked', report.checked_at!, 'incomplete')
  blocked.inventory = {
    package_versions: 0, lockfiles: 0, coverage: 'partial',
    issues: [{ file: 'GitHub', reason: 'Check the Bridgewatch GitHub App settings.' }],
  }
  report.repositories = [healthy, blocked]
  report.github_repositories = [healthy.repo_id, blocked.repo_id]
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: report }))
  await page.goto('/#/security')
  const complete = page.getByRole('article', { name: 'team/healthy security findings' })
  await expect(complete).toContainText('Scan complete')
  await expect(complete).not.toContainText('overall monitoring')
  const failed = page.getByRole('article', { name: 'team/blocked security findings' })
  await failed.getByRole('button', { name: /Show scan details/ }).click()
  await expect(failed).toContainText('GitHub App settings')
  await expect(failed).not.toContainText('lockfile can help')
  await expect(failed).not.toContainText('No findings reported')
})

test('security remediation links stay scoped to the affected repository', async ({ page }) => {
  const report = fixture()
  const row = report.repositories[0]
  row.repo_id = 'team/payments'
  report.github_repositories = [row.repo_id]
  report.repositories = [row]
  row.findings[0].remediation = { status: 'pr', target: '2.4.1', url: 'https://github.com/team/payments/pull/7' }
  row.resolved_remediations = [{ package: 'requests', target: '2.33.0', advisories: ['CVE-2026-1234'],
    url: 'https://github.com/other/repo/pull/8' }]
  await page.route('**/api/security/reports', (route) => route.fulfill({ json: report }))
  await page.goto('/#/security')
  await expect(page.locator('.finding > summary')).toContainText('PR available')
  await page.locator('.finding > summary').click()
  await expect(page.getByRole('link', { name: /View PR #7/ })).toHaveAttribute('href', row.findings[0].remediation.url!)
  await page.getByRole('button', { name: /Show scan details/ }).click()
  await expect(page.getByText(/Resolved · requests/)).toBeVisible()
  await expect(page.locator('a[href*="other/repo"]')).toHaveCount(0)
})
