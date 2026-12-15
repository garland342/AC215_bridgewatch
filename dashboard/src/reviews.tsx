import { useState } from 'react'
import { postJson } from './api'

// Shared by the repository list, a repository's page and a review's page:
// what a review record looks like, how its outcome and a package's status
// are labeled, the in-app links, and the "Review now" button.

// One review, as listed (GET /repositories/... and /subscriptions): the
// worker's record without its large fields. `has_detail` says whether the
// review page has a report to show (older records only have the link).
export type ReviewSummary = {
  id: string
  event_id: string
  change: string
  // null when nothing was posted (kind 'none': the review found the
  // repository not affected, so Bridgewatch opened no issue).
  issue_url: string | null
  kind?: 'issue' | 'pull_request' | 'none'
  opened: boolean
  reported_at: string
  verdict?: 'affected' | 'not_affected' | 'blocked' | null
  upgrades?: { integration: string; from?: string; to?: string }[]
  has_detail?: boolean
}

export type ReviewState = { state: 'ready' | 'reviewing' | 'cooldown'; available_at?: string }

// A review's outcome as the user sees it: a pull request means code had to
// change; otherwise the verdict line decides.
export function outcome(review: Pick<ReviewSummary, 'kind' | 'verdict'>): { label: string; tone: string } {
  if (review.kind === 'pull_request') return { label: 'Pull request', tone: 'affected' }
  if (review.verdict === 'not_affected') return { label: 'Not affected', tone: 'ok' }
  if (review.verdict === 'blocked') return { label: 'Blocked', tone: 'warn' }
  if (review.verdict === 'affected') return { label: 'Affected', tone: 'affected' }
  if (review.kind === 'none') return { label: 'Not affected', tone: 'ok' }
  return { label: 'Issue', tone: 'neutral' }
}

// A package's status on the repository page (see the API's repositories.py).
export const PACKAGE_STATUS: Record<string, { label: string; tone: string; title: string }> = {
  affected: { label: 'Change affects you', tone: 'affected', title: 'The newest review found code that must change' },
  not_affected: { label: 'Not affected', tone: 'ok', title: 'The newest release was reviewed: nothing in this repository breaks' },
  up_to_date: { label: 'Up to date', tone: 'ok', title: 'Pins the latest release' },
  blocked: { label: 'Blocked', tone: 'warn', title: 'The review advises against upgrading yet' },
  update_available: { label: 'Update available', tone: 'warn', title: 'A newer release has not been reviewed yet' },
  reviewing: { label: 'Reviewing…', tone: 'running', title: 'A review is running' },
  reported: { label: 'Reported', tone: 'neutral', title: 'Reviewed in an issue' },
  unknown: { label: 'Unknown', tone: 'neutral', title: 'The pinned or latest version is not known' },
}

export function StatusPill({ label, tone, title }: { label: string; tone: string; title?: string }) {
  return (
    <span className={`status ${tone}`} title={title}>
      {tone === 'running' && <span className="spinner" aria-hidden="true" />}
      {label}
    </span>
  )
}

// In-app links. Hash routes, like the rest of the dashboard (served by nginx
// as one page); each part is encoded so a name can't break out of the route.
export function repositoryLink(repository: string) {
  return `#/repositories/${repository.split('/').map(encodeURIComponent).join('/')}`
}

export function RepositoryName({ repository }: { repository: string }) {
  const slash = repository.indexOf('/')
  return (
    <>
      <span className="repo-name">{repository.slice(slash + 1)}</span>
      {slash >= 0 && <span className="repo-owner">{repository.slice(0, slash)}</span>}
    </>
  )
}

// The API path of a repository ("owner/name"), each part encoded.
export function repositoryPath(repository: string) {
  return repository.split('/').map(encodeURIComponent).join('/')
}

export function reviewLink(repository: string, id: string) {
  return `${repositoryLink(repository)}/reviews/${encodeURIComponent(id)}`
}

// UTC, the monitor's time zone, so a date doesn't shift a day in the Americas.
export function formatDate(value: string | null | undefined) {
  return value ? new Date(value).toLocaleDateString(undefined, { dateStyle: 'medium', timeZone: 'UTC' }) : '—'
}

function minutesUntil(iso: string | undefined) {
  return iso ? Math.max(1, Math.ceil((new Date(iso).getTime() - Date.now()) / 60000)) : 1
}

// "Review now" for one repository: served by the webhook service, which
// re-reads the repository and starts one agent run over every watched
// package it is behind on. It refuses repeats for 30 minutes (the site is
// public and runs cost money); a refusal is shown under the button.
// `onChange` reloads the page's data, which then shows the review as running.
export function ReviewButton({
  repository,
  review,
  onChange,
}: {
  repository: string
  review: ReviewState | undefined
  onChange: () => Promise<void> | void
}) {
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState<{ message: string; error?: boolean } | null>(null)

  const start = async () => {
    setBusy(true)
    setNote(null)
    try {
      const result = await postJson<{ started: boolean; message: string }>('/api/review', { repository })
      if (!result.started) setNote({ message: result.message })
      await onChange()
    } catch (caught) {
      setNote({ message: caught instanceof Error ? caught.message : String(caught), error: true })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="review-action">
      {review?.state === 'reviewing' || busy ? (
        <button className="action-primary" type="button" disabled>
          <span className="spinner" aria-hidden="true" /> Reviewing…
        </button>
      ) : review?.state === 'cooldown' ? (
        <button className="action-primary" type="button" disabled title="One review per repository every 30 minutes">
          Available in {minutesUntil(review.available_at)} min
        </button>
      ) : (
        <button
          className="action-primary"
          type="button"
          onClick={() => void start()}
          title="Review every watched package this repository is behind on"
        >
          Review now
        </button>
      )}
      {note && (
        <p className={note.error ? 'note error' : 'note hint'} role="status">
          {note.message}
        </p>
      )}
    </div>
  )
}
