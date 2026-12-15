import { useEffect, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { getJson } from './api'
import { type ReviewSummary, StatusPill, formatDate, outcome, repositoryLink, repositoryPath } from './reviews'

// One review in full (GET /api/repositories/{owner}/{name}/reviews/{id}):
// the agent's report (why it decided what it did, with its evidence) and the
// proposed fix as a diff per file. Modeled on the wireframe's "Change detail"
// and "Outcome" screens (docs/archive/mockup).

type ReviewDetail = ReviewSummary & {
  report: string | null
  diff: { path: string; patch: string }[]
  commit: string | null
  tool_calls: Record<string, number>
}

// Colors each line of a unified diff: additions, removals, hunk headers.
function Diff({ patch, path }: { patch: string; path: string }) {
  return (
    <pre className="diff" tabIndex={0} aria-label={`Diff for ${path}`}>
      {patch.split('\n').map((line, index) => {
        const kind = line.startsWith('+++') || line.startsWith('---') ? 'meta'
          : line.startsWith('@@') ? 'hunk'
          : line.startsWith('+') ? 'add'
          : line.startsWith('-') ? 'del'
          : ''
        return (
          <span key={index} className={kind}>
            {line}
            {'\n'}
          </span>
        )
      })}
    </pre>
  )
}

export default function ReviewPage({ repository, id }: { repository: string; id: string }) {
  const [data, setData] = useState<ReviewDetail | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    getJson<ReviewDetail>(`/api/repositories/${repositoryPath(repository)}/reviews/${encodeURIComponent(id)}`, controller.signal)
      .then((next) => {
        setData(next)
        setError(null)
      })
      .catch((caught) => {
        if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : String(caught))
      })
    return () => controller.abort()
  }, [repository, id])

  const result = data ? outcome(data) : null
  const tools = data ? Object.entries(data.tool_calls).sort(([a], [b]) => a.localeCompare(b)) : []

  return (
    <main className="app repository-screen review-page">
      <nav className="repository-back review-breadcrumb" aria-label="Breadcrumb">
        <a href="#/repositories">Repositories</a>
        <span aria-hidden="true">/</span>
        <a href={repositoryLink(repository)}>{repository}</a>
      </nav>

      {error && (
        <p className="error" role="alert">
          {error.includes('404') ? 'This review was not found.' : `Could not load: ${error}`}
        </p>
      )}
      {!data && !error && <p className="hint">Loading…</p>}

      {data && result && (
        <>
          <header className="page-head">
            <div>
              <h1>{data.change}</h1>
              <div className="repository-detail-meta">
                <StatusPill {...result} />
                <span>Reviewed <time dateTime={data.reported_at}>{formatDate(data.reported_at)}</time></span>
                {data.commit && (
                  <span>Commit <code title={data.commit}>{data.commit.slice(0, 7)}</code></span>
                )}
              </div>
            </div>
            {data.issue_url && (
              <a className="button action-primary" href={data.issue_url} target="_blank" rel="noreferrer">
                {data.kind === 'pull_request' ? 'View pull request on GitHub ↗' : 'View issue on GitHub ↗'}
              </a>
            )}
          </header>

          {data.upgrades && data.upgrades.length > 0 && (
            <section className="card repository-panel">
              <div className="card-head"><h2>Upgrades reviewed</h2></div>
              <ul className="upgrades">
                {data.upgrades.map((upgrade) => (
                  <li key={upgrade.integration}>
                    <strong>{upgrade.integration}</strong>{' '}
                    <span className="mono">
                      {upgrade.from ? `${upgrade.from} → ` : '→ '}
                      {upgrade.to ?? '?'}
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          )}

          <div className={data.diff.length > 0 ? 'review-grid' : ''}>
            <section className="card repository-panel">
              <div className="card-head"><h2>Report</h2></div>
              {data.report ? (
                // Rendered without raw HTML (react-markdown escapes it, and drops unsafe link schemes),
                // since the text comes from a model.
                <div className="markdown">
                  <Markdown
                    remarkPlugins={[remarkGfm]}
                    components={{
                      a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer" />,
                      table: ({ node: _node, ...props }) => <div className="table-scroll"><table {...props} /></div>,
                    }}
                  >
                    {data.report}
                  </Markdown>
                </div>
              ) : (
                <p className="repository-panel-empty">
                  {data.issue_url ? 'Read the original review on GitHub.' : 'No report is available for this review.'}
                </p>
              )}
            </section>

            {data.diff.length > 0 && (
              <section className="card repository-panel">
                <div className="card-head">
                  <div className="repository-panel-title">
                    <h2>Proposed fix</h2>
                    <span className="section-count">{data.diff.length}</span>
                  </div>
                </div>
                <div className="review-diffs">
                  {data.diff.map((file) => (
                    <section key={file.path} className="diff-file">
                      <h3 className="mono">{file.path}</h3>
                      <Diff path={file.path} patch={file.patch} />
                    </section>
                  ))}
                </div>
              </section>
            )}
          </div>

          {tools.length > 0 && (
            <details className="card review-tools">
              <summary>Tools used</summary>
              <p>{tools.map(([name, count]) => `${name} ×${count}`).join(', ')}.</p>
            </details>
          )}
        </>
      )}
    </main>
  )
}
