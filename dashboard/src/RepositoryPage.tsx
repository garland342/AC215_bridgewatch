import { useCallback, useEffect, useRef, useState } from 'react'
import { getJson } from './api'
import type { SecurityReport } from './types/security'
import {
  PACKAGE_STATUS,
  RepositoryName,
  ReviewButton,
  type ReviewState,
  type ReviewSummary,
  StatusPill,
  formatDate,
  outcome,
  repositoryPath,
  reviewLink,
} from './reviews'

// One connected repository (GET /api/repositories/{owner}/{name}): each
// watched package with what it pins, the latest release and its status, then
// every review Bridgewatch made of it. Modeled on the Milestone 2 wireframe's
// "Repository" and "Upstream changes" screens (docs/archive/mockup).

type PackageRow = {
  integration: string
  ecosystem: string | null
  package: string
  upstream: string | null
  pinned: string | null
  // Not pinned in the repository: assumed to be the latest when it connected.
  assumed: boolean
  latest: string | null
  status: string
  review: { id: string; kind?: string; issue_url: string | null; reported_at: string; verdict?: string | null } | null
}

type RepositoryResponse = {
  repository: string
  url: string
  since: string | null
  app_connected: boolean
  review: ReviewState
  packages: PackageRow[]
  reviews: ReviewSummary[]
}

// While a review runs, fetch again this often so the page shows it finishing.
const REVIEW_POLL_MS = 15000

const ECOSYSTEMS: Record<string, string> = { pypi: 'PyPI', npm: 'npm' }

const SCAN_LABELS: Record<string, string> = {
  incomplete: 'Coverage incomplete',
  stale: 'Scan overdue',
  not_scanned: 'Awaiting scan',
  inactive: 'Inactive scan',
}

function SecuritySummary({ repository }: { repository: string }) {
  const [label, setLabel] = useState('Loading security findings…')
  useEffect(() => {
    const controller = new AbortController()
    const refresh = async () => {
      try {
        const response = await fetch(`/api/security/reports/${repositoryPath(repository)}`, {
          signal: controller.signal, cache: 'no-store',
        })
        if (response.status === 404) return setLabel('Awaiting security scan')
        if (!response.ok) throw new Error()
        const report: SecurityReport = await response.json()
        const scan = report.repositories[0]
        const count = scan.summary.findings
        const status = SCAN_LABELS[scan.status]
        setLabel(`${count} security finding${count === 1 ? '' : 's'}${status ? ` · ${status}` : ''}`)
      } catch {
        if (!controller.signal.aborted) setLabel('Security findings unavailable')
      }
    }
    void refresh()
    const timer = window.setInterval(refresh, 30000)
    return () => {
      controller.abort()
      window.clearInterval(timer)
    }
  }, [repository])
  return <a href={`#/security?repository=${encodeURIComponent(repository)}`}>{label}</a>
}

export default function RepositoryPage({ repository, showReviews }: { repository: string; showReviews: boolean }) {
  const [data, setData] = useState<RepositoryResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const reviewHeading = useRef<HTMLHeadingElement>(null)
  const loaded = data !== null

  useEffect(() => {
    if (loaded && showReviews) reviewHeading.current?.focus()
  }, [loaded, showReviews])

  const load = useCallback(
    async (signal?: AbortSignal) => {
      try {
        setData(await getJson<RepositoryResponse>(`/api/repositories/${repositoryPath(repository)}`, signal))
        setError(null)
      } catch (caught) {
        if (!signal?.aborted) setError(caught instanceof Error ? caught.message : String(caught))
      }
    },
    [repository],
  )

  useEffect(() => {
    const controller = new AbortController()
    const initial = window.setTimeout(() => void load(controller.signal), 0)
    return () => {
      window.clearTimeout(initial)
      controller.abort()
    }
  }, [load])

  const reviewing = data?.review.state === 'reviewing'
  useEffect(() => {
    if (!data || data.review.state === 'ready') return
    const timer = window.setInterval(() => void load(), REVIEW_POLL_MS)
    return () => window.clearInterval(timer)
  }, [data, load])

  const affected = data?.packages.filter((p) => p.status === 'affected').length ?? 0
  const behind = data?.packages.filter((p) => ['update_available', 'blocked'].includes(p.status)).length ?? 0
  const name = data?.repository ?? repository

  return (
    <main className="app repository-screen repository-detail">
      <nav className="repository-back" aria-label="Breadcrumb">
        <a href="#/repositories"><span aria-hidden="true">← </span>Repositories</a>
      </nav>
      <header className="page-head">
        <div>
          <h1 aria-label={name}><RepositoryName repository={name} /></h1>
          {data && (
            <div className="repository-detail-meta">
              {data.since && <span>Watching since <time dateTime={data.since}>{formatDate(data.since)}</time></span>}
              <SecuritySummary repository={data.repository} />
            </div>
          )}
        </div>
        {data && (
          <div className="repository-detail-actions">
            <a className="button secondary" href={data.url} target="_blank" rel="noreferrer">
              Open on GitHub ↗
            </a>
            {data.app_connected && <ReviewButton repository={data.repository} review={data.review} onChange={() => load()} />}
          </div>
        )}
      </header>

      {error && (
        <p className="error" role="alert">
          {error.includes('404') ? 'This repository is not connected to Bridgewatch.' : `Could not load: ${error}`}
        </p>
      )}
      {!data && !error && <p className="hint">Loading…</p>}

      {reviewing && (
        <p className="notice working" role="status">
          <span className="spinner" aria-hidden="true" />
          Bridgewatch is reviewing this repository. The result will appear in the review history.
        </p>
      )}

      {data && (
        <>
          <section className="card repository-panel">
            <div className="card-head">
              <div className="repository-panel-title">
                <h2>Packages</h2>
                <span className="section-count">{data.packages.length}</span>
              </div>
              {(affected > 0 || behind > 0) && (
                <div className="package-summary">
                  {affected > 0 && <StatusPill {...PACKAGE_STATUS.affected} label={`${affected} affected`} />}
                  {behind > 0 && <StatusPill {...PACKAGE_STATUS.update_available} label={`${behind} behind`} />}
                </div>
              )}
            </div>
            {data.packages.length === 0 ? <p className="repository-panel-empty">No watched packages yet.</p> : (
              <>
                <div className="table-scroll">
                  <table className="static repository-table packages">
                    <thead>
                      <tr>
                        <th>Package</th>
                        <th>Pinned</th>
                        <th>Latest</th>
                        <th>Status</th>
                        <th>Last review</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.packages.map((row) => (
                        <tr key={row.integration}>
                          <td>
                            <strong className="package-name">{row.package}</strong>
                            {row.ecosystem && <span className="package-ecosystem">{ECOSYSTEMS[row.ecosystem] ?? row.ecosystem}</span>}
                          </td>
                          <td className="mono" title={row.assumed ? 'Not pinned: assumed to be the latest when the repository connected' : undefined}>
                            {row.pinned ? `${row.assumed ? '~' : ''}${row.pinned}` : '—'}
                          </td>
                          <td className="mono">
                            {row.latest && row.upstream ? (
                              <a href={`https://github.com/${row.upstream}/releases`} target="_blank" rel="noreferrer">
                                {row.latest}
                              </a>
                            ) : (
                              (row.latest ?? '—')
                            )}
                          </td>
                          <td>
                            <StatusPill {...(PACKAGE_STATUS[row.status] ?? PACKAGE_STATUS.unknown)} />
                          </td>
                          <td>
                            {row.review ? (
                              <a href={reviewLink(data.repository, row.review.id)}>{formatDate(row.review.reported_at)}</a>
                            ) : (
                              '—'
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <details className="package-status-guide">
                  <summary>How package statuses work</summary>
                  <p>
                    If an upgrade breaks code, Bridgewatch proposes a fix in a pull request. If a review needs human input,
                    Bridgewatch opens an issue. Reviews that find no impact appear in Bridgewatch.
                  </p>
                </details>
              </>
            )}
          </section>

          <section className="card repository-panel">
            <div className="card-head">
              <div className="repository-panel-title">
                <h2 ref={reviewHeading} tabIndex={-1}>Reviews</h2>
                <span className="section-count">{data.reviews.length}</span>
              </div>
            </div>
            {data.reviews.length === 0 ? (
              <p className="repository-panel-empty">No reviews yet. New reviews will appear here.</p>
            ) : (
              <ul className="review-list">
                {data.reviews.map((review) => {
                  const result = outcome(review)
                  return (
                    <li key={review.id}>
                      <div>
                        {review.has_detail ? (
                          <a href={reviewLink(data.repository, review.id)}>{review.change}</a>
                        ) : (
                          <span>{review.change}</span>
                        )}
                        <div className="repository-review-meta">
                          <time dateTime={review.reported_at}>{formatDate(review.reported_at)}</time>
                          {review.issue_url ? (
                            <a href={review.issue_url} target="_blank" rel="noreferrer">
                              {review.kind === 'pull_request' ? 'Pull request' : 'Issue'} on GitHub ↗
                            </a>
                          ) : (
                            'Nothing posted on GitHub'
                          )}
                        </div>
                      </div>
                      <StatusPill {...result} />
                    </li>
                  )
                })}
              </ul>
            )}
          </section>
        </>
      )}
    </main>
  )
}
