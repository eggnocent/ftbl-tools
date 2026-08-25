import { readApiError } from '~/utils/apiError'

export type TierAScrapeJobStatus =
  | 'QUEUED'
  | 'RUNNING'
  | 'SUCCESS'
  | 'PARTIAL_SUCCESS'
  | 'FAILED'
  | 'CANCELLED'

export interface TierAScrapeJobItem {
  league_key: string
  status: 'SUCCESS' | 'FAILED' | 'SKIPPED_PROVIDER_ABORT'
  competition?: string
  saved_teams?: number
  n_teams?: number
  snapshot_count?: number
  code?: string
  message?: string
  reason?: string
}

export interface TierAScrapeJob {
  id: number
  job_type: 'TIER_A_TEAM_STATS'
  scope_type: string
  scope_key: string | null
  mode: string
  status: TierAScrapeJobStatus
  total_items: number
  processed_items: number
  success_count: number
  failed_count: number
  skipped_count: number
  progress_percent: number
  payload_json: { provider?: string; league_keys?: string[] } | null
  result_json: { provider?: string; items?: TierAScrapeJobItem[] } | null
  error_summary: string | null
  deduplicated?: boolean
}

const TERMINAL_STATUSES = new Set<TierAScrapeJobStatus>([
  'SUCCESS',
  'PARTIAL_SUCCESS',
  'FAILED',
  'CANCELLED',
])

let pollTimer: ReturnType<typeof setTimeout> | null = null
let resumePromise: Promise<void> | null = null

export const useTierAScrapeJob = () => {
  const config = useRuntimeConfig()
  const job = useState<TierAScrapeJob | null>('tier-a-scrape-job', () => null)
  const queueing = useState<boolean>('tier-a-scrape-job-queueing', () => false)
  const error = useState<string | null>('tier-a-scrape-job-error', () => null)
  const { refresh: refreshCoverage } = useTierACoverage()

  const active = computed(() => (
    job.value != null && !TERMINAL_STATUSES.has(job.value.status)
  ))
  const items = computed(() => job.value?.result_json?.items ?? [])
  const retryLeagueKeys = computed(() => {
    if (!job.value || !TERMINAL_STATUSES.has(job.value.status)) return []
    const results = new Map(items.value.map(item => [item.league_key, item.status]))
    return (job.value.payload_json?.league_keys ?? []).filter(
      leagueKey => results.get(leagueKey) !== 'SUCCESS',
    )
  })

  function stopPolling() {
    if (pollTimer != null) {
      clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  function schedulePoll() {
    stopPolling()
    if (!active.value || import.meta.server) return
    pollTimer = setTimeout(() => {
      void refreshJob()
    }, 2000)
  }

  async function applyJob(nextJob: TierAScrapeJob) {
    const previousProcessed = job.value?.id === nextJob.id
      ? job.value.processed_items
      : -1
    const previousStatus = job.value?.id === nextJob.id
      ? job.value.status
      : null
    job.value = nextJob
    error.value = null

    const reachedTerminal = TERMINAL_STATUSES.has(nextJob.status)
      && previousStatus !== nextJob.status
    if (nextJob.processed_items > previousProcessed || reachedTerminal) {
      await refreshCoverage()
    }
    if (reachedTerminal) stopPolling()
  }

  async function refreshJob() {
    if (!job.value) return
    try {
      const nextJob = await $fetch<TierAScrapeJob>(`/scrape/jobs/${job.value.id}`, {
        baseURL: config.public.apiBase,
      })
      await applyJob(nextJob)
    } catch (requestError) {
      error.value = readApiError(requestError, 'Status job Tier A gagal dimuat').message
    } finally {
      schedulePoll()
    }
  }

  async function queue(leagueKeys?: string[]) {
    if (queueing.value) return job.value
    queueing.value = true
    error.value = null
    try {
      const nextJob = await $fetch<TierAScrapeJob>(
        '/scrape/whoscored/team-stats/jobs',
        {
          baseURL: config.public.apiBase,
          method: 'POST',
          body: leagueKeys === undefined ? {} : { league_keys: leagueKeys },
        },
      )
      await applyJob(nextJob)
      if (active.value) await refreshJob()
      return nextJob
    } catch (requestError) {
      const detail = readApiError(requestError, 'Job scrape Tier A gagal dibuat')
      error.value = `${detail.code}: ${detail.message}`
      throw requestError
    } finally {
      queueing.value = false
    }
  }

  async function resumeLatest() {
    if (resumePromise) return resumePromise
    resumePromise = (async () => {
      try {
        const response = await $fetch<{ items: TierAScrapeJob[] }>('/scrape/jobs', {
          baseURL: config.public.apiBase,
          query: { job_type: 'TIER_A_TEAM_STATS', limit: 1 },
        })
        const latest = response.items[0]
        if (latest) {
          await applyJob(latest)
          schedulePoll()
        }
      } catch (requestError) {
        error.value = readApiError(requestError, 'Job Tier A terakhir gagal dimuat').message
      } finally {
        resumePromise = null
      }
    })()
    return resumePromise
  }

  async function cancel() {
    if (!job.value || !active.value) return
    const cancelled = await $fetch<TierAScrapeJob>(`/scrape/jobs/${job.value.id}/cancel`, {
      baseURL: config.public.apiBase,
      method: 'POST',
    })
    await applyJob(cancelled)
  }

  async function retryFailed() {
    if (!retryLeagueKeys.value.length) return null
    return queue([...retryLeagueKeys.value])
  }

  function resultForLeague(leagueKey: string) {
    return items.value.find(item => item.league_key === leagueKey)
  }

  function leagueIsQueued(leagueKey: string) {
    return active.value && Boolean(job.value?.payload_json?.league_keys?.includes(leagueKey))
  }

  onMounted(() => {
    void resumeLatest()
  })

  return {
    job,
    active,
    queueing,
    error,
    items,
    retryLeagueKeys,
    queue,
    queueAll: () => queue(),
    cancel,
    retryFailed,
    refreshJob,
    resumeLatest,
    resultForLeague,
    leagueIsQueued,
  }
}
