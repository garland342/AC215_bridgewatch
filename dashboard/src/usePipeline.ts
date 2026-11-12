import { useCallback, useEffect, useRef, useState } from 'react'
import {
  type AgentEvent,
  type AnalysisInput,
  type Dependency,
  type Passage,
  type Recommendation,
  getDependencies,
  searchDocs,
  streamAnalysis,
} from './api'

// The pipeline run on one repository, in three steps:
//   1. extract: dependencies and one breaking-change query each (GET /repos/{id}/dependencies)
//   2. retrieve: top-k documentation passages for each query (POST /search)
//   3. analyze: the agent decides, per dependency, update or keep (POST /analyze)
// Each step takes the previous step's output as an argument, so auto mode can chain them
// without waiting for React state, and iterative mode can run them one click at a time.

export type StepStatus = 'idle' | 'running' | 'done' | 'error'

export type QueryResult = {
  dependency: Dependency
  status: StepStatus
  passages: Passage[]
  error?: string
}

export type PipelineState = {
  extract: {
    status: StepStatus
    error?: string
    dependencies: Dependency[]
    versionsFrom?: string
    versionsError?: string | null
    startedAt?: number
    finishedAt?: number
  }
  retrieve: { status: StepStatus; error?: string; results: QueryResult[]; startedAt?: number; finishedAt?: number }
  analyze: {
    status: StepStatus
    error?: string
    events: AgentEvent[]
    report?: string
    recommendation?: Recommendation | null
    startedAt?: number
    finishedAt?: number
  }
}

const INITIAL: PipelineState = {
  extract: { status: 'idle', dependencies: [] },
  retrieve: { status: 'idle', results: [] },
  analyze: { status: 'idle', events: [] },
}

// Searches in flight at once: each embeds a query on Vertex AI.
const SEARCH_CONCURRENCY = 3

// Mount one pipeline per repository (key it by repo_id): switching repositories unmounts it,
// which aborts whatever was running.
export function usePipeline(repoId: string, topK: number) {
  const [state, setState] = useState<PipelineState>(INITIAL)
  // Aborted on unmount or reset, so a stale run cannot write state.
  const controller = useRef<AbortController>(new AbortController())

  useEffect(() => {
    controller.current = new AbortController()
    return () => controller.current.abort()
  }, [])

  const reset = useCallback(() => {
    controller.current.abort()
    controller.current = new AbortController()
    setState(INITIAL)
  }, [])

  const signal = () => controller.current.signal
  const live = (s: AbortSignal) => !s.aborted

  const extract = useCallback(async (): Promise<Dependency[] | null> => {
    const s = signal()
    setState({ ...INITIAL, extract: { status: 'running', dependencies: [], startedAt: Date.now() } })
    try {
      const { dependencies, versions_from, versions_error } = await getDependencies(repoId, s)
      if (!live(s)) return null
      setState((prev) => ({
        ...prev,
        extract: {
          ...prev.extract,
          status: 'done',
          dependencies,
          versionsFrom: versions_from,
          versionsError: versions_error,
          finishedAt: Date.now(),
        },
      }))
      return dependencies
    } catch (err) {
      if (live(s))
        setState((prev) => ({
          ...prev,
          extract: { ...prev.extract, status: 'error', error: (err as Error).message, finishedAt: Date.now() },
        }))
      return null
    }
  }, [repoId])

  const retrieve = useCallback(
    async (dependencies: Dependency[]): Promise<QueryResult[] | null> => {
      const s = signal()
      const results: QueryResult[] = dependencies.map((dependency) => ({ dependency, status: 'idle', passages: [] }))
      const publish = (status: StepStatus, error?: string) =>
        setState((prev) => ({
          ...prev,
          retrieve: {
            ...prev.retrieve,
            status,
            error,
            results: [...results],
            finishedAt: status === 'running' ? undefined : Date.now(),
          },
          analyze: INITIAL.analyze,
        }))
      setState((prev) => ({ ...prev, retrieve: { status: 'running', results: [...results], startedAt: Date.now() } }))

      let next = 0
      const worker = async () => {
        while (next < results.length && live(s)) {
          const index = next++
          results[index] = { ...results[index], status: 'running' }
          publish('running')
          try {
            const passages = await searchDocs(results[index].dependency.query, topK, s)
            results[index] = { ...results[index], status: 'done', passages }
          } catch (err) {
            results[index] = { ...results[index], status: 'error', error: (err as Error).message }
          }
          if (live(s)) publish('running')
        }
      }
      await Promise.all(Array.from({ length: SEARCH_CONCURRENCY }, worker))
      if (!live(s)) return null

      const failed = results.filter((result) => result.status === 'error')
      if (results.length > 0 && failed.length === results.length) {
        publish('error', `All ${failed.length} searches failed: ${failed[0].error}`)
        return null
      }
      publish('done')
      return results
    },
    [topK],
  )

  const analyze = useCallback(
    async (results: QueryResult[]): Promise<boolean> => {
      const s = signal()
      setState((prev) => ({ ...prev, analyze: { status: 'running', events: [], startedAt: Date.now() } }))
      const input: AnalysisInput[] = results.map(({ dependency, passages }) => ({
        name: dependency.name,
        ecosystem: dependency.ecosystem,
        version: dependency.version,
        latest_version: dependency.latest_version,
        manifest: dependency.manifest,
        query: dependency.query,
        documents: passages,
      }))
      const fail = (message: string) =>
        setState((prev) => ({
          ...prev,
          analyze: { ...prev.analyze, status: 'error', error: message, finishedAt: Date.now() },
        }))

      let finished = false
      try {
        await streamAnalysis(
          repoId,
          input,
          (event) => {
            if (!live(s)) return
            if (event.type === 'error') {
              finished = true
              fail(event.message)
            } else if (event.type === 'result') {
              finished = true
              setState((prev) => ({
                ...prev,
                analyze: {
                  ...prev.analyze,
                  status: 'done',
                  report: event.report,
                  recommendation: event.recommendation,
                  finishedAt: Date.now(),
                },
              }))
            } else {
              setState((prev) => ({ ...prev, analyze: { ...prev.analyze, events: [...prev.analyze.events, event] } }))
            }
          },
          s,
        )
        if (!finished && live(s)) fail('The agent stopped without a result.')
      } catch (err) {
        if (live(s)) fail((err as Error).message)
      }
      return finished
    },
    [repoId],
  )

  // Auto mode: every step, each fed by the one before.
  const runAll = useCallback(async () => {
    const dependencies = await extract()
    if (!dependencies || dependencies.length === 0) return
    const results = await retrieve(dependencies)
    if (results) await analyze(results)
  }, [extract, retrieve, analyze])

  return { state, extract, retrieve, analyze, runAll, reset }
}
