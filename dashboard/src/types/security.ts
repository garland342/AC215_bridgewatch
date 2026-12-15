/** Display contract for GET /api/security/reports[/repo_id], schema version 1.
 * Dates are ISO 8601 UTC. Render advisory content as text, never raw HTML.
 * This is a presentation response; security-gate requires --format raw scans.
 */
export type SecurityPriority = 'emergency' | 'expedite' | 'investigate' | 'review'
export type SecuritySeverity = 'critical' | 'high' | 'medium' | 'low' | 'unknown'
export type ScanStatus = 'not_scanned' | 'complete' | 'incomplete' | 'stale'

export interface SecurityFinding {
  id: string
  advisory_id: string
  aliases: string[]
  title: string
  package: {
    ecosystem: string
    name: string
    /** Version checked; a manifest pin is not proof of an installed version. */
    installed_version: string
    version_basis?: 'resolved' | 'declared' | 'estimated' | 'sbom' | 'range'
  }
  severity: SecuritySeverity
  priority: SecurityPriority
  applicability: 'affected' | 'needs_review' | 'potential' | 'affected_by_declaration'
  known_exploited: boolean
  locations: string[]
  occurrence_count: number
  reported_fixed_versions: string[]
  remediation?: {
    status: 'monitoring' | 'queued' | 'analyzing' | 'review' | 'pr'
    target?: string
    url?: string
  }
  action: {
    code: 'confirm_applicability' | 'validate_patch' | 'investigate_mitigation'
    label: string
    bypass_wait: boolean
    validation_required: true
    automatic_update: false
  }
  sources: { id: string; label: string; advisory_id: string; updated_at: string | null }[]
  references: string[]
}

export interface SecurityRepositoryReport {
  repo_id: string
  checked_at: string | null
  status: ScanStatus | 'inactive'
  scan_complete: boolean
  errors: { source: string; error: string }[]
  inventory: {
    package_versions: number
    version_counts?: Record<'resolved' | 'declared' | 'sbom' | 'estimated' | 'unresolved', number>
    commit?: string
    sboms?: number
    lockfiles: number
    manifests?: number
    coverage?: 'resolved' | 'partial'
    files?: { path: string; kind: 'lockfile' | 'manifest' | 'constraint' | 'sbom' }[]
    issues?: { file: string; reason: string; package?: string; requirement?: string }[]
  }
  summary: {
    findings: number
    potential?: number
    finding_occurrences: number
    by_priority: Record<SecurityPriority, number>
    by_severity: Record<SecuritySeverity, number>
    known_exploited: number
  }
  findings: SecurityFinding[]
  resolved_remediations?: { package: string; target: string; url: string; advisories: string[] }[]
}

export interface SecurityReport {
  schema_version: 1
  github_repositories?: string[]
  checked_at: string | null
  generated_at: string
  status: ScanStatus
  scan_complete: boolean
  freshness: { age_seconds: number | null; max_age_seconds: number; expires_at: string | null }
  errors: { source: string; error: string }[]
  feeds: {
    id: string
    label: string
    status: 'ok' | 'error' | 'pending'
    last_success_at: string | null
    error: string | null
  }[]
  repositories: SecurityRepositoryReport[]
}
