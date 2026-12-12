import { useCallback, useEffect, useState } from 'react'
import { getJson, postJson } from './api'

// Connect a repository (install the BridgeWatch GitHub App) and see which
// repositories BridgeWatch watches: the monitor's subscribers.json and the
// issues its hosted analysis opened (the worker's reports.jsonl), served
// read-only by the RAG API. Installing is subscribing: the App's webhook adds
// each repository a few seconds after the owner clicks Install on GitHub.

type Report = {
  event_id: string
  change: string
  issue_url: string
  opened: boolean
  reported_at: string
}

type Subscription = {
  repository: string
  url: string
  integrations: string[]
  since: string | null
  notes: string | null
  // Exact pinned version per integration; releases at or below it aren't reported.
  versions: Record<string, string>
  reports: Report[]
}

// A package whose releases BridgeWatch reports (from the monitor's sources.json).
type SupportedPackage = {
  integration: string
  ecosystem: string
  name: string
  // The upstream GitHub repository whose releases are watched.
  repository: string
}

const ECOSYSTEM_LABELS: Record<string, string> = { pypi: 'Python (PyPI)', npm: 'JavaScript (npm)' }

type SubscriptionsResponse = {
  configured: boolean
  // Optional: an older API doesn't send it, and then the section is hidden.
  supported?: SupportedPackage[]
  // GitHub's install page for the App; null when the service has no App configured.
  install_url: string | null
  subscriptions: Subscription[]
}

// GitHub sends people back here after they install the App (the App's Setup
// URL), adding ?installation_id=…&setup_action=install. Depending on how the
// URL was entered the query lands before or inside the #fragment, so look in both.
function returnedFromInstall() {
  const inHash = window.location.hash.split('?')[1] ?? ''
  return [window.location.search, inHash].some((query) =>
    ['install', 'update'].includes(new URLSearchParams(query).get('setup_action') ?? ''),
  )
}

// The webhook needs a few seconds to read the new repositories' dependency
// files, so after an install the list is fetched again at these delays (ms).
const RELOAD_AFTER_INSTALL = [3000, 10000]

// The outcome of "Review now" for one repository, shown under its button.
type ReviewState = { busy: boolean; started?: boolean; message?: string }

// UTC, the monitor's time zone: a subscription "since" 2026-11-26T00:00:00Z
// would otherwise show as Nov 25 in the Americas.
function formatDate(value: string | null) {
  return value ? new Date(value).toLocaleDateString(undefined, { dateStyle: 'medium', timeZone: 'UTC' }) : '—'
}

export default function SubscriptionsPage() {
  const [data, setData] = useState<SubscriptionsResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [justInstalled] = useState(returnedFromInstall)
  const [reviews, setReviews] = useState<Record<string, ReviewState>>({})

  // "Review now": served by the webhook service (the only writer of the
  // subscriptions and the outbox), which re-reads the repository and starts
  // one agent run over every watched package it is behind on. It refuses
  // repeat requests for 30 minutes, since the page is public and runs cost money.
  const reviewNow = async (repository: string) => {
    setReviews((current) => ({ ...current, [repository]: { busy: true } }))
    try {
      const result = await postJson<{ started: boolean; message: string }>('/api/review', { repository })
      setReviews((current) => ({ ...current, [repository]: { busy: false, ...result } }))
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught)
      setReviews((current) => ({ ...current, [repository]: { busy: false, started: false, message } }))
    }
  }

  // State changes only after the request settles; the Refresh button sets
  // `loading` itself.
  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const next = await getJson<SubscriptionsResponse>('/api/subscriptions', signal)
      setData(next)
      setError(null)
    } catch (caught) {
      if (!signal?.aborted) setError(caught instanceof Error ? caught.message : String(caught))
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    // Scheduled rather than called inline, as SecurityPage does, so no state is
    // set synchronously within the effect.
    const initial = window.setTimeout(() => void load(controller.signal), 0)
    const later = justInstalled
      ? RELOAD_AFTER_INSTALL.map((delay) => window.setTimeout(() => void load(controller.signal), delay))
      : []
    if (justInstalled) {
      // Drop GitHub's query so a reload or a shared link doesn't show the banner again.
      window.history.replaceState(null, '', `${window.location.pathname}#/subscriptions`)
    }
    return () => {
      window.clearTimeout(initial)
      later.forEach((timer) => window.clearTimeout(timer))
      controller.abort()
    }
  }, [load, justInstalled])

  const refresh = () => {
    setLoading(true)
    void load()
  }

  return (
    <main className="app">
      <header>
        <h1>Subscriptions</h1>
        <p>Repositories BridgeWatch tells about upstream changes, and what it reported to them.</p>
      </header>

      {justInstalled && (
        <p className="notice" role="status">
          BridgeWatch was installed. It is reading your repositories' dependency files; they appear
          below in a few seconds. A repository that uses no package BridgeWatch monitors is not listed.
        </p>
      )}

      {data?.install_url && (
        <section className="card connect">
          <div>
            <h2>Connect a repository</h2>
            <p className="hint">
              Install the BridgeWatch GitHub App on the repositories you want watched. BridgeWatch
              reads their dependency files and, when an upstream release affects them, opens an issue
              from the BridgeWatch bot. You choose the repositories on GitHub and can
              remove access there at any time.
            </p>
          </div>
          <a className="button" href={data.install_url} target="_blank" rel="noreferrer">
            Install GitHub App
          </a>
        </section>
      )}

      {data?.supported && data.supported.length > 0 && (
        <section className="card supported">
          <h2>Supported packages</h2>
          <p className="hint">
            A connected repository is watched for every one of these it lists in its dependency files
            (requirements*.txt, pyproject.toml, package.json). Each links to the upstream releases
            BridgeWatch follows.
          </p>
          {Object.entries(
            data.supported.reduce<Record<string, SupportedPackage[]>>((groups, item) => {
              ;(groups[item.ecosystem] ??= []).push(item)
              return groups
            }, {}),
          ).map(([ecosystem, items]) => (
            <div key={ecosystem} className="supported-group">
              <h3>
                {ECOSYSTEM_LABELS[ecosystem] ?? ecosystem} <span className="hint">· {items.length}</span>
              </h3>
              <div>
                {items.map((item) => (
                  <a
                    key={`${item.ecosystem}:${item.name}`}
                    className="tag"
                    href={`https://github.com/${item.repository}/releases`}
                    target="_blank"
                    rel="noreferrer"
                    title={`Releases of ${item.repository}`}
                  >
                    {item.name}
                  </a>
                ))}
              </div>
            </div>
          ))}
        </section>
      )}

      <section className="card">
        <div className="card-head">
          <h2>Connected repositories</h2>
          <button className="secondary" type="button" onClick={refresh} disabled={loading}>
            {loading ? 'Loading…' : 'Refresh'}
          </button>
        </div>
        {data && !data.install_url && (
          <p className="hint">
            Add one with <code>bridgewatch-monitor subscribe owner/repo</code>, which reads the
            repository's dependency files and subscribes it to the integrations it uses.
          </p>
        )}

        {error && (
          <p className="error" role="alert">
            Subscriptions could not be loaded: {error}
          </p>
        )}
        {loading && !data && <p className="hint">Loading subscriptions…</p>}
        {data && !data.configured && (
          <p className="hint empty">
            No subscriber list is available to this service, so no repository is subscribed here.
          </p>
        )}
        {data?.configured && data.subscriptions.length === 0 && (
          <p className="hint empty">No repository is subscribed yet.</p>
        )}

        {data && data.subscriptions.length > 0 && (
          <div className="table-scroll">
            <table className="static subscriptions">
              <thead>
                <tr>
                  <th>Repository</th>
                  <th>Packages</th>
                  {/* Changes detected from this date on are reported; earlier ones aren't. */}
                  <th>Watching since</th>
                  <th>Latest reports</th>
                  {data.install_url && <th>Review</th>}
                </tr>
              </thead>
              <tbody>
                {data.subscriptions.map((subscription) => (
                  <tr key={subscription.repository}>
                    <td>
                      <a href={subscription.url} target="_blank" rel="noreferrer">
                        <code>{subscription.repository}</code>
                      </a>
                    </td>
                    <td>
                      {subscription.integrations.map((name) => (
                        <span
                          key={name}
                          className="tag"
                          title={subscription.versions?.[name] ? `Pinned at ${subscription.versions?.[name]}` : 'Not pinned'}
                        >
                          {name}
                          {subscription.versions?.[name] && ` ${subscription.versions?.[name]}`}
                        </span>
                      ))}
                    </td>
                    <td>{formatDate(subscription.since)}</td>
                    <td>
                      {subscription.reports.length === 0 ? (
                        <span className="hint">None yet</span>
                      ) : (
                        <ul className="reports">
                          {subscription.reports.map((report) => (
                            <li key={`${report.event_id}-${report.reported_at}`}>
                              <a href={report.issue_url} target="_blank" rel="noreferrer">
                                {report.change}
                              </a>{' '}
                              <span className="hint">{formatDate(report.reported_at)}</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </td>
                    {data.install_url && (
                      <td>
                        <button
                          className="secondary"
                          type="button"
                          disabled={reviews[subscription.repository]?.busy}
                          onClick={() => void reviewNow(subscription.repository)}
                          title="Review every watched package this repository is behind on, now"
                        >
                          {reviews[subscription.repository]?.busy ? 'Starting…' : 'Review now'}
                        </button>
                        {reviews[subscription.repository]?.message && (
                          <p
                            className={reviews[subscription.repository]?.started ? 'hint' : 'error'}
                            role="status"
                          >
                            {reviews[subscription.repository]?.message}
                          </p>
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </main>
  )
}
