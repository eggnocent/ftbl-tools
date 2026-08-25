export type TierACoverageStatus = 'ready' | 'partial' | 'stale' | 'missing'
export type TierASeasonMode = 'split' | 'calendar'

export interface TierALeagueCoverage {
  league_key: string
  name: string
  country: string
  continent: 'europe' | 'americas'
  season_mode: TierASeasonMode
  target_season: string
  latest_provider_season: string | null
  raw_team_rows: number
  logical_team_count: number
  provider_team_count: number
  ws_complete_count: number
  identity_unmapped: number
  identity_conflicts: number
  duplicate_logical_rows: number
  merged_redirect_missing: number
  coverage_pct: number
  last_scraped: string | null
  status: TierACoverageStatus
}

export interface TierACoverageResponse {
  tier: 'A'
  provider: 'whoscored'
  total: number
  leagues: TierALeagueCoverage[]
}

export const useTierACoverage = () => {
  const config = useRuntimeConfig()

  return useAsyncData<TierACoverageResponse>(
    'tier-a-coverage',
    () => $fetch<TierACoverageResponse>('/tiers/A/coverage', {
      baseURL: config.public.apiBase,
    }),
    { server: false },
  )
}
