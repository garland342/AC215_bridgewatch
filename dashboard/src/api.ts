// Calls to the RAG API (/api/*) and the agent service (/agent/*).

export type Health = { status: string; service: string; model?: string }

export type RepoSummary = {
  repo_id: string
  archive: string | null
  path: string
  uploaded_at: string
  file_count: number
  total_bytes: number
}

export type RepoListing = { container: string; storage_dir: string; repos: RepoSummary[] }

export type RepoDetail = RepoSummary & {
  container: string
  files: { path: string; size: number }[]
  truncated: boolean
}

// One dependency from GET /repos/{id}/dependencies (rag/src/bridgewatch_rag/dependencies.py)
export type Dependency = {
  name: string
  ecosystem: 'pypi' | 'npm'
  specifier: string
  version: string | null
  pinned: boolean
  manifest: string
  latest_version: string | null
  query: string
}

// One passage from POST /search (rag/src/bridgewatch_rag/retrieval.py)
export type Passage = {
  rank: number
  score: number
  title: string
  provider: string | null
  source_uri: string | null
  sdk_version: string | null
  content: string
}

// The agent's verdict (agent/src/bridgewatch_agent/analysis.py)
export type Decision = 'update' | 'keep' | 'insufficient_evidence'

export type DependencyRecommendation = {
  name: string
  decision: Decision
  current_version: string | null
  target_version: string | null
  confidence: 'high' | 'medium' | 'low'
  breaking_changes: string[]
  affected_call_sites: { location: string; note: string }[]
  suggested_changes: { file: string; change: string }[]
  rationale: string
  evidence: string[]
}

export type Recommendation = {
  overall: Decision
  summary: string
  dependencies: DependencyRecommendation[]
}

// One line of the POST /analyze stream (agent/src/bridgewatch_agent/server.py)
export type AgentEvent =
  | { type: 'started'; model: string; dependencies: number }
  | { type: 'tool_call'; name: string; args: Record<string, unknown> }
  | { type: 'tool_result'; name: string; summary: string }
  | { type: 'message'; text: string }
  | { type: 'result'; report: string; recommendation: Recommendation | null }
  | { type: 'error'; message: string }

export type AnalysisInput = Pick<Dependency, 'name' | 'ecosystem' | 'version' | 'latest_version' | 'manifest' | 'query'> & {
  documents: Passage[]
}

async function errorMessage(res: Response) {
  try {
    const body = await res.json()
    if (typeof body.detail === 'string') return body.detail
  } catch {
    // Non-JSON error page, e.g. from the proxy.
  }
  return `HTTP ${res.status}`
}

export async function postJson<T>(url: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

export async function getJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, { signal })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

// XMLHttpRequest instead of fetch so the upload can report progress.
export function uploadArchive(file: File, onProgress: (percent: number) => void) {
  return new Promise<{ repo_id: string }>((resolve, reject) => {
    const form = new FormData()
    form.append('file', file)
    const xhr = new XMLHttpRequest()
    xhr.open('POST', '/api/repos')
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) onProgress(Math.round((event.loaded / event.total) * 100))
    }
    xhr.onload = () => {
      let body: { detail?: string; repo_id?: string } = {}
      try {
        body = JSON.parse(xhr.responseText)
      } catch {
        // Non-JSON error page, e.g. from the proxy.
      }
      if (xhr.status >= 200 && xhr.status < 300 && body.repo_id) resolve({ repo_id: body.repo_id })
      else reject(new Error(body.detail ?? `HTTP ${xhr.status}`))
    }
    xhr.onerror = () => reject(new Error('Network error'))
    xhr.send(form)
  })
}

// latest_version comes from the documents the upstream monitor ingested (versions_from);
// versions_error is set when that lookup failed and every latest_version is null.
export type DependencyListing = {
  dependencies: Dependency[]
  versions_from: string
  versions_error: string | null
}

export function getDependencies(repoId: string, signal?: AbortSignal) {
  return getJson<DependencyListing>(`/api/repos/${repoId}/dependencies`, signal)
}

export async function searchDocs(dependency: Dependency, limit: number, signal?: AbortSignal) {
  const res = await fetch('/api/search', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query: dependency.query, package_name: dependency.name, ecosystem: dependency.ecosystem, limit }),
    signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  const body: { results: Passage[] } = await res.json()
  return body.results
}

// POST /analyze answers with newline-delimited JSON; each line is handed to onEvent as it arrives.
export async function streamAnalysis(
  repoId: string,
  dependencies: AnalysisInput[],
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
) {
  const res = await fetch('/agent/analyze', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ repo_id: repoId, dependencies }),
    signal,
  })
  if (res.status === 502 || res.status === 504) throw new Error('agent service unreachable (is agent-api running?)')
  if (!res.ok || !res.body) throw new Error(await errorMessage(res))

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader()
  let buffered = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buffered += value
    const lines = buffered.split('\n')
    buffered = lines.pop() ?? ''
    for (const line of lines) if (line.trim()) onEvent(JSON.parse(line))
  }
  if (buffered.trim()) onEvent(JSON.parse(buffered))
}
