import { useCallback, useEffect, useRef, useState } from 'react'
import type {
  ScanStatus,
  SecurityFinding,
  SecurityPriority,
  SecurityReport,
  SecurityRepositoryReport,
} from './types/security'
import './security.css'

type UploadedRepo = { repo_id: string; archive: string | null }
type RepoView = { id: string; name: string; report?: SecurityRepositoryReport }
type Coverage = ScanStatus | 'inactive'
const priorities: SecurityPriority[] = ['emergency', 'expedite', 'investigate', 'review']
const priorityLabels: Record<SecurityPriority, string> = {
  emergency: 'Emergency',
  expedite: 'Expedite',
  investigate: 'Investigate',
  review: 'Review',
}
const coverageLabels: Record<Coverage, string> = {
  complete: 'Scan complete',
  incomplete: 'Coverage incomplete',
  stale: 'Scan overdue',
  not_scanned: 'Awaiting scan',
  inactive: 'Inactive scan',
}

function Icon({ name }: { name: 'shield' | 'refresh' | 'folder' | 'arrow' | 'search' }) {
  const paths = {
    shield: 'M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6l-8-3Zm-3 9 2 2 4-4',
    refresh: 'M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-1l2 3M4 15l2 3a7 7 0 0 0 12-1',
    folder: 'M3 7V5h6l2 2h10v13H3V7Z',
    arrow: 'm9 5 7 7-7 7',
    search: 'M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0Z',
  }
  return (
    <svg
      className="icon"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  )
}

function timeAgo(value: string | null | undefined, now: number) {
  if (!value || !Number.isFinite(Date.parse(value))) return 'Not yet scanned'
  const seconds = Math.max(0, Math.floor((now - Date.parse(value)) / 1000))
  if (seconds < 60) return 'Just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`
  return `${Math.floor(seconds / 86400)}d ago`
}

function Timestamp({ value, now }: { value?: string | null; now: number }) {
  return value ? (
    <time dateTime={value} title={new Date(value).toLocaleString()}>
      {timeAgo(value, now)}
    </time>
  ) : (
    <>Not yet scanned</>
  )
}

function effectiveStatus(report: SecurityReport, now: number): ScanStatus {
  if (!report.checked_at) return 'not_scanned'
  const age = now - Date.parse(report.checked_at)
  // Freshness must expire even if later refresh requests fail.
  if (!Number.isFinite(age) || age < 0 || age > report.freshness.max_age_seconds * 1000)
    return 'stale'
  return report.scan_complete ? 'complete' : 'incomplete'
}

function repoStatus(
  repo: SecurityRepositoryReport | undefined,
  report: SecurityReport,
  now: number,
): Coverage {
  if (!repo) return 'not_scanned'
  if (repo.status === 'inactive') return 'inactive'
  if (!repo.checked_at) return 'not_scanned'
  const age = now - Date.parse(repo.checked_at)
  if (
    !Number.isFinite(age) ||
    age < 0 ||
    age > report.freshness.max_age_seconds * 1000 ||
    effectiveStatus(report, now) === 'stale'
  )
    return 'stale'
  return !repo.scan_complete || !report.scan_complete ? 'incomplete' : 'complete'
}

async function getJson(url: string, signal: AbortSignal): Promise<unknown> {
  const response = await fetch(url, { signal, cache: 'no-store' })
  if (!response.ok) throw new Error(`Request failed (${response.status}).`)
  return response.json()
}

function isReport(value: unknown): value is SecurityReport {
  const text = (v: unknown): v is string => typeof v === 'string'
  const date = (v: unknown) => v === null || (text(v) && Number.isFinite(Date.parse(v)))
  const count = (v: unknown) => typeof v === 'number' && Number.isFinite(v) && v >= 0
  const texts = (v: unknown) => Array.isArray(v) && v.every(text)
  const errors = (v: SecurityReport['errors']) =>
    Array.isArray(v) && v.every((e) => e && text(e.source) && text(e.error))
  // Stored reports can outlive a worker version. Reject malformed payloads
  // as unavailable rather than rendering misleading zero counts or crashing.
  try {
    if (!value || typeof value !== 'object') return false
    const report = value as SecurityReport
    return (
      report.schema_version === 1 &&
      typeof report.scan_complete === 'boolean' &&
      date(report.checked_at) &&
      Array.isArray(report.feeds) &&
      errors(report.errors) &&
      Array.isArray(report.repositories) &&
      count(report.freshness?.max_age_seconds) &&
      report.freshness.max_age_seconds > 0 &&
      report.feeds.every(
        (f) =>
          f &&
          text(f.id) &&
          text(f.label) &&
          ['ok', 'error', 'pending'].includes(f.status) &&
          date(f.last_success_at) &&
          (f.error === null || text(f.error)),
      ) &&
      report.repositories.every(
        (repo) =>
          repo &&
          text(repo.repo_id) &&
          errors(repo.errors) &&
          date(repo.checked_at) &&
          typeof repo.scan_complete === 'boolean' &&
          Object.hasOwn(coverageLabels, repo.status) &&
          Array.isArray(repo.findings) &&
          count(repo.inventory?.package_versions) &&
          count(repo.inventory?.lockfiles) &&
          count(repo.summary?.findings) &&
          priorities.every((p) => count(repo.summary?.by_priority?.[p])) &&
          (repo.inventory.issues === undefined ||
            (Array.isArray(repo.inventory.issues) &&
              repo.inventory.issues.every(
                (i) =>
                  i &&
                  text(i.file) &&
                  text(i.reason) &&
                  (i.package === undefined || text(i.package)) &&
                  (i.requirement === undefined || text(i.requirement)),
              ))) &&
          repo.findings.every(
            (f) =>
              f &&
              text(f.id) &&
              text(f.title) &&
              text(f.advisory_id) &&
              text(f.package?.name) &&
              text(f.package?.installed_version) &&
              text(f.package?.ecosystem) &&
              priorities.includes(f.priority) &&
              ['critical', 'high', 'medium', 'low', 'unknown'].includes(f.severity) &&
              ['affected', 'needs_review'].includes(f.applicability) &&
              typeof f.known_exploited === 'boolean' &&
              text(f.action?.label) &&
              typeof f.action?.bypass_wait === 'boolean' &&
              texts(f.locations) &&
              texts(f.aliases) &&
              texts(f.references) &&
              texts(f.reported_fixed_versions) &&
              Array.isArray(f.sources) &&
              f.sources.every(
                (s) =>
                  s && text(s.id) && text(s.label) && text(s.advisory_id) && date(s.updated_at),
              ),
          ),
      )
    )
  } catch {
    return false
  }
}

function safeReference(value: string) {
  try {
    const url = new URL(value)
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password
      ? url.href
      : null
  } catch {
    return null
  }
}

function Finding({ finding, now }: { finding: SecurityFinding; now: number }) {
  const refs = finding.references.map(safeReference).filter((url): url is string => Boolean(url))
  return (
    <details className={`finding finding-${finding.priority}`}>
      <summary>
        <span className={`badge priority-${finding.priority}`}>
          {priorityLabels[finding.priority]}
        </span>
        <span className="finding-package">
          <strong>{finding.package.name}</strong>
          <span>
            {finding.package.installed_version}{' '}
            <span className="text-muted">· {finding.package.ecosystem}</span>
          </span>
        </span>
        <span className="finding-advisory">
          <span>{finding.advisory_id}</span>
          <span className="text-muted">
            {finding.applicability === 'needs_review'
              ? 'Applicability needs review'
              : `${finding.severity} severity`}
          </span>
        </span>
        <span className="finding-toggle">
          <span>Details</span>
          <Icon name="arrow" />
        </span>
      </summary>
      <div className="finding-body">
        <h3>{finding.title}</h3>
        <dl className="finding-facts">
          <div>
            <dt>Version evidence</dt>
            <dd>
              {finding.package.ecosystem === 'API'
                ? 'Configured API version'
                : finding.package.version_basis === 'declared'
                  ? 'Declared in a manifest'
                  : 'Recorded in a lockfile'}
            </dd>
          </div>
          <div>
            <dt>Applicability</dt>
            <dd>
              {finding.applicability === 'affected'
                ? 'Version matches the advisory'
                : 'Not yet confirmed'}
            </dd>
          </div>
          <div>
            <dt>Severity</dt>
            <dd className="capitalize">{finding.severity}</dd>
          </div>
          <div>
            <dt>Known exploitation</dt>
            <dd>{finding.known_exploited ? 'Listed in CISA KEV' : 'No matching KEV evidence'}</dd>
          </div>
        </dl>
        {finding.package.version_basis === 'declared' && (
          <p className="finding-note">
            A manifest pin does not confirm what is installed or cover all transitive dependencies.
          </p>
        )}
        <div className="next-action">
          <span className="eyebrow">Next step</span>
          <strong>{finding.action.label}</strong>
          <p>
            {finding.action.bypass_wait
              ? 'Emergency priority can bypass the waiting period. Candidate validation is still required.'
              : 'Review the evidence and validate any candidate update before rollout.'}{' '}
            No update has been applied automatically.
          </p>
          <p>
            <b>Reported fixed versions:</b>{' '}
            {finding.reported_fixed_versions.join(', ') || 'None reported'}.{' '}
            {finding.reported_fixed_versions.length > 0 &&
              'These are candidates to test, not approved upgrades.'}
          </p>
        </div>
        <div className="finding-evidence">
          <div>
            <h4>Dependency files</h4>
            <ul className="file-locations">
              {finding.locations.map((path) => (
                <li key={path}>
                  <code>{path}</code>
                </li>
              ))}
            </ul>
          </div>
          <div>
            <h4>Evidence sources</h4>
            <ul className="source-list">
              {finding.sources.map((source, i) => (
                <li key={`${source.id}-${source.advisory_id}-${i}`}>
                  <strong>{source.label}</strong> <span>{source.advisory_id}</span>
                  <span className="text-muted">
                    Updated <Timestamp value={source.updated_at} now={now} />
                  </span>
                </li>
              ))}
            </ul>
          </div>
        </div>
        {refs.length > 0 && (
          <div className="reference-links">
            <h4>Advisory references</h4>
            <ul>
              {refs.map((url, i) => (
                <li key={`${url}-${i}`}>
                  <a href={url} target="_blank" rel="noopener noreferrer">
                    {url}
                    <span className="sr-only"> (opens in a new tab)</span>
                  </a>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </details>
  )
}

function RepositoryCard({
  view,
  report,
  now,
  findings,
  filtered,
}: {
  view: RepoView
  report: SecurityReport
  now: number
  findings: SecurityFinding[]
  filtered: boolean
}) {
  const repo = view.report
  const status = repoStatus(repo, report, now)
  const issues = repo?.inventory.issues ?? []
  const count = repo?.summary.findings ?? 0
  return (
    <article
      className={`repository-security ${status === 'inactive' ? 'repository-inactive' : ''}`}
      aria-label={`${view.name} security findings`}
    >
      <header className="repository-heading">
        <div className="repository-title">
          <span className="folder-icon">
            <Icon name="folder" />
          </span>
          <div>
            <h2>{view.name}</h2>
            <p className="repo-identity" title={view.id}>
              {view.id === view.name
                ? 'Manually registered repository'
                : `Repository ${view.id.slice(0, 12)}`}
            </p>
          </div>
        </div>
        <span className={`badge coverage-${status}`}>{coverageLabels[status]}</span>
      </header>
      <div className="repository-meta">
        <span>
          <b>{repo ? count : '—'}</b> {count === 1 ? 'finding' : 'findings'}
        </span>
        <span>
          <b>{repo?.inventory.package_versions ?? '—'}</b> package versions
        </span>
        {repo && (
          <span>
            {repo.inventory.lockfiles} {repo.inventory.lockfiles === 1 ? 'lockfile' : 'lockfiles'}
            {repo.inventory.manifests
              ? ` · ${repo.inventory.manifests} manifest${repo.inventory.manifests === 1 ? '' : 's'}`
              : ''}
          </span>
        )}
        <span className="scan-time">
          Last scan: <Timestamp value={repo?.checked_at} now={now} />
        </span>
      </div>
      {status === 'inactive' && (
        <p className="repo-notice">
          Historical findings. This repository was not included in the latest worker run and is
          excluded from the totals above.
        </p>
      )}
      {status === 'stale' && (
        <p className="repo-notice">
          This scan is overdue. The saved findings below do not establish current coverage.
        </p>
      )}
      {status === 'incomplete' && repo?.scan_complete && (
        <p className="repo-notice">
          This repository’s individual scan completed, but overall monitoring coverage is
          incomplete.
        </p>
      )}
      {repo?.inventory.coverage === 'partial' && (
        <p className="repo-notice">
          Partial inventory: resolved versions or dependency coverage are missing. Any available
          pins were checked.
        </p>
      )}
      {repo && (repo.errors.length > 0 || issues.length > 0) && (
        <details className="coverage-details">
          <summary>
            Why coverage is incomplete{' '}
            <span>
              {issues.length || repo.errors.length}{' '}
              {issues.length === 1 || (!issues.length && repo.errors.length === 1)
                ? 'issue'
                : 'issues'}
            </span>
          </summary>
          <ul>
            {repo.errors
              .filter((error) => error.source !== 'inventory' || !issues.length)
              .map((error, i) => (
                <li key={`error-${i}`}>
                  <strong>{error.source}</strong>
                  <p>{error.error}</p>
                </li>
              ))}
            {issues.map((issue, i) => (
              <li key={`issue-${i}`}>
                <strong>{issue.package ?? issue.file}</strong>
                {issue.package && (
                  <span>
                    {' '}
                    {issue.requirement} · {issue.file}
                  </span>
                )}
                <p>{issue.reason}</p>
              </li>
            ))}
          </ul>
        </details>
      )}
      {findings.length > 0 ? (
        <div className="finding-list">
          {filtered && (
            <p className="filter-count">
              Showing {findings.length} of {count} findings
            </p>
          )}
          {findings.map((finding) => (
            <Finding key={finding.id} finding={finding} now={now} />
          ))}
        </div>
      ) : (
        <div className="repo-empty">
          {!repo ? (
            <>
              <strong>Waiting for the first security scan</strong>
              <p>The worker will discover this upload on a scheduled scan.</p>
            </>
          ) : filtered && count > 0 ? (
            <p>No findings match these filters.</p>
          ) : status === 'complete' ? (
            <>
              <strong>No findings reported</strong>
              <p>The latest scan completed without reported findings.</p>
            </>
          ) : (
            <>
              <strong>No findings available</strong>
              <p>
                {status === 'inactive'
                  ? 'This is a historical scan.'
                  : 'Coverage is incomplete or not current; this is not a clean security result.'}
              </p>
            </>
          )}
        </div>
      )}
    </article>
  )
}

export default function SecurityPage() {
  const [report, setReport] = useState<SecurityReport | null>(null)
  const [uploads, setUploads] = useState<UploadedRepo[]>([])
  const [error, setError] = useState<string | null>(null)
  const [namesError, setNamesError] = useState(false)
  const [refreshing, setRefreshing] = useState(true)
  const [receivedAt, setReceivedAt] = useState<number | null>(null)
  const [now, setNow] = useState(Date.now)
  const [query, setQuery] = useState('')
  const [priority, setPriority] = useState<SecurityPriority | 'all'>('all')
  const [includeInactive, setIncludeInactive] = useState(false)
  const request = useRef<AbortController | null>(null)

  const refresh = useCallback(async () => {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)])
    setRefreshing(true)
    const [reports, repositories] = await Promise.allSettled([
      getJson('/api/security/reports', signal),
      getJson('/api/repos', signal),
    ])
    if (controller.signal.aborted) return
    if (reports.status === 'fulfilled' && isReport(reports.value)) {
      setReport(reports.value)
      setError(null)
      setReceivedAt(Date.now())
    } else {
      setError(
        reports.status === 'rejected' && reports.reason instanceof Error
          ? reports.reason.message
          : 'The server returned an unsupported report.',
      )
    }
    const listing =
      repositories.status === 'fulfilled'
        ? (repositories.value as { repos?: UploadedRepo[] })
        : null
    if (
      Array.isArray(listing?.repos) &&
      listing.repos.every(
        (repo) =>
          repo &&
          typeof repo.repo_id === 'string' &&
          (repo.archive === null || typeof repo.archive === 'string'),
      )
    ) {
      setUploads(listing.repos)
      setNamesError(false)
    } else setNamesError(true)
    setNow(Date.now())
    setRefreshing(false)
  }, [])

  useEffect(() => {
    const initial = window.setTimeout(() => {
      void refresh()
    }, 0)
    const poll = window.setInterval(() => {
      void refresh()
    }, 30000)
    const clock = window.setInterval(() => setNow(Date.now()), 15000)
    return () => {
      window.clearTimeout(initial)
      window.clearInterval(poll)
      window.clearInterval(clock)
      request.current?.abort()
    }
  }, [refresh])

  const status = report ? effectiveStatus(report, now) : null
  const names = new Map(uploads.map((repo) => [repo.repo_id, repo.archive]))
  const views: RepoView[] =
    report?.repositories.map((repo) => ({
      id: repo.repo_id,
      name: names.get(repo.repo_id) || repo.repo_id,
      report: repo,
    })) ?? []
  for (const repo of uploads)
    if (!views.some((view) => view.id === repo.repo_id))
      views.push({ id: repo.repo_id, name: repo.archive || repo.repo_id })
  const active = views.filter((view) => view.report?.status !== 'inactive')
  const inactiveCount = views.length - active.length
  const counts = Object.fromEntries(
    priorities.map((p) => [
      p,
      active.reduce((sum, view) => sum + (view.report?.summary.by_priority[p] ?? 0), 0),
    ]),
  ) as Record<SecurityPriority, number>
  const gaps = report
    ? active.filter((view) => repoStatus(view.report, report, now) !== 'complete').length
    : 0
  const search = query.trim().toLowerCase()
  const filtered = search !== '' || priority !== 'all'
  const visible = views
    .filter((view) => includeInactive || view.report?.status !== 'inactive')
    .map((view) => {
      const repoMatch = `${view.name} ${view.id}`.toLowerCase().includes(search)
      const findings = (view.report?.findings ?? [])
        .filter(
          (f) =>
            (priority === 'all' || f.priority === priority) &&
            (repoMatch ||
              `${f.package.name} ${f.advisory_id} ${f.title} ${f.aliases?.join(' ')}`
                .toLowerCase()
                .includes(search)),
        )
        .sort((a, b) => priorities.indexOf(a.priority) - priorities.indexOf(b.priority))
      return {
        view,
        findings,
        show: !filtered || findings.length > 0 || (priority === 'all' && repoMatch),
      }
    })
    .filter((item) => item.show)
    .sort(
      (a, b) =>
        Number(a.view.report?.status === 'inactive') -
          Number(b.view.report?.status === 'inactive') ||
        (b.view.report?.summary.by_priority.emergency ?? 0) -
          (a.view.report?.summary.by_priority.emergency ?? 0) ||
        (b.view.report?.summary.by_priority.expedite ?? 0) -
          (a.view.report?.summary.by_priority.expedite ?? 0) ||
        a.view.name.localeCompare(b.view.name),
    )

  return (
    <main className="app security-page">
      <header className="security-heading">
        <div>
          <p className="eyebrow">Dependency monitoring</p>
          <h1>Security findings</h1>
          <p>Know what needs attention, repository by repository.</p>
        </div>
        <button
          className="secondary refresh-button"
          type="button"
          onClick={() => void refresh()}
          disabled={refreshing}
        >
          <Icon name="refresh" />
          {refreshing ? 'Refreshing…' : 'Refresh reports'}
        </button>
      </header>
      <div className="refresh-meta">
        <span>Reports refresh every 30 seconds. Refreshing does not start a scan.</span>
        {receivedAt && (
          <span>
            Last received <Timestamp value={new Date(receivedAt).toISOString()} now={now} />
          </span>
        )}
      </div>
      {error && (
        <div className="fetch-error" role="alert">
          <strong>Security reports could not be refreshed.</strong>
          <p>
            {error}{' '}
            {report
              ? 'Showing the last received data. Check its scan time before acting.'
              : 'Try Refresh reports to reconnect. Findings are unavailable until the report loads.'}
          </p>
        </div>
      )}
      {namesError && (
        <p className="names-warning">
          Repository names could not be refreshed. Saved scan IDs are still shown; uploads awaiting
          a scan may be missing.
        </p>
      )}
      {!report && !error && (
        <div className="security-loading" role="status">
          <Icon name="shield" />
          <p>Loading security reports…</p>
        </div>
      )}
      {report && (
        <>
          <section className={`coverage-banner banner-${status}`} aria-label="Monitoring coverage">
            <Icon name="shield" />
            <div>
              <strong>
                {status === 'complete'
                  ? 'Latest scan complete'
                  : status === 'incomplete'
                    ? 'Coverage needs attention'
                    : status === 'stale'
                      ? 'Monitoring results are out of date'
                      : 'Waiting for the first scan'}
              </strong>
              <p>
                {status === 'complete'
                  ? 'The configured checks completed. Review any findings below before updating dependencies.'
                  : status === 'incomplete'
                    ? 'Some dependencies or sources could not be fully checked. Available findings still need attention.'
                    : status === 'stale'
                      ? 'The last scan is outside the freshness window. Saved findings are shown for reference.'
                      : 'Uploaded repositories will appear as the security worker discovers them.'}
              </p>
            </div>
            <span className="banner-time">
              Last scan
              <br />
              <Timestamp value={report.checked_at} now={now} />
            </span>
          </section>
          {report.errors.length > 0 && (
            <ul className="worker-errors">
              {report.errors.map((e, i) => (
                <li key={i}>
                  <strong>{e.source}:</strong> {e.error}
                </li>
              ))}
            </ul>
          )}
          <section className="security-stats" aria-label="Active repository summary">
            <div className="stat emergency-stat">
              <span>Emergency findings</span>
              <strong>{active.some((view) => view.report) ? counts.emergency : '—'}</strong>
              <small>Prioritize candidate validation</small>
            </div>
            <div className="stat">
              <span>Expedited findings</span>
              <strong>{active.some((view) => view.report) ? counts.expedite : '—'}</strong>
              <small>Review high-priority risks</small>
            </div>
            <div className="stat">
              <span>Needs investigation</span>
              <strong>{active.some((view) => view.report) ? counts.investigate : '—'}</strong>
              <small>Confirm whether versions are affected</small>
            </div>
            <div className="stat">
              <span>Coverage gaps</span>
              <strong>
                {gaps}
                <span className="stat-denominator"> / {active.length}</span>
              </strong>
              <small>Active repositories needing a current, complete scan</small>
            </div>
          </section>
          <p className="summary-note">
            Totals use the latest saved scans of active repositories. The same advisory may appear
            in more than one repository.
          </p>
          {report.feeds.length > 0 && (
            <section className="feed-section" aria-label="Advisory source status">
              <h2>Advisory sources</h2>
              <div className="feed-grid">
                {report.feeds.map((feed) => (
                  <div className={`feed feed-${feed.status}`} key={feed.id}>
                    <div>
                      <span className={`source-dot source-${feed.status}`} aria-hidden="true" />
                      <strong>{feed.label}</strong>
                    </div>
                    <span>
                      {feed.status === 'ok'
                        ? 'Last check passed'
                        : feed.status === 'error'
                          ? 'Last check failed'
                          : 'Awaiting check'}
                    </span>
                    <small>
                      Last success: <Timestamp value={feed.last_success_at} now={now} />
                    </small>
                    {feed.error && (
                      <details>
                        <summary>Source error</summary>
                        <p>{feed.error}</p>
                      </details>
                    )}
                  </div>
                ))}
              </div>
            </section>
          )}
          <section className="repo-section" aria-label="Findings by repository">
            <div className="section-heading">
              <h2>
                Repositories <span className="section-count">{active.length}</span>
              </h2>
              <span>Updates require validation</span>
            </div>
            <div className="security-filters">
              <label className="search-field">
                <span className="sr-only">Search repositories, packages, or advisories</span>
                <Icon name="search" />
                <input
                  type="search"
                  placeholder="Search repositories, packages, advisories…"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </label>
              <div className="priority-filter">
                <label htmlFor="security-priority">Priority</label>
                <select
                  id="security-priority"
                  value={priority}
                  onChange={(e) => setPriority(e.target.value as SecurityPriority | 'all')}
                >
                  <option value="all">All priorities</option>
                  {priorities.map((p) => (
                    <option key={p} value={p}>
                      {priorityLabels[p]}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            {inactiveCount > 0 && (
              <label className="inactive-toggle">
                <input
                  type="checkbox"
                  checked={includeInactive}
                  onChange={(e) => setIncludeInactive(e.target.checked)}
                />
                Show inactive scans ({inactiveCount}){' '}
                <span>Historical results, excluded from totals</span>
              </label>
            )}
            {visible.map(({ view, findings }) => (
              <RepositoryCard
                key={view.id}
                view={view}
                report={report}
                now={now}
                findings={findings}
                filtered={filtered}
              />
            ))}
            {visible.length === 0 && (
              <div className="empty-security">
                <Icon name="folder" />
                <h3>
                  {filtered ? 'No matching repositories or findings' : 'No active repositories yet'}
                </h3>
                <p>
                  {filtered
                    ? 'Try a different search or priority.'
                    : inactiveCount
                      ? 'Show inactive scans above to review historical results, or upload a repository to start monitoring.'
                      : 'Upload a repository to get started. Results will appear after its first scan.'}
                </p>
                {filtered ? (
                  <button
                    className="secondary"
                    onClick={() => {
                      setQuery('')
                      setPriority('all')
                    }}
                  >
                    Clear filters
                  </button>
                ) : (
                  <a href="#/repositories">Go to repositories →</a>
                )}
              </div>
            )}
          </section>
        </>
      )}
    </main>
  )
}
