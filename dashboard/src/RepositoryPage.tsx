import { useCallback, useEffect, useState } from 'react'
import { getJson } from './api'
import type { SecurityReport } from './types/security'
import {
  PACKAGE_STATUS,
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
        const status = scan.status === 'complete' ? '' : ` · ${scan.status.replace('_', ' ')}`
        setLabel(`${count} security finding${count === 1 ? '' : 's'}${status}`)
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

export default function RepositoryPage({ repository }: { repository: string }) {
  const [data, setData] = useState<RepositoryResponse | null>(null)
  const [error, setError] = useState<string | null>(null)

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

  return (
    <main className="app">
      <p className="breadcrumb">
        <a href="#/repositories">Repositories</a> / <code>{repository}</code>
      </p>
      <header className="page-head">
        <div>
          <h1>{data?.repository ?? repository}</h1>
          <p>
            {data && (
              <>
                {data.packages.length} watched {data.packages.length === 1 ? 'package' : 'packages'} · watching since{' '}
                {formatDate(data.since)} ·{' '}
                <a href={data.url} target="_blank" rel="noreferrer">
                  Open on GitHub
                </a>{' · '}
                <SecuritySummary repository={data.repository} />
              </>
            )}
          </p>
        </div>
        {data?.app_connected && <ReviewButton repository={data.repository} review={data.review} onChange={() => load()} />}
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
          Bridgewatch is reviewing this repository. This takes a few minutes; the result appears below and on GitHub.
        </p>
      )}

      {data && (
        <>
          <section className="card">
            <div className="card-head">
              <h2>Packages</h2>
              <p className="hint summary">
                {affected > 0 && <StatusPill {...PACKAGE_STATUS.affected} label={`${affected} affected`} />}
                {behind > 0 && <StatusPill {...PACKAGE_STATUS.update_available} label={`${behind} behind`} />}
              </p>
            </div>
            <div className="table-scroll">
              <table className="static packages">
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
                        <strong>{row.package}</strong>
                        {row.ecosystem && <span className="tag">{ECOSYSTEMS[row.ecosystem] ?? row.ecosystem}</span>}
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
                          <span className="hint">—</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="hint footnote">
              “Change affects you” means a review found code in this repository that the upgrade breaks; Bridgewatch then
              opens a pull request with the fix. Releases that break nothing are only recorded here: nothing is posted on
              GitHub. A review that can't decide opens an issue so someone takes a look.
            </p>
          </section>

          <section className="card">
            <h2>Reviews</h2>
            {data.reviews.length === 0 ? (
              <p className="hint empty">No reviews yet. Bridgewatch reviews a repository when a watched package releases.</p>
            ) : (
              <ul className="review-list">
                {data.reviews.map((review) => {
                  const result = outcome(review)
                  return (
                    <li key={review.id}>
                      <StatusPill {...result} />
                      <div>
                        {review.has_detail ? (
                          <a href={reviewLink(data.repository, review.id)}>{review.change}</a>
                        ) : (
                          <span>{review.change}</span>
                        )}
                        <span className="hint">
                          {' '}
                          · {formatDate(review.reported_at)} ·{' '}
                          {review.issue_url ? (
                            <a href={review.issue_url} target="_blank" rel="noreferrer">
                              {review.kind === 'pull_request' ? 'Pull request' : 'Issue'} on GitHub
                            </a>
                          ) : (
                            'Nothing posted on GitHub'
                          )}
                        </span>
                      </div>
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
