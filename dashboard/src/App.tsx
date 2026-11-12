import { useCallback, useEffect, useState } from 'react'
import SecurityPage from './SecurityPage'

type Health = { status: string; service: string } | null

type RepoSummary = {
  repo_id: string
  archive: string | null
  path: string
  uploaded_at: string
  file_count: number
  total_bytes: number
}

type RepoListing = { container: string; storage_dir: string; repos: RepoSummary[] }

type RepoDetail = RepoSummary & {
  container: string
  files: { path: string; size: number }[]
  truncated: boolean
}

const ARCHIVE_TYPES = '.zip,.tar,.tar.gz,.tgz,.tar.bz2,.tar.xz'

function formatBytes(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url)
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}

// XMLHttpRequest instead of fetch so the upload can report progress.
function uploadArchive(file: File, onProgress: (percent: number) => void) {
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

function RepositoriesPage() {
  const [health, setHealth] = useState<Health>(null)
  const [healthError, setHealthError] = useState<string | null>(null)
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
    refreshRepos()
  }, [refreshRepos])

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
        <h1>Repositories</h1>
        <p>Upload a repository to check whether dependency upgrades are safe to adopt.</p>
        <p className="status">
          <span className={`dot ${healthError ? 'bad' : health ? 'ok' : ''}`} />
          RAG service:{' '}
          {healthError ? `unreachable (${healthError})` : health ? health.status : 'checking…'}
        </p>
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
                  onClick={() => openRepo(repo.repo_id)}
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
          <ul className="files">
            {selected.files.map((entry) => (
              <li key={entry.path}>
                <span>{entry.path}</span>
                <span className="size">{formatBytes(entry.size)}</span>
              </li>
            ))}
          </ul>
          {selected.truncated && (
            <p className="hint">Showing the first {selected.files.length} files.</p>
          )}
        </section>
      )}
    </main>
  )
}

function App() {
  const [page, setPage] = useState(() =>
    window.location.hash.startsWith('#/security') ? 'security' : 'repositories',
  )

  useEffect(() => {
    const navigate = () =>
      setPage(window.location.hash.startsWith('#/security') ? 'security' : 'repositories')
    window.addEventListener('hashchange', navigate)
    return () => window.removeEventListener('hashchange', navigate)
  }, [])

  useEffect(() => {
    document.title = `${page === 'security' ? 'Security findings' : 'Repositories'} · Bridgewatch`
  }, [page])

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
          <a href="#/repositories" aria-current={page === 'repositories' ? 'page' : undefined}>
            Repositories
          </a>
          <a href="#/security" aria-current={page === 'security' ? 'page' : undefined}>
            Security findings
          </a>
        </div>
      </nav>
      {page === 'security' ? <SecurityPage /> : <RepositoriesPage />}
    </>
  )
}

export default App
