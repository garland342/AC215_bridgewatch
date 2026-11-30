import { type ReactNode, useEffect, useState } from 'react'
import type { AgentEvent, DependencyRecommendation, Recommendation } from './api'
import { type PipelineState, type StepStatus, usePipeline } from './usePipeline'

export type Mode = 'auto' | 'iterative'

// The pipeline for one repository. Render it with key={repoId} so each repository starts fresh.
// autoStart runs every step once on mount (auto mode, right after an upload).
export function RepoPipeline({ repoId, mode, autoStart }: { repoId: string; mode: Mode; autoStart: boolean }) {
  const [topK, setTopK] = useState(5)
  const pipeline = usePipeline(repoId, topK)
  const { runAll } = pipeline
  const [autoStarted] = useState(autoStart)

  // Declared after usePipeline, so its abort controller is in place.
  useEffect(() => {
    if (!autoStarted) return
    // StrictMode replays mount effects. Defer the request so cleanup cancels
    // that first replay before it can start a duplicate extraction.
    const timer = window.setTimeout(() => void runAll(), 0)
    return () => window.clearTimeout(timer)
  }, [autoStarted, runAll])

  return (
    <Pipeline
      mode={mode}
      state={pipeline.state}
      topK={topK}
      onTopK={setTopK}
      onExtract={pipeline.extract}
      onRetrieve={() => pipeline.retrieve(pipeline.state.extract.dependencies)}
      onAnalyze={() => pipeline.analyze(pipeline.state.retrieve.results)}
      onRunAll={runAll}
      onReset={pipeline.reset}
    />
  )
}

type Props = {
  mode: Mode
  state: PipelineState
  topK: number
  onTopK: (k: number) => void
  onExtract: () => void
  onRetrieve: () => void
  onAnalyze: () => void
  onRunAll: () => void
  onReset: () => void
}

const STATUS_LABEL: Record<StepStatus, string> = { idle: 'Not started', running: 'Running', done: 'Done', error: 'Failed' }

function Elapsed({ startedAt, finishedAt }: { startedAt?: number; finishedAt?: number }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!startedAt || finishedAt) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [startedAt, finishedAt])
  if (!startedAt) return null
  const seconds = Math.max(0, Math.round(((finishedAt ?? now) - startedAt) / 1000))
  return <span className="elapsed">{seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`}</span>
}

function Progress({ value }: { value: number | null }) {
  // null: indeterminate (a step whose length is unknown, such as the agent's run).
  return (
    <div className={`progress ${value === null ? 'indeterminate' : ''}`}>
      <div style={value === null ? undefined : { width: `${Math.round(value * 100)}%` }} />
    </div>
  )
}

function StepFrame(props: {
  number: number
  title: string
  description: string
  status: StepStatus
  error?: string
  startedAt?: number
  finishedAt?: number
  progress?: ReactNode
  action?: ReactNode
  children?: ReactNode
}) {
  return (
    <section className={`step ${props.status}`}>
      <div className="step-head">
        <span className="step-number">{props.number}</span>
        <div className="step-title">
          <h3>{props.title}</h3>
          <p className="hint">{props.description}</p>
        </div>
        <span className={`badge ${props.status}`}>{STATUS_LABEL[props.status]}</span>
        <Elapsed startedAt={props.startedAt} finishedAt={props.finishedAt} />
        {props.action}
      </div>
      {props.progress}
      {props.error && <p className="error">{props.error}</p>}
      {props.children}
    </section>
  )
}

function describeEvent(event: AgentEvent) {
  switch (event.type) {
    case 'started':
      return `Started ${event.model} on ${event.dependencies} ${event.dependencies === 1 ? 'dependency' : 'dependencies'}`
    case 'tool_call':
      return `→ ${event.name}(${Object.entries(event.args)
        .map(([key, value]) => `${key}=${JSON.stringify(value)}`)
        .join(', ')})`
    case 'tool_result':
      return `← ${event.name}: ${event.summary}`
    case 'message':
      return event.text
    default:
      return ''
  }
}

function Pipeline(props: Props) {
  const { mode, state } = props
  const { extract, retrieve, analyze } = state
  const busy = [extract, retrieve, analyze].some((step) => step.status === 'running')
  const iterative = mode === 'iterative'
  const searched = retrieve.results.filter((result) => result.status === 'done' || result.status === 'error').length
  const toolCalls = analyze.events.filter((event) => event.type === 'tool_call').length

  const stepButton = (label: string, onClick: () => void, enabled: boolean, done: boolean) =>
    iterative && (
      <button type="button" className={done ? 'secondary' : ''} disabled={busy || !enabled} onClick={onClick}>
        {done ? `Re-run` : label}
      </button>
    )

  return (
    <>
      <section className="card">
        <div className="card-head">
          <h2>Pipeline</h2>
          <div className="controls">
            <label className="topk">
              Top-k
              <input
                type="number"
                min={1}
                max={20}
                value={props.topK}
                disabled={busy}
                onChange={(event) => props.onTopK(Math.min(20, Math.max(1, Number(event.target.value) || 1)))}
              />
            </label>
            {mode === 'auto' && (
              <button type="button" disabled={busy} onClick={props.onRunAll}>
                {busy ? 'Running…' : extract.status === 'idle' ? 'Run all steps' : 'Run again'}
              </button>
            )}
            <button type="button" className="secondary" disabled={extract.status === 'idle'} onClick={props.onReset}>
              {busy ? 'Stop' : 'Clear'}
            </button>
          </div>
        </div>
        <p className="hint">
          {iterative
            ? 'Iterative mode: run each step yourself; a step unlocks when the one before it is done.'
            : 'Auto mode: uploading a repository runs every step in order.'}
        </p>

        <div className="steps">
          <StepFrame
            number={1}
            title="Dependency extraction + query generation"
            description="Reads requirements*.txt, pyproject.toml and package.json, takes each package's latest version from the documentation the upstream monitor ingested, and writes one question per dependency."
            status={extract.status}
            error={extract.error}
            startedAt={extract.startedAt}
            finishedAt={extract.finishedAt}
            progress={extract.status === 'running' && <Progress value={null} />}
            action={stepButton('Extract', props.onExtract, true, extract.status === 'done')}
          >
            {extract.versionsError && (
              <p className="error">Latest versions unavailable: {extract.versionsError}.</p>
            )}
            {extract.status === 'done' && extract.dependencies.length === 0 && (
              <p className="hint">No dependencies found in this repository's manifests.</p>
            )}
            {extract.dependencies.length > 0 && (
              <div className="table-scroll">
                <table className="static">
                  <thead>
                    <tr>
                      <th>Package</th>
                      <th>In use</th>
                      <th title={`Newest release with documentation ingested by the upstream monitor (${extract.versionsFrom ?? 'upstream-monitor'})`}>
                        Latest ingested
                      </th>
                      <th>Declared in</th>
                      <th>Generated query</th>
                    </tr>
                  </thead>
                  <tbody>
                    {extract.dependencies.map((dependency) => (
                      <tr key={`${dependency.ecosystem}:${dependency.name}`}>
                        <td>
                          <code>{dependency.name}</code> <span className="tag">{dependency.ecosystem}</span>
                        </td>
                        <td title={dependency.specifier || 'unconstrained'}>
                          {dependency.version ?? '—'}
                          {dependency.version && !dependency.pinned && <span className="tag">min</span>}
                        </td>
                        <td>
                          {dependency.latest_version ?? (extract.versionsError ? '—' : <span className="tag">not monitored</span>)}
                          {dependency.latest_version && dependency.version && dependency.latest_version !== dependency.version && (
                            <span className="tag accent">newer</span>
                          )}
                        </td>
                        <td className="mono">{dependency.manifest}</td>
                        <td className="query">{dependency.query}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </StepFrame>

          <StepFrame
            number={2}
            title="Process each query"
            description={`Sends each question to hybrid documentation search and keeps the top ${props.topK} passages.`}
            status={retrieve.status}
            error={retrieve.error}
            startedAt={retrieve.startedAt}
            finishedAt={retrieve.finishedAt}
            progress={
              retrieve.results.length > 0 && (
                <div className="progress-row">
                  <Progress value={searched / retrieve.results.length} />
                  <span className="hint">
                    {searched}/{retrieve.results.length} queries
                  </span>
                </div>
              )
            }
            action={stepButton(
              'Search',
              props.onRetrieve,
              extract.status === 'done' && extract.dependencies.length > 0,
              retrieve.status === 'done',
            )}
          >
            {retrieve.results.length > 0 && (
              <ul className="queries">
                {retrieve.results.map((result) => (
                  <li key={`${result.dependency.ecosystem}:${result.dependency.name}`}>
                    <details>
                      <summary>
                        <span className={`dot ${result.status === 'done' ? 'ok' : result.status === 'error' ? 'bad' : result.status === 'running' ? 'busy' : ''}`} />
                        <code>{result.dependency.name}</code>
                        <span className="hint">
                          {result.status === 'done'
                            ? `${result.passages.length} passages`
                            : result.status === 'error'
                              ? result.error
                              : result.status === 'running'
                                ? 'searching…'
                                : 'queued'}
                        </span>
                      </summary>
                      <p className="query">{result.dependency.query}</p>
                      {result.status === 'done' && result.passages.length === 0 && (
                        <p className="hint empty">
                          {result.dependency.latest_version
                            ? 'No indexed documentation matched this query.'
                            : `BridgeWatch doesn't monitor ${result.dependency.name} yet, so there is no documentation to search.`}
                        </p>
                      )}
                      <ol className="passages">
                        {result.passages.map((passage) => (
                          <li key={`${passage.rank}-${passage.source_uri}`}>
                            <div className="passage-head">
                              <strong>{passage.title}</strong>
                              {passage.provider && <span className="tag">{passage.provider}</span>}
                              {passage.sdk_version && <span className="tag">sdk {passage.sdk_version}</span>}
                              {passage.source_uri && (
                                <a href={passage.source_uri} target="_blank" rel="noreferrer">
                                  source
                                </a>
                              )}
                            </div>
                            <p className="snippet">{passage.content.slice(0, 400)}{passage.content.length > 400 && '…'}</p>
                          </li>
                        ))}
                      </ol>
                    </details>
                  </li>
                ))}
              </ul>
            )}
          </StepFrame>

          <StepFrame
            number={3}
            title="Agent analysis"
            description="The agent reads the passages, searches the repository for affected call sites, and decides per dependency."
            status={analyze.status}
            error={analyze.error}
            startedAt={analyze.startedAt}
            finishedAt={analyze.finishedAt}
            progress={
              analyze.status === 'running' && (
                <div className="progress-row">
                  <Progress value={null} />
                  <span className="hint">{toolCalls} tool calls</span>
                </div>
              )
            }
            action={stepButton('Analyze', props.onAnalyze, retrieve.status === 'done', analyze.status === 'done')}
          >
            {analyze.events.length > 0 && (
              <details className="activity" open={analyze.status === 'running'}>
                <summary>Agent activity ({analyze.events.length} events)</summary>
                <ol>
                  {analyze.events.map((event, index) => (
                    <li key={index} className={event.type}>
                      {describeEvent(event)}
                    </li>
                  ))}
                </ol>
              </details>
            )}
          </StepFrame>
        </div>
      </section>

      {(analyze.status === 'done' || analyze.status === 'running') && (
        <RecommendationFrame running={analyze.status === 'running'} recommendation={analyze.recommendation} report={analyze.report} />
      )}
    </>
  )
}

function RecommendationFrame({
  running,
  recommendation,
  report,
}: {
  running: boolean
  recommendation?: Recommendation | null
  report?: string
}) {
  if (running) {
    return (
      <section className="card recommendation pending">
        <h2>Agent recommendation</h2>
        <p className="hint">The agent is still investigating; its recommendation appears here when it finishes.</p>
      </section>
    )
  }
  const overall = recommendation?.overall
  return (
    <section className={`card recommendation ${overall ?? ''}`}>
      <div className="card-head">
        <h2>Agent recommendation</h2>
        {overall && <span className={`verdict ${overall}`}>{({ update: 'Incorporate changes', keep: 'Leave repository as is', insufficient_evidence: 'Insufficient evidence' })[overall]}</span>}
      </div>
      {recommendation ? (
        <>
          {recommendation.summary && <p className="summary">{recommendation.summary}</p>}
          <div className="decisions">
            {recommendation.dependencies.map((item) => (
              <DecisionCard key={item.name} item={item} />
            ))}
          </div>
        </>
      ) : (
        <p className="hint">The agent did not return a structured recommendation; its full report is below.</p>
      )}
      {report && (
        <details className="report" open={!recommendation}>
          <summary>Full agent report</summary>
          <pre>{report}</pre>
        </details>
      )}
      <p className="hint">Next milestone: the agent opens a pull request with the suggested changes.</p>
    </section>
  )
}

function DecisionCard({ item }: { item: DependencyRecommendation }) {
  return (
    <article className={`decision ${item.decision}`}>
      <header>
        <code>{item.name}</code>
        <span className="versions">
          {item.current_version ?? '?'} {item.decision === 'update' ? '→' : '·'} {item.target_version ?? item.current_version ?? '?'}
        </span>
        <span className={`verdict small ${item.decision}`}>{({ update: 'Update', keep: 'Keep', insufficient_evidence: 'Insufficient evidence' })[item.decision]}</span>
        <span className="tag">confidence: {item.confidence}</span>
      </header>
      {item.rationale && <p className="rationale">{item.rationale}</p>}
      {item.breaking_changes.length > 0 && (
        <>
          <h4>Breaking changes found</h4>
          <ul>
            {item.breaking_changes.map((change) => (
              <li key={change}>{change}</li>
            ))}
          </ul>
        </>
      )}
      {item.affected_call_sites.length > 0 && (
        <>
          <h4>Affected call sites</h4>
          <ul>
            {item.affected_call_sites.map((site) => (
              <li key={site.location}>
                <code>{site.location}</code> {site.note}
              </li>
            ))}
          </ul>
        </>
      )}
      {item.suggested_changes.length > 0 && (
        <>
          <h4>Suggested changes</h4>
          <ul>
            {item.suggested_changes.map((change) => (
              <li key={`${change.file}:${change.change}`}>
                <code>{change.file}</code> {change.change}
              </li>
            ))}
          </ul>
        </>
      )}
      {item.evidence.length > 0 && (
        <>
          <h4>Evidence</h4>
          <ul className="evidence">
            {item.evidence.map((uri) => (
              <li key={uri}>
                {uri.startsWith('http') ? (
                  <a href={uri} target="_blank" rel="noreferrer">
                    {uri}
                  </a>
                ) : (
                  uri
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </article>
  )
}
