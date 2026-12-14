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
function Diff({ patch }: { patch: string }) {
  return (
    <pre className="diff">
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
    <main className="app">
      <p className="breadcrumb">
        <a href="#/repositories">Repositories</a> / <a href={repositoryLink(repository)}>{repository}</a> / review
      </p>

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
              <p>
                <StatusPill {...result} /> Reviewed {formatDate(data.reported_at)}
                {data.commit && (
                  <>
                    {' '}at <code>{data.commit.slice(0, 7)}</code>
                  </>
                )}
              </p>
            </div>
            {data.issue_url && (
              <a className="button" href={data.issue_url} target="_blank" rel="noreferrer">
                {data.kind === 'pull_request' ? 'View pull request on GitHub ↗' : 'View issue on GitHub ↗'}
              </a>
            )}
          </header>

          {data.upgrades && data.upgrades.length > 0 && (
            <section className="card">
              <h2>Upgrades reviewed</h2>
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
            <section className="card">
              <h2>Report</h2>
              {data.report ? (
                // Rendered without raw HTML (react-markdown escapes it, and drops unsafe link schemes),
                // since the text comes from a model.
                <div className="markdown">
                  <Markdown
                    remarkPlugins={[remarkGfm]}
                    components={{ a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer" /> }}
                  >
                    {data.report}
                  </Markdown>
                </div>
              ) : (
                <p className="hint">This review was recorded before reports were kept here; read it on GitHub.</p>
              )}
            </section>

            {data.diff.length > 0 && (
              <section className="card">
                <h2>Proposed fix</h2>
                <p className="hint">
                  Committed to the pull request by the Bridgewatch bot. Review it there; Bridgewatch never merges.
                </p>
                {data.diff.map((file) => (
                  <div key={file.path} className="diff-file">
                    <p className="mono">{file.path}</p>
                    <Diff patch={file.patch} />
                  </div>
                ))}
              </section>
            )}
          </div>

          {tools.length > 0 && (
            <p className="hint footnote">
              Tools used: {tools.map(([name, count]) => `${name} ×${count}`).join(', ')}.
            </p>
          )}
        </>
      )}
    </main>
  )
}
