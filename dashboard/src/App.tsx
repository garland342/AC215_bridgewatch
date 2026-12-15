import { useCallback, useEffect, useState } from 'react'
import RepositoryPage from './RepositoryPage'
import ReviewPage from './ReviewPage'
import SecurityPage from './SecurityPage'
import SubscriptionsPage from './SubscriptionsPage'
import { type Health, type RepoDetail, type RepoListing, getJson, uploadArchive } from './api'
import { type Mode, RepoPipeline } from './Pipeline'

const ARCHIVE_TYPES = '.zip,.tar,.tar.gz,.tgz,.tar.bz2,.tar.xz'
const MODE_KEY = 'bridgewatch.mode'

function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function savedMode(): Mode {
  try {
    return localStorage.getItem(MODE_KEY) === 'iterative' ? 'iterative' : 'auto'
  } catch {
    return 'auto'
  }
}

function ServiceStatus({ name, health, error }: { name: string; health: Health | null; error: string | null }) {
  return (
    <span className="service">
      <span className={`dot ${error ? 'bad' : health ? 'ok' : ''}`} />
      {name}: {error ? `unreachable (${error})` : health ? `${health.status}${health.model ? ` · ${health.model}` : ''}` : 'checking…'}
    </span>
  )
}

// The ZIP-upload flow from before the GitHub App (#/upload, no longer in the
// navigation): kept for local demos of the step-by-step analysis.
function UploadPage() {
  const [health, setHealth] = useState<Health | null>(null)
  const [healthError, setHealthError] = useState<string | null>(null)
  const [agentHealth, setAgentHealth] = useState<Health | null>(null)
  const [agentHealthError, setAgentHealthError] = useState<string | null>(null)
  const [mode, setMode] = useState<Mode>(savedMode)
  // The repository just uploaded in auto mode: its pipeline starts as soon as it is shown.
  const [autoRunRepo, setAutoRunRepo] = useState<string | null>(null)
  const [listing, setListing] = useState<RepoListing | null>(null)
  const [file, setFile] = useState<File | null>(null)
  const [progress, setProgress] = useState<number | null>(null)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [selected, setSelected] = useState<RepoDetail | null>(null)

  const refreshRepos = useCallback(() => {
    getJson<RepoListing>('/api/repos')
      .then(setListing)
      .catch(() => setListing(null))
  }, [])

  const openRepo = useCallback((repoId: string) => {
    getJson<RepoDetail>(`/api/repos/${repoId}`)
      .then(setSelected)
      .catch((err: Error) => setUploadError(err.message))
  }, [])

  useEffect(() => {
    getJson<Health>('/api/health')
      .then(setHealth)
      .catch((err: Error) => setHealthError(err.message))
    getJson<Health>('/agent/health')
      .then(setAgentHealth)
      .catch((err: Error) => setAgentHealthError(err.message))
    refreshRepos()
  }, [refreshRepos])

  function changeMode(next: Mode) {
    setMode(next)
    try {
      localStorage.setItem(MODE_KEY, next)
    } catch {
      // Private window or blocked storage: the choice just isn't remembered.
    }
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    if (!file) return
    setUploadError(null)
    setProgress(0)
    try {
      const { repo_id } = await uploadArchive(file, setProgress)
      setFile(null)
      ;(event.target as HTMLFormElement).reset()
      refreshRepos()
      if (mode === 'auto') setAutoRunRepo(repo_id)
      openRepo(repo_id)
    } catch (err) {
      setUploadError((err as Error).message)
    } finally {
      setProgress(null)
    }
  }

  const uploading = progress !== null

  return (
    <main className="app">
      <header>
        <h1>Upload</h1>
        <p>Upload a repository to check whether dependency upgrades are safe to adopt.</p>
        <p className="status">
          <ServiceStatus name="RAG service" health={health} error={healthError} />
          <ServiceStatus name="Agent service" health={agentHealth} error={agentHealthError} />
        </p>
        <div className="mode" role="radiogroup" aria-label="Pipeline mode">
          {(['auto', 'iterative'] as const).map((option) => (
            <button
              key={option}
              type="button"
              role="radio"
              aria-checked={mode === option}
              className={mode === option ? 'active' : ''}
              onClick={() => changeMode(option)}
            >
              {option === 'auto' ? 'Auto' : 'Iterative'}
            </button>
          ))}
          <span className="hint">
            {mode === 'auto'
              ? 'Uploading a repository runs extraction, retrieval and analysis automatically.'
              : 'Run extraction, retrieval and analysis one step at a time.'}
          </span>
        </div>
      </header>

      <section className="card">
        <h2>Upload a repository</h2>
        <form onSubmit={handleSubmit} className="upload">
          <input
            type="file"
            accept={ARCHIVE_TYPES}
            disabled={uploading}
            onChange={(event) => setFile(event.target.files?.[0] ?? null)}
          />
          <button type="submit" disabled={!file || uploading}>
            {uploading ? `Uploading… ${progress}%` : 'Upload'}
          </button>
        </form>
        <p className="hint">
          A .zip or tarball of your project, e.g.{' '}
          <code>git archive --format=zip -o repo.zip HEAD</code>
        </p>
        {uploadError && <p className="error">{uploadError}</p>}
      </section>

      <section className="card">
        <div className="card-head">
          <h2>Repositories in the RAG container</h2>
          <button type="button" className="secondary" onClick={refreshRepos}>
            Refresh
          </button>
        </div>
        {listing && (
          <p className="hint">
            Read live from <code>{listing.storage_dir}</code> on container{' '}
            <code>{listing.container}</code>
          </p>
        )}
        {!listing || listing.repos.length === 0 ? (
          <p className="hint">No repositories uploaded yet.</p>
        ) : (
          <table>
            <thead>
              <tr>
                <th>Archive</th>
                <th>Repo ID</th>
                <th>Files</th>
                <th>Size</th>
                <th>Uploaded</th>
              </tr>
            </thead>
            <tbody>
              {listing.repos.map((repo) => (
                <tr
                  key={repo.repo_id}
                  className={selected?.repo_id === repo.repo_id ? 'selected' : ''}
                  onClick={() => {
                    setAutoRunRepo(null)
                    openRepo(repo.repo_id)
                  }}
                >
                  <td>{repo.archive ?? '—'}</td>
                  <td>
                    <code>{repo.repo_id.slice(0, 8)}</code>
                  </td>
                  <td>{repo.file_count}</td>
                  <td>{formatBytes(repo.total_bytes)}</td>
                  <td>{new Date(repo.uploaded_at).toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      {selected && (
        <RepoPipeline
          key={selected.repo_id}
          repoId={selected.repo_id}
          mode={mode}
          autoStart={mode === 'auto' && autoRunRepo === selected.repo_id}
        />
      )}

      {selected && (
        <section className="card">
          <div className="card-head">
            <h2>{selected.archive ?? selected.repo_id}</h2>
            <button type="button" className="secondary" onClick={() => setSelected(null)}>
              Close
            </button>
          </div>
          <p className="hint">
            Extracted to <code>{selected.path}/src</code> on container{' '}
            <code>{selected.container}</code> · {selected.file_count} files,{' '}
            {formatBytes(selected.total_bytes)}
          </p>
          <details>
            <summary>Files</summary>
            <ul className="files">
              {selected.files.map((entry) => (
                <li key={entry.path}>
                  <span>{entry.path}</span>
                  <span className="size">{formatBytes(entry.size)}</span>
                </li>
              ))}
            </ul>
          </details>
          {selected.truncated && <p className="hint">Showing the first {selected.files.length} files.</p>}
        </section>
      )}
    </main>
  )
}

// Hash routes (nginx serves one page):
//   #/repositories                         connected repositories (the default)
//   #/repositories/{owner}/{name}          one repository: packages and reviews
//   #/repositories/{owner}/{name}/reviews/{id}   one review: report and fix
//   #/security, #/upload                   security findings; the old ZIP upload
// #/subscriptions (the page's former name, and the GitHub App's Setup URL)
// still opens the repository list.
type Route =
  | { page: 'list' }
  | { page: 'repository'; repository: string; showReviews: boolean }
  | { page: 'review'; repository: string; id: string }
  | { page: 'security'; repository: string }
  | { page: 'upload' }

function routeFromHash(): Route {
  const path = window.location.hash.replace(/^#/, '').split('?')[0]
  if (path.startsWith('/security')) {
    const params = new URLSearchParams(window.location.hash.split('?')[1])
    return { page: 'security', repository: params.get('repository') ?? '' }
  }
  if (path.startsWith('/upload')) return { page: 'upload' }
  const parts = path.split('/').filter(Boolean).map((part) => {
    try {
      return decodeURIComponent(part)
    } catch {
      return part
    }
  })
  if (parts[0] === 'repositories' && parts.length >= 3) {
    const repository = `${parts[1]}/${parts[2]}`
    if (parts[3] === 'reviews' && parts[4]) return { page: 'review', repository, id: parts[4] }
    const params = new URLSearchParams(window.location.hash.split('?')[1])
    return { page: 'repository', repository, showReviews: params.get('view') === 'reviews' }
  }
  return { page: 'list' }
}

function routeTitle(route: Route) {
  if (route.page === 'repository') return route.repository
  if (route.page === 'review') return `Review · ${route.repository}`
  if (route.page === 'security') return 'Security findings'
  if (route.page === 'upload') return 'Upload'
  return 'Repositories'
}

function App() {
  const [route, setRoute] = useState(routeFromHash)

  useEffect(() => {
    const navigate = () => {
      setRoute(routeFromHash())
      window.scrollTo(0, 0)
    }
    window.addEventListener('hashchange', navigate)
    return () => window.removeEventListener('hashchange', navigate)
  }, [])

  useEffect(() => {
    document.title = `${routeTitle(route)} · Bridgewatch`
  }, [route])

  const inRepositories = ['list', 'repository', 'review'].includes(route.page)

  return (
    <>
      <nav className="main-nav" aria-label="Main navigation">
        <a className="brand" href="#/repositories">
          Bridgewatch
          <span className="brand-mark" aria-hidden="true">
            /
          </span>
        </a>
        <div className="nav-links">
          <a href="#/repositories" aria-current={inRepositories ? 'page' : undefined}>
            Repositories
          </a>
          <a href="#/security" aria-current={route.page === 'security' ? 'page' : undefined}>
            Security findings
          </a>
        </div>
      </nav>
      {route.page === 'security' ? (
        <SecurityPage key={route.repository} repository={route.repository} />
      ) : route.page === 'upload' ? (
        <UploadPage />
      ) : route.page === 'repository' ? (
        <RepositoryPage key={route.repository} repository={route.repository} showReviews={route.showReviews} />
      ) : route.page === 'review' ? (
        <ReviewPage key={`${route.repository}/${route.id}`} repository={route.repository} id={route.id} />
      ) : (
        <SubscriptionsPage />
      )}
    </>
  )
}

export default App
