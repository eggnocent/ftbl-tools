export interface MatchParams {
  league?: string
  status?: string
  days_ahead?: number
  days_from?: number
  hour_from?: number | null
  hour_to?: number | null
}

export interface Prediction {
  type: string
  prediction: string
  line?: number | null
  confidence?: number
  is_value_bet?: boolean
}

export interface BestBet {
  market: string
  selection: string
  line?: number | null
  confidence: number | null
  net_expected_value?: number | null
  independent_contract?: boolean
  odds?: number | null
}

export interface SuppressedBestBet {
  candidate?: BestBet | null
  blocking_reason_codes?: string[]
}

export interface Match {
  id: number
  home_team: string
  away_team: string
  match_date: string
  league: string
  status: string
  home_score?: number | null
  away_score?: number | null
  predictions?: Prediction[]
  best_bet?: BestBet | null
  best_bet_suppressed?: SuppressedBestBet | null
}

export const useMatches = (params: Ref<MatchParams> | ComputedRef<MatchParams>) => {
  const config = useRuntimeConfig()

  return useAsyncData(
    'matches',
    () =>
      $fetch<Match[]>('/matches', {
        baseURL: config.public.apiBase,
        query: params.value,
      }),
    { watch: [params], server: false }
  )
}
