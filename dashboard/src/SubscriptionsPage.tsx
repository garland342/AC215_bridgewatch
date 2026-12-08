import { useCallback, useEffect, useState } from 'react'
import { getJson } from './api'

// Read-only view of which repositories BridgeWatch notifies about upstream
// changes (the monitor's subscribers.json) and the issues its hosted analysis
// opened (the worker's reports.jsonl), served by the RAG API.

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
  delivery: string
  since: string | null
  notes: string | null
  reports: Report[]
}

type SubscriptionsResponse = { configured: boolean; subscriptions: Subscription[] }

const DELIVERY = {
  hosted: 'BridgeWatch analyzes and opens an issue',
  dispatch: "The repository's workflow receives the change",
} as const

// UTC, the monitor's time zone: a subscription "since" 2026-11-26T00:00:00Z
// would otherwise show as Nov 25 in the Americas.
function formatDate(value: string | null) {
  return value ? new Date(value).toLocaleDateString(undefined, { dateStyle: 'medium', timeZone: 'UTC' }) : '—'
}

export default function SubscriptionsPage() {
  const [data, setData] = useState<SubscriptionsResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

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
    return () => {
      window.clearTimeout(initial)
      controller.abort()
    }
  }, [load])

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

      <section className="card">
        <div className="card-head">
          <h2>Subscribed repositories</h2>
          <button className="secondary" type="button" onClick={refresh} disabled={loading}>
            {loading ? 'Loading…' : 'Refresh'}
          </button>
        </div>
        <p className="hint">
          Add one with <code>bridgewatch-monitor subscribe owner/repo</code>, which reads the
          repository's dependency files and subscribes it to the integrations it uses.
        </p>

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
                  <th>Integrations</th>
                  <th>Delivery</th>
                  <th>Since</th>
                  <th>Latest reports</th>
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
                        <span key={name} className="tag">
                          {name}
                        </span>
                      ))}
                    </td>
                    <td title={DELIVERY[subscription.delivery as keyof typeof DELIVERY] ?? subscription.delivery}>
                      {subscription.delivery}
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
