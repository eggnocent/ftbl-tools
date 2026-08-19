<script setup lang="ts">
import {
  ArrowLeft,
  RefreshCw,
  Zap,
  Users,
  TrendingUp,
  DollarSign,
  Clock,
  AlertCircle,
  CheckCircle2,
  XCircle,
  ChevronRight,
  Loader2,
  RotateCcw,
  BookOpen,
  User2,
  Star,
  Shield,
  Swords,
  Send,
  BarChart3,
} from 'lucide-vue-next'

// ─── Types ────────────────────────────────────────────────────────────────────

interface Prediction {
  type: string
  prediction: string
  line?: number | null
  confidence?: number
  odds?: number | null
  is_value_bet?: boolean
  value_bet_edge?: number | null
  is_gated?: boolean
}

interface BestBet {
  market: string
  selection: string
  line?: number | null
  confidence: number
  odds?: number | null
}

interface SuppressedBestBet {
  candidate?: BestBet | null
  blocking_reason_codes?: string[]
}

interface PredictionRequiredAction {
  code: string
  label: string
  blocking_level?: string
  endpoint?: string | null
  after_success?: string
}

interface PredictionReadiness {
  ready_for_probability_model: boolean
  ready_for_market_selection: boolean
  ready_for_value_bet: boolean
  ready_for_persist: boolean
  reason_codes: string[]
  blocking_reason_codes?: string[]
  advisory_reason_codes?: string[]
  selection_status?: 'ACTIVE' | 'SUPPRESSED' | 'NO_CANDIDATE' | string
  candidate_market?: string | null
  required_action_codes?: string[]
  required_actions?: PredictionRequiredAction[]
  note?: string | null
}

interface BacktestMarket {
  predicted: string
  confidence?: number | null
  correct: boolean | null
}

interface BacktestResult {
  actual_score: string
  actual_1x2: string
  actual_total: number
  actual_btts: boolean
  markets: Record<string, BacktestMarket>
  correct: number
  evaluable: number
  accuracy_pct: number | null
}

interface MatchDetail {
  id: number
  home_team: string
  away_team: string
  match_date: string
  league: string
  status: string
  home_score?: number | null
  away_score?: number | null
  home_canonical_team_id?: number | null
  away_canonical_team_id?: number | null
  predictions: Prediction[]
  best_bet?: BestBet | null
  best_bet_suppressed?: SuppressedBestBet | null
  prediction_readiness?: PredictionReadiness | null
  backtest?: BacktestResult | null
}

interface TeamStats {
  team_name: string
  league: string
  matches_played?: number | null
  // Goals
  avg_goals_for?: number | null
  avg_goals_against?: number | null
  goals_for?: number | null
  goals_against?: number | null
  avg_goals_for?: number | null
  clean_sheets?: number | null
  clean_sheet_pct?: number | null
  form?: string | null
  ppda?: number | null
  // xG season
  xg_per_match?: number | null
  xga_per_match?: number | null
  // xG last 5
  xg_last5?: number | null
  xga_last5?: number | null
  goals_for_last5?: number | null
  goals_against_last5?: number | null
  // xG venue split
  xg_home_pm?: number | null
  xga_home_pm?: number | null
  xg_away_pm?: number | null
  xga_away_pm?: number | null
  // Sofascore team stats
  sc_avg_rating?: number | null
  sc_assists_pm?: number | null
  avg_possession?: number | null
  avg_shots?: number | null
  avg_shots_on_target?: number | null
  sc_shots_off_target_pm?: number | null
  sc_blocked_shots_pm?: number | null
  sc_big_chances_pm?: number | null
  big_chances_created_pm?: number | null
  big_chances_missed_pm?: number | null
  dribbles_pm?: number | null
  avg_corners?: number | null
  sc_free_kicks_pm?: number | null
  sc_hit_woodwork?: number | null
  sc_fast_breaks?: number | null
  // Gol breakdown
  sc_penalty_goals?: number | null
  sc_penalties_taken?: number | null
  sc_free_kick_goals?: number | null
  sc_free_kick_shots?: number | null
  sc_goals_inside_box?: number | null
  sc_shots_inside_box?: number | null
  sc_goals_outside_box?: number | null
  sc_shots_outside_box?: number | null
  sc_left_foot_goals?: number | null
  sc_right_foot_goals?: number | null
  sc_headed_goals?: number | null
  // Umpan
  accurate_passes_pct?: number | null
  sc_own_half_passes_pm?: number | null
  sc_own_half_passes_pct?: number | null
  sc_opp_half_passes_pm?: number | null
  sc_opp_half_passes_pct?: number | null
  sc_long_balls_pm?: number | null
  sc_long_balls_pct?: number | null
  sc_crosses_pm?: number | null
  sc_crosses_pct?: number | null
  // Pertahanan
  tackles_pm?: number | null
  interceptions_pm?: number | null
  clearances_pm?: number | null
  sc_saves_pm?: number | null
  sc_ball_recovery_pm?: number | null
  sc_errors_leading_to_shot?: number | null
  sc_errors_leading_to_goal?: number | null
  sc_penalties_committed?: number | null
  sc_penalty_goals_conceded?: number | null
  sc_clearances_off_line?: number | null
  sc_last_man_tackles?: number | null
  // Duel & lainnya
  sc_duels_won_pm?: number | null
  sc_duels_won_pct?: number | null
  sc_ground_duels_won_pm?: number | null
  sc_ground_duels_won_pct?: number | null
  sc_aerial_duels_won_pm?: number | null
  sc_aerial_duels_won_pct?: number | null
  sc_possession_lost_pm?: number | null
  fouls_pm?: number | null
  avg_yellow_cards?: number | null
  avg_red_cards?: number | null
  sc_offsides_pm?: number | null
  sc_throw_ins_pm?: number | null
  sc_goal_kicks_pm?: number | null
}

interface H2HEvent {
  match_date: string
  home_team: string
  away_team: string
  home_score?: number | null
  away_score?: number | null
  competition?: string
  status?: string
}

interface H2HData {
  home_wins?: number
  draws?: number
  away_wins?: number
  events?: H2HEvent[]
  home_form?: H2HEvent[]
  away_form?: H2HEvent[]
}

interface LineupPlayer {
  name: string
  position?: string
  number?: number | null
  fotmob_player_id?: string | null
}

interface MissingPlayer {
  name: string
  type?: string  // 'missing' | 'doubtful' | 'injury' | 'suspension'
  reason?: string
}

interface Lineup {
  sofascore_event_id?: string
  home_formation?: string
  away_formation?: string
  home_starting?: LineupPlayer[]
  away_starting?: LineupPlayer[]
  home_missing?: MissingPlayer[]
  away_missing?: MissingPlayer[]
  home_manager?: string
  away_manager?: string
  h2h?: H2HData
  scraped_at?: string | null
}

interface OddsSummaryH2H {
  home: number; draw: number; away: number
  implied_home: number; implied_draw: number; implied_away: number
  vig_pct?: number; count?: number
}

interface OddsSummaryLine {
  line: number; over: number; under: number
  implied_over: number; implied_under: number
}

interface OddsSummarySpread {
  line: number; home: number; away: number
  implied_home: number; implied_away: number
}

interface OddsSummaryBtts {
  home_odds: number; away_odds: number
  implied_yes: number; implied_no: number
}

interface OddsSummaryOu {
  line: number; over: number; under: number
  implied_over: number; implied_under: number
}

interface OddsSummary {
  h2h?: OddsSummaryH2H
  h2h_ht?: OddsSummaryH2H
  totals?: OddsSummaryLine
  totals_lines?: OddsSummaryLine[]
  spreads?: OddsSummarySpread
  spreads_lines?: OddsSummarySpread[]
  btts?: OddsSummaryBtts
  double_chance?: { '1X'?: number; '12'?: number; X2?: number }
  dnb?: { home: number; away: number }
  cards_ou?: OddsSummaryOu
  corners_ou?: OddsSummaryOu
  first_to_score?: { home?: number; away?: number; no_goal?: number }
  fetched_at?: string | null
  bookmaker_count?: number
}

interface ValueBet {
  type: string
  value: string
  confidence?: number
  implied_prob?: number
  edge_pct?: number
}

interface OddsData {
  odds: unknown[]
  summary?: OddsSummary | null
  value_bets: ValueBet[]
}

interface OddsRefreshResponse {
  match_id: number
  status: 'SUCCESS' | 'FAILED' | 'SKIPPED'
  bookmaker: string
  latest_snapshot_at?: string | null
  markets?: string[]
  rows_inserted?: number
  reason?: string
}

interface OuLadderEntry { line: number; over: number; under: number; implied_over: number; implied_under: number }
interface AhLadderEntry { line: number; home: number; away: number; implied_home: number; implied_away: number }
interface EuLineEntry { line: number; home?: number; draw?: number; away?: number; label: string; source: string }

interface GraphOddsSummary {
  status: string
  bookmaker: string
  latest_snapshot_at?: string | null
  markets_available?: string[]
  markets?: {
    '1x2'?: { home?: number; draw?: number; away?: number; overround?: number }
    over_under?: {
      over_2_5?: number; under_2_5?: number; main_line?: number
      ladder?: OuLadderEntry[]
    }
    btts?: { yes?: number; no?: number }
    asian_handicap?: {
      main_line?: number; home?: number; away?: number
      implied_home?: number; implied_away?: number
      lines?: number[]; ladder?: AhLadderEntry[]
    }
    eu_handicap?: { lines?: EuLineEntry[] }
    double_chance?: { '1x'?: number; '12'?: number; x2?: number }
  }
}

interface DataSummary {
  match_id: string
  home_team: string
  away_team: string
  fifa_ranking?: {
    home?: { rank?: number; points?: number; rank_change?: number }
    away?: { rank?: number; points?: number; rank_change?: number }
    ranking_gap?: number
    points_gap?: number
    source?: string
  }
  history_context?: {
    status: string
    source?: string
    home_last5_count?: number
    away_last5_count?: number
    previous_meetings_count?: number
    validation_status?: string
  }
  manager_context?: {
    status: string
    home?: { manager_name?: string; fotmob_manager_id?: string; profile_available?: boolean }
    away?: { manager_name?: string; fotmob_manager_id?: string; profile_available?: boolean }
  }
  odds?: GraphOddsSummary
}

interface HistoryFormRow {
  order?: number
  date?: string | null
  competition?: string | null
  opponent_name: string
  venue_side?: string | null
  team_score?: number | null
  opponent_score?: number | null
  result?: string | null
}

interface HistoryMeetingRow {
  order?: number
  date?: string | null
  competition?: string | null
  home_team_name: string
  away_team_name: string
  home_score?: number | null
  away_score?: number | null
  is_neutral?: boolean | null
}

interface HistoryContext {
  status: string
  source?: string
  validation_status?: string
  counts?: { home_recent_form?: number; away_recent_form?: number; previous_meetings?: number }
  recent_form?: { home?: HistoryFormRow[]; away?: HistoryFormRow[] }
  previous_meetings?: HistoryMeetingRow[]
}

interface GraphLineupPlayer {
  fotmob_player_id?: string | null
  player_name: string
  shirt_number?: string | null
  position?: string | null
  position_label?: string | null
  lineup_role?: string
  rating?: number | null
  minutes_played?: number | null
  reason?: string | null            // injured/suspended: 'injury' | 'suspension'
  expected_return?: string | null   // mis. 'Early August 2026'
}

interface GraphLineupSide {
  team_name: string
  formation?: string | null
  manager_name?: string | null
  starters?: GraphLineupPlayer[]
  substitutes?: GraphLineupPlayer[]
  missing?: GraphLineupPlayer[]
}

interface GraphLineup {
  status: string
  source?: string
  fotmob_match_id?: string | null
  counts?: { total_players?: number; starters?: number; substitutes?: number; home_players?: number; away_players?: number }
  home?: GraphLineupSide
  away?: GraphLineupSide
}

interface GraphPlayerStat {
  fotmob_player_id: string
  player_name: string
  side: 'home' | 'away'
  starter?: boolean | null
  substitute?: boolean | null
  in_lineup?: boolean
  position?: string | null
  rating?: number | null
  minutes_played?: number | null
  goals?: number | null
  assists?: number | null
  xg?: number | null
  xa?: number | null
  passes?: number | null
  pass_accuracy?: number | null
}

interface GraphPlayerStats {
  status: string
  source?: string
  stats_type?: string
  stats_type_label?: string
  counts?: { rows?: number; players_in_lineup?: number; extra_squad_rows?: number; players_with_rating?: number; players_with_minutes?: number }
  home?: GraphPlayerStat[]
  away?: GraphPlayerStat[]
}

interface ManagerContext {
  status: string
  home?: { manager_name?: string; fotmob_manager_id?: string; profile?: Record<string, unknown> }
  away?: { manager_name?: string; fotmob_manager_id?: string; profile?: Record<string, unknown> }
}

interface ScrapeJobStatus {
  id?: number
  status: string
  result_json?: Record<string, unknown> | null
  error_summary?: string | null
}

interface MatchTeamStatisticsSide {
  team_name: string
  canonical_team_id?: number | null
  whoscored_team_id?: string | null
  stats?: Record<string, number | string | null | undefined>
  xg_provenance?: {
    kind?: 'native' | 'estimated' | 'partial_native' | 'unavailable'
    source?: string | null
    season?: string | null
    confidence_haircut?: number | null
  } | null
}

interface AllFieldsField {
  raw_field_name: string
  canonical_field: string
  display_name: string
  home_value: number | null
  away_value: number | null
  source: 'canonical' | 'stats_json' | 'raw_only'
  shown_in_curated_ui: boolean
}

interface AllFieldsGroup {
  category: string
  fields: AllFieldsField[]
}

interface AllFieldsUnmapped {
  raw_field_name: string
  category: string | null
  home_value: number | null
  away_value: number | null
}

interface AllFieldsCoverage {
  field_registry_count: number
  raw_fields_count: number
  canonical_fields_count: number
  displayed_fields: number
  hidden_fields: number
  unmapped_raw: number
  null_fields: number
}

interface AllFieldsPayload {
  groups: AllFieldsGroup[]
  unmapped_raw_fields: AllFieldsUnmapped[]
  null_fields: string[]
  coverage: AllFieldsCoverage
}

interface MatchTeamStatistics {
  match_id: string
  status: string
  source: string
  reason?: string
  home?: MatchTeamStatisticsSide
  away?: MatchTeamStatisticsSide
  metadata?: {
    stage_id?: string | null
    competition?: string | null
    updated_at?: string | null
    field_completeness?: number | null
    field_registry_count?: number | null
    raw_fields_count?: number | null
    canonical_fields_count?: number | null
  }
  all_fields?: AllFieldsPayload | null
}

interface StandingRow {
  position: number
  team_name: string
  points: number
  played: number
}

// ─── Setup ────────────────────────────────────────────────────────────────────

const route = useRoute()
const config = useRuntimeConfig()
const matchId = computed(() => Number(route.params.id))

// ─── Match data ───────────────────────────────────────────────────────────────

const {
  data: match,
  pending: matchPending,
  refresh: refreshMatch,
} = await useAsyncData<MatchDetail>(
  `match-${matchId.value}`,
  () =>
    $fetch<MatchDetail>(`/matches/${matchId.value}`, {
      baseURL: config.public.apiBase,
    }),
  { server: false }
)

// ─── Standings (untuk posisi tim) ─────────────────────────────────────────────

const standings = ref<StandingRow[]>([])

async function fetchStandings() {
  if (!match.value?.league) return
  try {
    const data = await $fetch<StandingRow[]>('/standings', {
      baseURL: config.public.apiBase,
      query: { league: match.value.league },
    })
    standings.value = data ?? []
  } catch {
    // biarkan kosong
  }
}

// ─── Season selection (generate prediksi per musim) ───────────────────────────

const availableSeasons = ref<string[]>([])
const selectedSeason = ref<string | null>(null)

async function fetchSeasons() {
  if (!match.value?.league) return
  try {
    const data = await $fetch<{ seasons: string[]; current: string | null }>(
      '/seasons',
      { baseURL: config.public.apiBase, query: { league: match.value.league } }
    )
    availableSeasons.value = data.seasons ?? []
    // Default = musim berjalan (current) → data terbaru
    selectedSeason.value = data.current ?? data.seasons?.[0] ?? null
  } catch {
    availableSeasons.value = []
  }
}

watch(
  () => match.value?.league,
  (league) => {
    if (league) {
      fetchStandings()
      fetchSeasons()
    }
  },
  { immediate: true }
)

const homePosition = computed(() =>
  standings.value.find((s) => s.team_name === match.value?.home_team)
    ?.position ?? null
)
const awayPosition = computed(() =>
  standings.value.find((s) => s.team_name === match.value?.away_team)
    ?.position ?? null
)

// ─── Tab state ────────────────────────────────────────────────────────────────

const activeTab = ref('prediksi')

// ─── H2H tab state ────────────────────────────────────────────────────────────
const h2hData = ref<any | null>(null)
const h2hLoading = ref(false)
const h2hLoaded = ref(false)
const wsH2hUrl = ref('')
const wsH2hScraping = ref(false)
const wsH2hError = ref<string | null>(null)

async function fetchH2hData() {
  if (!matchId.value) return
  h2hLoading.value = true
  try {
    h2hData.value = await $fetch<any>(`/matches/${matchId.value}/h2h`, {
      baseURL: config.public.apiBase,
    })
  } catch {
    h2hData.value = null
  } finally {
    h2hLoading.value = false
  }
}

async function scrapeWsH2h() {
  if (!wsH2hUrl.value.trim() || !matchId.value) return
  wsH2hScraping.value = true
  wsH2hError.value = null
  try {
    // simpan URL ke match
    await $fetch(`/scrape/whoscored/url/${matchId.value}`, {
      baseURL: config.public.apiBase,
      method: 'POST',
      body: { url: wsH2hUrl.value.trim() },
    })
    // trigger scrape history context
    const res = await $fetch<any>(`/scrape/match/${matchId.value}/history-context`, {
      baseURL: config.public.apiBase,
      method: 'POST',
    })
    // poll sampai selesai
    const jobId = res?.job_id
    if (jobId) {
      let done = false
      for (let i = 0; i < 60 && !done; i++) {
        await new Promise(r => setTimeout(r, 3000))
        const status = await $fetch<any>(`/scrape/jobs/${jobId}`, {
          baseURL: config.public.apiBase,
        }).catch(() => null)
        if (status && ['SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED'].includes(status.status)) {
          done = true
        }
      }
    }
    // refresh h2h
    await fetchH2hData()
    wsH2hUrl.value = ''
  } catch (e: any) {
    wsH2hError.value = e?.data?.detail || 'Gagal scrape WhoScored H2H'
  } finally {
    wsH2hScraping.value = false
  }
}

// ─── Match graph data layer ──────────────────────────────────────────────────

const dataSummary = ref<DataSummary | null>(null)
const historyContext = ref<HistoryContext | null>(null)
const graphLineup = ref<GraphLineup | null>(null)
const graphPlayerStats = ref<GraphPlayerStats | null>(null)
const managerContext = ref<ManagerContext | null>(null)
const teamStatistics = ref<MatchTeamStatistics | null>(null)

// Label source dinamis — Tier A = WhoScored, Tier B/C fallback = Sofascore TeamStats
const teamStatsSourceLabel = computed(() => {
  const src = (teamStatistics.value as { source?: string } | null)?.source
  if (src === 'sofascore_team_stats') return 'Sofascore TeamStats'
  return 'WhoScored TeamStatistics'
})
const estimatedXgLabel = computed(() => {
  const provenance = [teamStatistics.value?.home?.xg_provenance, teamStatistics.value?.away?.xg_provenance]
    .filter((value) => value?.kind === 'estimated')
  if (!provenance.length) return null
  const seasons = [...new Set(provenance.map((value) => value?.season).filter(Boolean))]
  return `Estimated xG · ${seasons.join(' / ')} — baseline non-goal, bukan data native provider.`
})
const wsStatsMode = ref<'summary' | 'all_fields'>('summary')
const allFieldsLoading = ref(false)
const allFieldsError = ref<string | null>(null)
const graphPending = ref(false)
const scrapeAllRunning = ref(false)
const scrapeAllJob = ref<ScrapeJobStatus | null>(null)
const scrapeAllError = ref<string | null>(null)
const scrapeAllNote = ref<string | null>(null)
let scrapeAllPoll: ReturnType<typeof setInterval> | null = null

const terminalJobStatuses = new Set(['SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED'])

async function fetchDataSummary() {
  try {
    dataSummary.value = await $fetch<DataSummary>(
      `/matches/${matchId.value}/data-summary`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    dataSummary.value = null
  }
}

async function fetchHistoryContext() {
  try {
    historyContext.value = await $fetch<HistoryContext>(
      `/matches/${matchId.value}/history-context`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    historyContext.value = null
  }
}

async function fetchGraphLineup() {
  try {
    graphLineup.value = await $fetch<GraphLineup>(
      `/matches/${matchId.value}/lineup`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    graphLineup.value = null
  }
}

async function fetchGraphPlayerStats() {
  try {
    graphPlayerStats.value = await $fetch<GraphPlayerStats>(
      `/matches/${matchId.value}/player-stats`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    graphPlayerStats.value = null
  }
}

async function fetchManagerContext() {
  try {
    managerContext.value = await $fetch<ManagerContext>(
      `/matches/${matchId.value}/manager-context`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    managerContext.value = null
  }
}

async function fetchTeamStatistics() {
  try {
    teamStatistics.value = await $fetch<MatchTeamStatistics>(
      `/matches/${matchId.value}/team-statistics`,
      { baseURL: config.public.apiBase }
    )
    mergeTeamStatisticsXg()
  } catch {
    teamStatistics.value = null
  }
}

async function switchToAllFields() {
  if (wsStatsMode.value === 'all_fields') return
  if (teamStatistics.value?.all_fields) {
    wsStatsMode.value = 'all_fields'
    return
  }
  allFieldsLoading.value = true
  allFieldsError.value = null
  try {
    const data = await $fetch<MatchTeamStatistics>(
      `/matches/${matchId.value}/team-statistics?include_all_fields=true`,
      { baseURL: config.public.apiBase }
    )
    if (teamStatistics.value) {
      teamStatistics.value = { ...teamStatistics.value, all_fields: data.all_fields, metadata: data.metadata }
    } else {
      teamStatistics.value = data
    }
    wsStatsMode.value = 'all_fields'
  } catch (e: unknown) {
    allFieldsError.value = e instanceof Error ? e.message : 'Failed to load all fields'
  } finally {
    allFieldsLoading.value = false
  }
}

function switchToSummary() {
  wsStatsMode.value = 'summary'
}

function mapGraphPlayer(player: GraphLineupPlayer, index: number): LineupPlayer {
  const parsedNumber = player.shirt_number != null ? Number(player.shirt_number) : null
  return {
    name: player.player_name,
    position: player.position ?? player.position_label ?? undefined,
    number: Number.isFinite(parsedNumber) ? parsedNumber : index + 1,
    fotmob_player_id: player.fotmob_player_id ?? null,
  }
}

function mapGraphMissing(player: GraphLineupPlayer): MissingPlayer {
  // reason (graph) = 'injury' | 'suspension' → type; expected_return → reason (teks kembali)
  return {
    name: player.player_name,
    type: player.reason ?? undefined,
    reason: player.expected_return ?? undefined,
  }
}

function mapHistoryFormRow(row: HistoryFormRow, side: 'home' | 'away'): H2HEvent {
  const teamName = side === 'home' ? match.value?.home_team ?? '' : match.value?.away_team ?? ''
  return {
    match_date: row.date ?? '',
    home_team: row.venue_side === 'away' ? row.opponent_name : teamName,
    away_team: row.venue_side === 'away' ? teamName : row.opponent_name,
    home_score: row.venue_side === 'away' ? row.opponent_score ?? null : row.team_score ?? null,
    away_score: row.venue_side === 'away' ? row.team_score ?? null : row.opponent_score ?? null,
    competition: row.competition ?? undefined,
  }
}

function mapGraphDataToLegacyLineup() {
  const h2hRows = historyContext.value?.previous_meetings ?? []
  const homeFormRows = historyContext.value?.recent_form?.home ?? []
  const awayFormRows = historyContext.value?.recent_form?.away ?? []
  const h2hEvents: H2HEvent[] = h2hRows.map((row) => ({
    match_date: row.date ?? '',
    home_team: row.home_team_name,
    away_team: row.away_team_name,
    home_score: row.home_score ?? null,
    away_score: row.away_score ?? null,
    competition: row.competition ?? undefined,
  }))
  const homeWins = h2hEvents.filter((row) => {
    const localHomeIsHome = row.home_team === match.value?.home_team
    const localHomeIsAway = row.away_team === match.value?.home_team
    if (localHomeIsHome) return (row.home_score ?? -1) > (row.away_score ?? -1)
    if (localHomeIsAway) return (row.away_score ?? -1) > (row.home_score ?? -1)
    return false
  }).length
  const awayWins = h2hEvents.filter((row) => {
    const localAwayIsHome = row.home_team === match.value?.away_team
    const localAwayIsAway = row.away_team === match.value?.away_team
    if (localAwayIsHome) return (row.home_score ?? -1) > (row.away_score ?? -1)
    if (localAwayIsAway) return (row.away_score ?? -1) > (row.home_score ?? -1)
    return false
  }).length
  const draws = h2hEvents.filter((row) => row.home_score != null && row.home_score === row.away_score).length

  lineup.value = {
    home_formation: graphLineup.value?.home?.formation ?? undefined,
    away_formation: graphLineup.value?.away?.formation ?? undefined,
    home_starting: graphLineup.value?.home?.starters?.map(mapGraphPlayer) ?? [],
    away_starting: graphLineup.value?.away?.starters?.map(mapGraphPlayer) ?? [],
    home_missing: graphLineup.value?.home?.missing?.map(mapGraphMissing) ?? [],
    away_missing: graphLineup.value?.away?.missing?.map(mapGraphMissing) ?? [],
    home_manager: graphLineup.value?.home?.manager_name ?? managerContext.value?.home?.manager_name,
    away_manager: graphLineup.value?.away?.manager_name ?? managerContext.value?.away?.manager_name,
    h2h: {
      home_wins: homeWins,
      draws,
      away_wins: awayWins,
      events: h2hEvents,
      home_form: homeFormRows.map((row) => mapHistoryFormRow(row, 'home')),
      away_form: awayFormRows.map((row) => mapHistoryFormRow(row, 'away')),
    },
  }
}

async function refreshGraphData() {
  graphPending.value = true
  try {
    await Promise.allSettled([
      fetchDataSummary(),
      fetchHistoryContext(),
      fetchGraphLineup(),
      fetchGraphPlayerStats(),
      fetchManagerContext(),
      fetchTeamStatistics(),
    ])
    mapGraphDataToLegacyLineup()
  } finally {
    graphPending.value = false
  }
}

async function pollScrapeAllJob(jobId: number) {
  try {
    const status = await $fetch<ScrapeJobStatus>(
      `/scrape/jobs/${jobId}`,
      { baseURL: config.public.apiBase }
    )
    scrapeAllJob.value = status
    if (terminalJobStatuses.has(status.status)) {
      if (scrapeAllPoll) clearInterval(scrapeAllPoll)
      scrapeAllPoll = null
      scrapeAllRunning.value = false
      await refreshGraphData()
    }
  } catch (error) {
    scrapeAllError.value = 'Gagal membaca status job scrape.'
    if (scrapeAllPoll) clearInterval(scrapeAllPoll)
    scrapeAllPoll = null
    scrapeAllRunning.value = false
  }
}

async function scrapeAllMatchData() {
  if (scrapeAllRunning.value) return
  scrapeAllRunning.value = true
  scrapeAllError.value = null
  try {
    const queued = await $fetch<{ status: string; job_id?: number; job_type?: string; missing?: string[] }>(
      `/scrape/match/${matchId.value}/all`,
      { baseURL: config.public.apiBase, method: 'POST' }
    )
    scrapeAllJob.value = { id: queued.job_id, status: queued.status, result_json: queued }
    if (!queued.job_id) {
      const q = queued as { mode?: string; note?: string; status: string; missing?: string[] }
      if (q.mode === 'SOFASCORE_FALLBACK') {
        // Liga Tier B/C: flow Sofascore jalan di background — beri feedback lalu
        // refresh data setelah scrape sempat selesai (~20 dtk).
        scrapeAllError.value = null
        scrapeAllNote.value = q.note ?? 'Flow Sofascore (lineup + stats + H2H + odds) dijalankan di background.'
        setTimeout(async () => {
          await refreshGraphData()
          scrapeAllNote.value = null
        }, 20000)
        scrapeAllRunning.value = false
        return
      }
      // Plan tidak READY (mis. MATCH_PROVIDER_MAPPING_REQUIRED) → tak ada job di-queue.
      // Surface alasannya alih-alih diam.
      if (queued.status && queued.status !== 'QUEUED') {
        const miss = queued.missing?.length ? ` — butuh: ${queued.missing.join(', ')}` : ''
        scrapeAllError.value = `Belum bisa scrape: ${queued.status}${miss}`
      }
      scrapeAllRunning.value = false
      await refreshGraphData()
      return
    }
    await pollScrapeAllJob(queued.job_id)
    scrapeAllPoll = setInterval(() => pollScrapeAllJob(queued.job_id!), 4000)
  } catch (error) {
    scrapeAllError.value = 'Scrape all match data gagal dijalankan.'
    scrapeAllRunning.value = false
  }
}

// ─── Team stats ───────────────────────────────────────────────────────────────

const homeStats = ref<TeamStats | null>(null)
const awayStats = ref<TeamStats | null>(null)
const statsPending = ref(false)

// Pilih baris stats paling kaya: skor kelengkapan detail dulu, lalu matches_played.
// Hindari baris kosong (mis. baris "FIFA World Cup" timnas yang belum mulai →
// possession/shots 0) saat tim punya baris kompetisi lain yang penuh datanya.
function pickRichestStats(rows: TeamStats[] | null, teamName?: string): TeamStats | null {
  if (!rows?.length) return null
  // `/stats?team=` mencocokkan SUBSTRING, jadi satu query bisa mengembalikan
  // KLUB BERBEDA: "Fortaleza" (Brasileirão) dan "Fortaleza CEIF" (Liga BetPlay).
  // Tanpa penyaringan nama-persis, pemenangnya ditentukan skor/mp yang bisa
  // seri — lalu jatuh ke urutan baris DB, yaitu kebetulan. Nama persis
  // dimenangkan lebih dulu; substring tetap jadi cadangan supaya varian nama
  // (mis. "Willem II" → "Willem II Tilburg") tetap ketemu.
  const exact = teamName ? rows.filter((r) => r.team_name === teamName) : []
  const pool = exact.length ? exact : rows
  const score = (r: TeamStats) => {
    const fields = [r.avg_possession, r.avg_shots, r.sc_big_chances_pm, r.sc_own_half_passes_pct]
    return fields.filter((v) => v != null && v > 0).length
  }
  return [...pool].sort(
    (a, b) => score(b) - score(a) || (b.matches_played ?? 0) - (a.matches_played ?? 0),
  )[0]
}

// The legacy `/stats` endpoint can have goals/defensive fields while the
// canonical team-statistics endpoint has the best available xG fallback
// (especially for Tier-A domestic cups). Merge only non-null xG fields so the
// comparison cards do not render a misleading blank when the graph payload is
// already available.
function mergeTeamStatisticsXg() {
  for (const [side, current] of [['home', homeStats], ['away', awayStats] ] as const) {
    const provider = teamStatistics.value?.[side]?.stats
    if (!provider || !current.value) continue
    current.value = {
      ...current.value,
      xg_per_match: provider.xg_for ?? current.value.xg_per_match,
      xga_per_match: provider.xg_against ?? current.value.xga_per_match,
      xg_home_pm: provider.xg_home ?? current.value.xg_home_pm,
      xga_home_pm: provider.xga_home ?? current.value.xga_home_pm,
      xg_away_pm: provider.xg_away ?? current.value.xg_away_pm,
      xga_away_pm: provider.xga_away ?? current.value.xga_away_pm,
    }
  }
}

async function fetchTeamStats() {
  if (!match.value) return
  statsPending.value = true
  try {
    // `team=` mencocokkan SUBSTRING — "Fortaleza" menjaring klub Brasil DAN
    // "Fortaleza CEIF" di Kolombia. `canonical_team_id` menyeleksi berbasis
    // identitas sehingga tak ada tebakan; nama tetap dikirim sebagai cadangan
    // untuk baris `matches` yang identitasnya belum terpetakan.
    const [h, a] = await Promise.all([
      $fetch<TeamStats[]>('/stats', {
        baseURL: config.public.apiBase,
        query: {
          team: match.value.home_team,
          canonical_team_id: match.value.home_canonical_team_id ?? undefined,
        },
      }).catch(() => null),
      $fetch<TeamStats[]>('/stats', {
        baseURL: config.public.apiBase,
        query: {
          team: match.value.away_team,
          canonical_team_id: match.value.away_canonical_team_id ?? undefined,
        },
      }).catch(() => null),
    ])
    homeStats.value = pickRichestStats(h, match.value.home_team)
    awayStats.value = pickRichestStats(a, match.value.away_team)
    mergeTeamStatisticsXg()
  } finally {
    statsPending.value = false
  }
}

// ─── Odds ─────────────────────────────────────────────────────────────────────

const oddsData = ref<OddsData | null>(null)
const oddsPending = ref(false)
const oddsScraping = ref(false)
const oddsRefreshError = ref<string | null>(null)

const runtimePredictionReadiness = ref<PredictionReadiness | null>(null)

const predictionReadiness = computed<PredictionReadiness | null>(() =>
  runtimePredictionReadiness.value ?? match.value?.prediction_readiness ?? null
)

const shouldShowMarketReadinessNotice = computed(() => {
  const readiness = predictionReadiness.value
  return Boolean(readiness && readiness.ready_for_market_selection === false)
})

const needsOddsRefresh = computed(() => {
  const readiness = predictionReadiness.value
  const codes = readiness?.required_action_codes ?? readiness?.required_actions?.map((action) => action.code) ?? []
  return codes.includes('REFRESH_1XBET_ODDS')
})

function readinessReasonText(code: string): string {
  const labels: Record<string, string> = {
    ODDS_1XBET_MISSING: 'odds 1xBet belum tersedia',
    ODDS_1XBET_STALE: 'odds 1xBet stale',
    MARKET_1X2_MISSING: 'market 1X2 belum tersedia',
    MARKET_AH_MISSING: 'market Asian Handicap belum tersedia',
    MARKET_OU_MISSING: 'market Over/Under belum tersedia',
    MARKET_BTTS_MISSING: 'market BTTS belum tersedia',
    MARKET_DC_MISSING: 'market Double Chance belum tersedia',
    MARKET_EU_HANDICAP_MISSING: 'market EU Handicap belum tersedia',
    IDENTITY_CANONICAL_MISSING: 'identitas canonical tim belum valid',
    MODEL_PROBABILITY_MISSING: 'probabilitas model belum tersedia',
    ODDS_1XBET_INVALID: 'odds 1xBet tidak valid',
    AUDIT_FAIL: 'kelengkapan graph audit terbatas',
    READINESS_UNAVAILABLE: 'status readiness belum tersedia',
    READINESS_EVALUATION_FAILED: 'validasi kesiapan taruhan gagal',
    PLAYER_POST_KICKOFF_BLOCKED: 'player feature diblokir guard post-kickoff',
    DRY_RUN: 'dry-run',
  }
  return labels[code] ?? code
}

async function fetchPredictionReadiness() {
  try {
    const data = await $fetch<{ prediction_readiness: PredictionReadiness }>(
      `/matches/${matchId.value}/prediction-readiness`,
      { baseURL: config.public.apiBase }
    )
    runtimePredictionReadiness.value = data.prediction_readiness
  } catch {
    runtimePredictionReadiness.value = match.value?.prediction_readiness ?? null
  }
}

async function fetchOdds() {
  oddsPending.value = true
  try {
    await fetchDataSummary()
    await fetchPredictionReadiness()
  } catch {
    dataSummary.value = null
  } finally {
    oddsPending.value = false
  }
}

async function scrapeOdds() {
  if (oddsScraping.value) return
  if (!needsOddsRefresh.value) {
    oddsRefreshError.value = null
    await Promise.allSettled([
      fetchDataSummary(),
      fetchPredictionReadiness(),
    ])
    return
  }
  oddsScraping.value = true
  oddsRefreshError.value = null
  try {
    const res = await $fetch<OddsRefreshResponse>(
      `/scrape/match/${matchId.value}/odds`,
      { baseURL: config.public.apiBase, method: 'POST' }
    )
    if (res.status !== 'SUCCESS' && res.status !== 'SKIPPED') {
      oddsRefreshError.value = res.reason ?? 'Odds 1xBet tidak ditemukan'
    }
    await Promise.allSettled([
      refreshMatch(),
      fetchDataSummary(),
      fetchPredictionReadiness(),
    ])
  } catch (error: any) {
    oddsRefreshError.value = error?.data?.detail ?? 'Refresh odds 1xBet gagal'
  } finally {
    oddsScraping.value = false
  }
}

// ─── Lineup ───────────────────────────────────────────────────────────────────

const lineup = ref<Lineup | null>(null)
const lineupPending = ref(false)
const lineupScraping = ref(false)
const lineupScrapeError = ref<string | null>(null)
let lineupScrapePoll: ReturnType<typeof setInterval> | null = null

async function fetchLineup() {
  lineupPending.value = true
  try {
    await Promise.allSettled([
      fetchGraphLineup(),
      fetchGraphPlayerStats(),
      fetchManagerContext(),
      fetchHistoryContext(),
      fetchDataSummary(),
    ])
    mapGraphDataToLegacyLineup()
  } catch {
    lineup.value = null
  } finally {
    lineupPending.value = false
  }
}

async function pollLineupScrapeJob(jobId: number) {
  try {
    const status = await $fetch<ScrapeJobStatus>(
      `/scrape/jobs/${jobId}`,
      { baseURL: config.public.apiBase }
    )
    if (terminalJobStatuses.has(status.status)) {
      if (lineupScrapePoll) clearInterval(lineupScrapePoll)
      lineupScrapePoll = null
      lineupScraping.value = false
      await fetchLineup()
    }
  } catch {
    lineupScrapeError.value = 'Gagal membaca status job refresh lineup.'
    if (lineupScrapePoll) clearInterval(lineupScrapePoll)
    lineupScrapePoll = null
    lineupScraping.value = false
  }
}

async function scrapeLineup() {
  if (lineupScraping.value) return
  lineupScraping.value = true
  lineupScrapeError.value = null
  try {
    // Tombol "Scrape All Match Data" → jalur /all (FotMob-first: autoresolve
    // team-ID + graph lineup/H2H/form). Dulu /lineup-and-stats → fallback
    // Sofascore (Portland Timbers 23221 nyasar ke Sofascore walau MLS/FotMob ada).
    const queued = await $fetch<{ status: string; job_id?: number; mode?: string; note?: string }>(
      `/scrape/match/${matchId.value}/all`,
      { method: 'POST', baseURL: config.public.apiBase }
    )
    if (!queued.job_id) {
      if (queued.mode === 'SOFASCORE_FALLBACK') {
        // Tier B/C: lineup di-scrape via Sofascore di background → tunggu lalu refresh.
        lineupScrapeError.value = queued.note ?? 'Lineup di-scrape via Sofascore (background)…'
        setTimeout(async () => {
          await refreshGraphData()
          await fetchLineup()
          lineupScrapeError.value = null
          lineupScraping.value = false
        }, 20000)
        return
      }
      lineupScrapeError.value = queued.status || 'Gagal memulai refresh lineup.'
      lineupScraping.value = false
      return
    }
    lineupScrapePoll = setInterval(() => pollLineupScrapeJob(queued.job_id!), 3000)
  } catch {
    lineupScrapeError.value = 'Refresh lineup gagal dijalankan.'
    lineupScraping.value = false
  }
}

// ─── Prediksi ─────────────────────────────────────────────────────────────────

const { isLoading, taskStatus, streamLog, error: predictError, predict } =
  usePrediction()

const elapsedSeconds = computed(() => taskStatus.value?.elapsed_seconds ?? 0)
const elapsedFormatted = computed(() => {
  const s = elapsedSeconds.value
  if (s < 60) return `${s}s`
  return `${Math.floor(s / 60)}m ${s % 60}s`
})

const hasPredictions = computed(
  () => (match.value?.predictions?.length ?? 0) > 0
)

const MARKET_ORDER = ['1x2', 'asian_handicap', 'over_under', 'btts', 'eu_handicap', 'double_chance']
const TYPE_LABELS: Record<string, string> = {
  '1x2': '1X2',
  asian_handicap: 'Asian Handicap',
  over_under: 'Over/Under',
  btts: 'BTTS',
  eu_handicap: 'EU Handicap',
  double_chance: 'Double Chance',
}

// Label ramah utk selection double chance (1X/X2/12)
const DC_LABELS: Record<string, string> = {
  '1X': '1X (Home/Seri)',
  'X2': 'X2 (Seri/Away)',
  '12': '12 (Home/Away)',
}

// Semantik garis EU Handicap — tak bisa ditebak dari angkanya (beda dari AH:
// EU itu 3-arah, seri SETELAH handicap = kalah, tidak ada refund/push).
// Garis 0 di-RETIRE 2026-07-28 (bet 1x2 yang dilabeli ulang: probabilitas, harga,
// dan settlement-nya identik market 1X2) — label dipertahankan agar baris historis
// tetap terbaca jujur, termasuk peringatan bahwa "EU 0" di bandar riil = DNB.
function euLineHint(line: number | string | null | undefined): string {
  if (line == null) return ''
  const v = typeof line === 'number' ? line : parseFloat(String(line))
  if (Number.isNaN(v)) return ''
  if (v === 1) return '· menang atau seri'
  if (v === 0) return '· menang outright (≡ 1X2; garis pensiun)'
  if (v === -1) return '· menang ≥2 gol'
  if (v === -2) return '· menang ≥3 gol'
  return ''
}

const sortedPredictions = computed(() => {
  if (!match.value?.predictions) return []
  return [...match.value.predictions].sort(
    (a, b) => MARKET_ORDER.indexOf(a.type) - MARKET_ORDER.indexOf(b.type)
  )
})

async function runPredict() {
  await predict(matchId.value, async () => {
    await refreshMatch()
    await fetchPredictionReadiness()
    // Auto-generate analisis AI atas prediksi BARU (force → regen vs cache lama).
    // Non-blocking: kegagalan analisis tak menggagalkan flow predict.
    generateAiAnalysis(true).catch(() => {})
  }, selectedSeason.value)
}

// ─── Analisis AI (OpenAI) atas hasil prediksi ─────────────────────────────────
interface AiSuggestion {
  market: string; label: string; selection: string
  rationale: string; caveat: string; edge_pp: number | null; confidence_pct: number
  odds?: number | null
  data_quality_tier?: 'low' | 'medium' | 'high' | 'unknown' | string
  data_quality_warning?: boolean
  data_quality_issues?: string[]
  // "pasar" = edge vs kuotasi bandar; "baseline" = vs baseline tim (BTTS); null = tak diketahui
  edge_source?: 'pasar' | 'baseline' | null
}
interface AiConsensus {
  sources: Record<string, string>
  agreement: { direction: string; team: string; count: number; total: number; unanimous: boolean } | null
  n_dir_sources?: number; insufficient_sources?: boolean
}
interface AiAnalysis {
  analysis: string; suggestion: AiSuggestion | null
  has_best_bet: boolean; consensus?: AiConsensus | null; is_nt?: boolean
  data_quality?: { tier?: string; issues?: string[] }
  recommendation_status?: 'MODEL_PRIMARY' | 'AI_FALLBACK' | 'BLOCKED' | 'NO_RECOMMENDATION' | string
  prediction_readiness?: Pick<PredictionReadiness, 'blocking_reason_codes' | 'advisory_reason_codes' | 'selection_status'>
  generated_at?: string; model?: string
  cached?: boolean; stale?: boolean
}
const aiAnalysis = ref<AiAnalysis | null>(null)
const aiLoading = ref(false)
const aiError = ref<string | null>(null)

async function fetchAiAnalysis() {
  if (!matchId.value) return
  try {
    const res = await $fetch<{ available: boolean; analysis: AiAnalysis | null }>(
      `/predict/${matchId.value}/analysis`,
      { baseURL: config.public.apiBase },
    )
    aiAnalysis.value = res.available ? res.analysis : null
  } catch {
    aiAnalysis.value = null
  }
}

async function generateAiAnalysis(force = false) {
  if (!matchId.value || aiLoading.value) return
  aiLoading.value = true
  aiError.value = null
  try {
    aiAnalysis.value = await $fetch<AiAnalysis>(
      `/predict/${matchId.value}/analysis`,
      { baseURL: config.public.apiBase, method: 'POST', query: { force } },
    )
  } catch (e: any) {
    aiError.value = e?.data?.detail || 'Gagal membuat analisis AI.'
  } finally {
    aiLoading.value = false
  }
}

// auto-ambil cache saat prediksi tersedia (GET saja — tidak auto-generate)
watch(() => match.value?.predictions?.length, (n) => {
  if (n && !aiAnalysis.value) fetchAiAnalysis()
}, { immediate: true })

// ─── Tab lazy loading ─────────────────────────────────────────────────────────

const statsLoaded = ref(false)
const oddsLoaded = ref(false)
const lineupLoaded = ref(false)

// Re-build lineup whenever manager data or graphLineup resolves (could race)
watch([graphLineup, managerContext], () => {
  if (graphLineup.value && lineup.value) {
    mapGraphDataToLegacyLineup()
  }
})

watch(activeTab, (tab) => {
  if (tab === 'statistik' && !statsLoaded.value) {
    statsLoaded.value = true
    // `refreshGraphData()` hanya memuat sumber graph (data-summary, history,
    // player-stats, team-statistics). Tabel perbandingan statistik tim di tab
    // ini dibaca dari `homeStats`/`awayStats`, yang HANYA diisi
    // `fetchTeamStats()` (endpoint `/stats`). Pemanggilannya hilang di commit
    // aacd81a saat UI di-rebind ke sumber graph, sehingga sejak itu seluruh
    // baris xG/Gol/PPDA menampilkan "—" untuk SEMUA match.
    refreshGraphData()
    fetchTeamStats()
  }
  if (tab === 'odds' && !oddsLoaded.value) {
    oddsLoaded.value = true
    fetchOdds()
  }
  if ((tab === 'lineup' || tab === 'h2h') && !lineupLoaded.value) {
    lineupLoaded.value = true
    fetchLineup()
  }
  if (tab === 'h2h' && !h2hLoaded.value) {
    h2hLoaded.value = true
    fetchH2hData()
  }
  if (tab === 'players' && !wsStatsLoaded.value) {
    wsStatsLoaded.value = true
    fetchWsStats()
  }
})

// ─── Date helpers ─────────────────────────────────────────────────────────────

function formatDate(dateStr: string): string {
  const d = new Date(dateStr)
  return d.toLocaleDateString('id-ID', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

function formatTime(dateStr: string): string {
  return new Date(dateStr).toLocaleTimeString('id-ID', {
    hour: '2-digit',
    minute: '2-digit',
  })
}

function formatShortDate(dateStr: string): string {
  return new Date(dateStr).toLocaleDateString('id-ID', {
    day: '2-digit',
    month: '2-digit',
    year: '2-digit',
  })
}

// ─── Stat helpers ─────────────────────────────────────────────────────────────

// Untuk tiap metric: return { homeVal, awayVal, homeWins }
function statComparison(
  homeVal: number | null | undefined,
  awayVal: number | null | undefined,
  lowerIsBetter = false
): { homeWins: boolean; awayWins: boolean } {
  if (homeVal == null || awayVal == null) {
    return { homeWins: false, awayWins: false }
  }
  if (lowerIsBetter) {
    return { homeWins: homeVal < awayVal, awayWins: awayVal < homeVal }
  }
  return { homeWins: homeVal > awayVal, awayWins: awayVal > homeVal }
}

// Bar width sebagai persentase dari total
function barWidth(
  val: number | null | undefined,
  other: number | null | undefined
): string {
  if (val == null || other == null) return '50%'
  const total = val + other
  if (total === 0) return '50%'
  return `${Math.round((val / total) * 100)}%`
}

function formChars(form: string | null | undefined): string[] {
  if (!form) return []
  return form.toUpperCase().slice(-5).split('')
}

function formColorClass(char: string): string {
  if (char === 'W') return 'bg-green-400'
  if (char === 'D') return 'bg-amber-400'
  return 'bg-red-400'
}

function formatStat(
  val: number | null | undefined,
  digits = 2
): string {
  if (val == null) return '—'
  return val.toFixed(digits)
}

function formatGraphMetric(val: number | string | null | undefined, digits = 2): string {
  if (val == null || val === '') return '—'
  const num = Number(val)
  if (!Number.isFinite(num)) return String(val)
  return num.toFixed(digits).replace(/\.?0+$/, '')
}

function teamStatValue(side: 'home' | 'away', key: string): number | string | null | undefined {
  return teamStatistics.value?.[side]?.stats?.[key]
}

function teamStatRows(items: { label: string; key: string; digits?: number }[]) {
  return items.map((item) => ({
    ...item,
    home: teamStatValue('home', item.key),
    away: teamStatValue('away', item.key),
  }))
}

// ─── Odds helpers ─────────────────────────────────────────────────────────────

function impliedPct(odds: number | undefined): string {
  if (!odds || odds <= 0) return '—'
  return `${Math.round((1 / odds) * 100)}%`
}

function valueBetColorClass(edge: number): string {
  if (edge >= 0.15) return 'text-emerald-600'
  if (edge >= 0.1) return 'text-amber-500'
  return 'text-[#5478FF]'
}

function impliedFromOdds(odds: number | undefined | null): number {
  if (!odds || odds <= 0) return 0
  return 1 / odds
}

const graphOdds = computed(() => dataSummary.value?.odds ?? null)

const oddsSummary = computed<OddsSummary | null>(() => {
  const graph = graphOdds.value
  if (!graph || ['NOT_AVAILABLE', 'INVALID'].includes(graph.status)) return null
  const markets = graph.markets ?? {}
  const oneXTwo = markets['1x2']
  const overUnder = markets.over_under
  const btts = markets.btts
  const doubleChance = markets.double_chance as Record<string, number | undefined> | undefined
  const summary: OddsSummary = {
    fetched_at: graph.latest_snapshot_at ?? null,
    bookmaker_count: 1,
  }
  if (oneXTwo?.home && oneXTwo.draw && oneXTwo.away) {
    summary.h2h = {
      home: oneXTwo.home,
      draw: oneXTwo.draw,
      away: oneXTwo.away,
      implied_home: impliedFromOdds(oneXTwo.home),
      implied_draw: impliedFromOdds(oneXTwo.draw),
      implied_away: impliedFromOdds(oneXTwo.away),
      vig_pct: oneXTwo.overround != null ? Math.round((oneXTwo.overround - 1) * 1000) / 10 : undefined,
      count: 1,
    }
  }
  // Over/Under: use full ladder if available, else single line
  const ouLadder = overUnder?.ladder
  if (ouLadder?.length) {
    summary.totals_lines = ouLadder.map(t => ({
      line: t.line, over: t.over, under: t.under,
      implied_over: t.implied_over, implied_under: t.implied_under,
    }))
  } else if (overUnder?.over_2_5 && overUnder.under_2_5) {
    summary.totals_lines = [{
      line: 2.5,
      over: overUnder.over_2_5,
      under: overUnder.under_2_5,
      implied_over: impliedFromOdds(overUnder.over_2_5),
      implied_under: impliedFromOdds(overUnder.under_2_5),
    }]
  }

  // Asian Handicap: full ladder
  const ahData = markets.asian_handicap
  if (ahData?.ladder?.length) {
    summary.spreads_lines = ahData.ladder.map(t => ({
      line: t.line, home: t.home, away: t.away,
      implied_home: t.implied_home, implied_away: t.implied_away,
    }))
    const mainAh = ahData.ladder.find(t => t.line === ahData.main_line) ?? ahData.ladder[0]
    if (mainAh) {
      summary.spreads = {
        line: mainAh.line, home: mainAh.home, away: mainAh.away,
        implied_home: mainAh.implied_home, implied_away: mainAh.implied_away,
      }
    }
  }

  if (btts?.yes && btts.no) {
    summary.btts = {
      home_odds: btts.yes,
      away_odds: btts.no,
      implied_yes: impliedFromOdds(btts.yes),
      implied_no: impliedFromOdds(btts.no),
    }
  }
  if (doubleChance) {
    summary.double_chance = {
      '1X': doubleChance['1X'] ?? doubleChance['1x'],
      '12': doubleChance['12'],
      X2: doubleChance.X2 ?? doubleChance.x2,
    }
  }
  return summary.h2h || summary.totals_lines || summary.spreads_lines || summary.btts || summary.double_chance ? summary : null
})

// ─── Prediction display helpers ───────────────────────────────────────────────

const OUTCOME_COLORS: Record<string, string> = {
  home: 'bg-[#5478FF]/15 text-[#111FA2]',
  away: 'bg-[#53CBF3]/20 text-[#0a5f80]',
  draw: 'bg-muted text-muted-foreground',
  over: 'bg-emerald-100 text-emerald-800',
  under: 'bg-rose-100 text-rose-700',
  yes: 'bg-emerald-100 text-emerald-800',
  no: 'bg-rose-100 text-rose-700',
}

function outcomeClass(prediction: string): string {
  const key = prediction?.toLowerCase() ?? ''
  return OUTCOME_COLORS[key] ?? 'bg-muted text-muted-foreground'
}

function formatLine(line: number | null | undefined): string {
  if (line == null) return ''
  const sign = line > 0 ? '+' : ''
  return ` ${sign}${line}`
}

function formatConfidencePct(conf: number | undefined): string {
  if (conf == null) return '—'
  const v = conf > 1 ? conf : conf * 100
  return `${Math.round(v)}%`
}

// best_bet market label
function bestBetMarketLabel(market: string): string {
  return TYPE_LABELS[market] ?? market.toUpperCase()
}

// ─── WhoScored / Player Stats ─────────────────────────────────────────────────

interface PlayerStat {
  player_id: number
  player_name: string
  team_name: string
  position: string | null
  age: number | null
  source: string | null
  appearances: number | null
  minutes: number | null
  goals: number | null
  assists: number | null
  avg_rating: number | null
  yellow_cards: number | null
  red_cards: number | null
  shots_pg: number | null
  key_passes_pg: number | null
  dribbles_pg: number | null
  tackles_pg: number | null
  pass_accuracy: number | null
  xg_pg: number | null
  xg_total: number | null
}

interface PlayerStatsData {
  match_id: number
  home_team: string
  away_team: string
  home: PlayerStat[]
  away: PlayerStat[]
}

// Player detail sheet (klik pemain di lineup → halaman detail ala FotMob)
const playerDetailOpen = ref(false)
const playerDetailName = ref<string | null>(null)
const playerDetailTeam = ref<string | null>(null)
const playerDetailFotmobId = ref<string | null>(null)
const playerDetailGraphStats = ref<GraphPlayerStat | null>(null)

const allGraphPlayerStats = computed<GraphPlayerStat[]>(() => [
  ...(graphPlayerStats.value?.home ?? []),
  ...(graphPlayerStats.value?.away ?? []),
])

const playerStatsByFotmobId = computed(() => {
  const map = new Map<string, GraphPlayerStat>()
  for (const player of allGraphPlayerStats.value) {
    if (player.fotmob_player_id != null) {
      map.set(String(player.fotmob_player_id), player)
    }
  }
  return map
})

const graphLineupPlayers = computed<LineupPlayer[]>(() => [
  ...(lineup.value?.home_starting ?? []),
  ...(lineup.value?.away_starting ?? []),
])

const lineupStatsDebug = computed(() => {
  const lineupIds = graphLineupPlayers.value
    .map((player) => player.fotmob_player_id)
    .filter((id): id is string => id != null && String(id).length > 0)
  const joined = lineupIds.filter((id) => playerStatsByFotmobId.value.has(String(id))).length
  return {
    lineupPlayers: graphLineupPlayers.value.length,
    playerStatsRows: graphPlayerStats.value?.counts?.rows ?? allGraphPlayerStats.value.length,
    joinedLineupStats: joined,
    missingLineupStats: Math.max(0, lineupIds.length - joined),
    statsType: graphPlayerStats.value?.stats_type ?? '—',
    availableStatsIdsSample: allGraphPlayerStats.value.slice(0, 8).map((player) => String(player.fotmob_player_id)),
  }
})

function findGraphPlayerStats(name: string, team: string, fotmobPlayerId?: string | null): GraphPlayerStat | null {
  if (fotmobPlayerId != null) {
    const byId = playerStatsByFotmobId.value.get(String(fotmobPlayerId))
    if (byId) return byId
  }
  const expectedSide = team === match.value?.home_team ? 'home' : team === match.value?.away_team ? 'away' : null
  return allGraphPlayerStats.value.find((player) =>
    player.player_name === name && (!expectedSide || player.side === expectedSide)
  ) ?? null
}

// Stats per-match (FotMobMatchPlayerStats) utk pemain lineup — lookup by-id
// (semua row per-match ada di lineup). Dipakai badge rating inline di lineup card.
function pmStat(fotmobPlayerId?: string | null): GraphPlayerStat | null {
  return fotmobPlayerId != null ? (playerStatsByFotmobId.value.get(String(fotmobPlayerId)) ?? null) : null
}

function ratingBadgeCls(r?: number | null): string {
  if (r == null) return ''
  if (r >= 7.5) return 'bg-emerald-100 text-emerald-700'
  if (r >= 6.8) return 'bg-[#5478FF]/10 text-[#5478FF]'
  if (r >= 6.0) return 'bg-amber-100 text-amber-700'
  return 'bg-rose-100 text-rose-600'
}

function openPlayerDetail(name: string, team: string, fotmobPlayerId?: string | null) {
  if (!name) return
  playerDetailName.value = name
  playerDetailTeam.value = team
  playerDetailFotmobId.value = fotmobPlayerId ?? null
  playerDetailGraphStats.value = findGraphPlayerStats(name, team, fotmobPlayerId)
  if (!playerDetailGraphStats.value && import.meta.dev) {
    console.debug('Missing player stat', {
      player_name: name,
      lineup_fotmob_player_id: fotmobPlayerId ?? null,
      available_stats_ids_sample: lineupStatsDebug.value.availableStatsIdsSample,
    })
  }
  playerDetailOpen.value = true
}

const playerStatsData   = ref<PlayerStatsData | null>(null)
const playerStatsLoaded = ref(false)
const playerStatsScraping = ref(false)
const playerStatsDone     = ref(false)
let playerStatsPoll: ReturnType<typeof setInterval> | null = null

async function fetchPlayerStats() {
  try {
    const data = await $fetch<PlayerStatsData>(
      `/players/match/${matchId.value}`,
      { baseURL: config.public.apiBase }
    )
    playerStatsData.value = data
  } catch {
    playerStatsData.value = null
  }
}

// ─── WhoScored team stats ──────────────────────────────────────────────────────

interface WsTeamStats {
  competition: string
  scope: string
  team_id: number | null
  apps: number | null
  rating: number | null
  // Summary
  goals_pm: number | null
  yellow_pm: number | null
  red_pm: number | null
  shots_pm: number | null
  aerial_won_pm: number | null
  possession: number | null     // fraction 0–1
  pass_pct: number | null       // fraction 0–1
  // Defensive
  tackle_pm: number | null
  interception_pm: number | null
  fouls_pm: number | null
  offside_given_pm: number | null
  shots_conceded_pm: number | null
  // Offensive
  shots_on_target_pm: number | null
  dribble_won_pm: number | null
  foul_given_pm: number | null
  // xG For
  xg_total: number | null
  xg_pm: number | null
  xg_per_shot_for: number | null
  shots_for_total: number | null
  goals_excl_own_total: number | null
  xg_diff_for: number | null
  // xGA
  xga_total: number | null
  xga_pm: number | null
  xga_per_shot_against: number | null
  shots_against_total: number | null
  goals_conceded_total: number | null
  xg_diff_against: number | null
  // Derived
  shot_on_target_rate: number | null
  goals_for_minus_xg_total: number | null
  goals_for_minus_xg_pm: number | null
  goals_against_minus_xga_total: number | null
  goals_against_minus_xga_pm: number | null
  field_completeness: number | null
}

interface WsStatsResponse {
  match_id: number
  home_team: string
  away_team: string
  home_ws: string
  away_ws: string
  home: WsTeamStats | null
  away: WsTeamStats | null
  scraped_at: string | null
  sources: string[]
  error?: string
}

const wsStats = ref<WsStatsResponse | null>(null)
const wsStatsLoaded = ref(false)

async function fetchWsStats() {
  try {
    wsStats.value = await $fetch<WsStatsResponse>(
      `/match/${matchId.value}/ws-stats`,
      { baseURL: config.public.apiBase }
    )
  } catch {
    wsStats.value = null
  }
}

async function scrapePlayerStats() {
  if (playerStatsScraping.value) return
  playerStatsScraping.value = true
  playerStatsDone.value = false
  try {
    const res = await $fetch<{ task_id: string }>(
      `/scrape/players/match/${matchId.value}`,
      { baseURL: config.public.apiBase, method: 'POST' }
    )
    let attempts = 0
    playerStatsPoll = setInterval(async () => {
      attempts++
      try {
        const st = await $fetch<{ status: string }>(
          `/scrape/players/task/${res.task_id}`,
          { baseURL: config.public.apiBase }
        )
        if (st.status === 'done' || st.status === 'error' || attempts >= 60) {
          clearInterval(playerStatsPoll!)
          playerStatsPoll = null
          playerStatsScraping.value = false
          if (st.status === 'done') {
            playerStatsDone.value = true
            await fetchPlayerStats()
          }
        }
      } catch { /* continue */ }
    }, 5000)
  } catch {
    playerStatsScraping.value = false
  }
}

// Active player tab within the players section
const playerTeamTab = ref<'home' | 'away'>('home')
const playerStatTab = ref<'summary' | 'attack' | 'defense' | 'passing'>('summary')

// ─── Backtest ─────────────────────────────────────────────────────────────────

const backtestLoading = ref(false)
const backtestError   = ref<string | null>(null)

async function runBacktest() {
  if (backtestLoading.value) return
  backtestLoading.value = true
  backtestError.value = null
  try {
    const res = await $fetch<{ task_id: string }>(
      `/predict/${matchId.value}`,
      {
        baseURL: config.public.apiBase,
        method: 'POST',
        query: selectedSeason.value
          ? { backtest: true, season: selectedSeason.value }
          : { backtest: true },
      }
    )
    let attempts = 0
    const poll = setInterval(async () => {
      attempts++
      try {
        const st = await $fetch<{ status: string; error?: string }>(
          `/predict/task/${res.task_id}`,
          { baseURL: config.public.apiBase }
        )
        if (st.status === 'done' || st.status === 'error' || attempts >= 30) {
          clearInterval(poll)
          backtestLoading.value = false
          if (st.status === 'error') backtestError.value = st.error ?? 'Backtest gagal'
          else await refreshMatch()
        }
      } catch { /* continue */ }
    }, 10000)
  } catch (e: unknown) {
    backtestLoading.value = false
    backtestError.value = e instanceof Error ? e.message : 'Backtest gagal'
  }
}

// ─── Tour: auto switch tab via reactive state ──────────────────────────────────
const { requestedTab } = useTour()
watch(requestedTab, (tab) => {
  if (tab) activeTab.value = tab
}, { immediate: true })

onMounted(() => {
  refreshGraphData()
  fetchPredictionReadiness()
})

onUnmounted(() => {
  if (playerStatsPoll)   clearInterval(playerStatsPoll)
  if (scrapeAllPoll) clearInterval(scrapeAllPoll)
  if (lineupScrapePoll) clearInterval(lineupScrapePoll)
})

</script>

<template>
  <div class="min-h-screen bg-background">
    <!-- ── Loading state ── -->
    <div
      v-if="matchPending"
      class="flex flex-col items-center justify-center min-h-[60vh] gap-4"
    >
      <Loader2 class="w-8 h-8 animate-spin text-muted-foreground" />
      <p class="text-sm text-muted-foreground">Memuat data pertandingan…</p>
    </div>

    <!-- ── Not found ── -->
    <div
      v-else-if="!match"
      class="flex flex-col items-center justify-center min-h-[60vh] gap-3"
    >
      <AlertCircle class="w-10 h-10 text-muted-foreground" />
      <p class="text-muted-foreground">Pertandingan tidak ditemukan.</p>
      <NuxtLink to="/" class="text-sm text-[#5478FF] hover:underline">
        Kembali ke Dashboard
      </NuxtLink>
    </div>

    <!-- ── Main content ── -->
    <template v-else>
      <!-- ════════════════════════════════════════
           HEADER — sticky, di atas tabs
      ════════════════════════════════════════ -->
      <div class="bg-card border-b border-border sticky top-0 z-10">
        <div class="px-8 pt-5 pb-0">
          <!-- Row 1: back + meta -->
          <div class="flex items-center justify-between mb-5">
            <NuxtLink
              to="/"
              class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground transition-colors"
            >
              <ArrowLeft class="w-4 h-4" />
              Kembali
            </NuxtLink>

            <div class="flex items-center gap-2">
              <button
                class="flex items-center gap-1.5 text-xs font-semibold px-3 py-1.5 rounded-lg transition-colors"
                :class="scrapeAllRunning ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#5478FF]/10 text-[#111FA2] hover:bg-[#5478FF]/20'"
                :disabled="scrapeAllRunning"
                @click="scrapeAllMatchData"
              >
                <Loader2 v-if="scrapeAllRunning" class="w-3.5 h-3.5 animate-spin" />
                <RefreshCw v-else class="w-3.5 h-3.5" />
                {{ scrapeAllRunning ? 'Scraping...' : 'Scrape All Match Data' }}
              </button>

              <!-- Status chip -->
              <span
                :class="[
                  'text-xs font-medium px-2.5 py-1 rounded-full',
                  match.status === 'finished'
                    ? 'bg-muted text-muted-foreground'
                    : match.status === 'in_progress'
                    ? 'bg-green-100 text-green-700'
                    : 'bg-[#53CBF3]/20 text-[#0a5f80]',
                ]"
              >
                <template v-if="match.status === 'in_progress'">
                  <span class="inline-flex items-center gap-1.5">
                    <span class="relative flex h-1.5 w-1.5">
                      <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-75" />
                      <span class="relative inline-flex rounded-full h-1.5 w-1.5 bg-green-500" />
                    </span>
                    Live
                  </span>
                </template>
                <template v-else-if="match.status === 'finished'">
                  Selesai
                </template>
                <template v-else>
                  {{ formatDate(match.match_date) }} · {{ formatTime(match.match_date) }}
                </template>
              </span>

              <!-- Liga badge -->
              <span class="text-xs px-2.5 py-1 rounded-full bg-muted text-muted-foreground">
                {{ match.league }}
              </span>
            </div>
          </div>

          <!-- Row 2: Teams + Score -->
          <div class="grid grid-cols-3 items-center gap-4 pb-5">
            <!-- Home -->
            <div class="text-right space-y-1">
              <p class="text-xl font-bold leading-tight">{{ match.home_team }}</p>
              <p
                v-if="homePosition"
                class="text-xs text-muted-foreground"
              >
                #{{ homePosition }} &middot; {{ match.league }}
              </p>
            </div>

            <!-- Score / VS -->
            <div class="text-center">
              <template
                v-if="match.home_score != null && match.away_score != null"
              >
                <p class="text-4xl font-extrabold tabular-nums tracking-tight">
                  {{ match.home_score }}
                  <span class="text-muted-foreground mx-1">–</span>
                  {{ match.away_score }}
                </p>
              </template>
              <template v-else>
                <p class="text-2xl font-semibold text-muted-foreground">vs</p>
              </template>
            </div>

            <!-- Away -->
            <div class="text-left space-y-1">
              <p class="text-xl font-bold leading-tight">{{ match.away_team }}</p>
              <p
                v-if="awayPosition"
                class="text-xs text-muted-foreground"
              >
                #{{ awayPosition }} &middot; {{ match.league }}
              </p>
            </div>
          </div>

          <!-- Row 3: Tabs -->
          <div class="flex gap-0 border-t border-border -mx-8 px-8">
            <button
              v-for="tab in [
                { key: 'prediksi', label: 'Prediksi', icon: Zap },
                { key: 'statistik', label: 'Statistik', icon: TrendingUp },
                { key: 'odds', label: 'Odds', icon: DollarSign },
                { key: 'lineup', label: 'Lineup', icon: Users },
                { key: 'h2h', label: 'H2H', icon: Clock },
                { key: 'players', label: 'Stats Tim', icon: BarChart3 },
              ]"
              :key="tab.key"
              :class="[
                'flex items-center gap-1.5 px-4 py-3 text-sm font-medium border-b-2 transition-colors',
                activeTab === tab.key
                  ? 'border-[#5478FF] text-[#5478FF]'
                  : 'border-transparent text-muted-foreground hover:text-foreground',
              ]"
              @click="activeTab = tab.key"
            >
              <component :is="tab.icon" class="w-4 h-4" />
              {{ tab.label }}
            </button>
          </div>

          <div
            v-if="scrapeAllJob || scrapeAllError"
            class="-mx-8 px-8 py-3 border-t border-border bg-muted/20"
          >
            <div class="flex items-center justify-between gap-4 text-xs">
              <div class="flex items-center gap-3 flex-wrap">
                <span class="font-semibold text-foreground">Scrape job</span>
                <span
                  :class="[
                    'px-2 py-0.5 rounded-md font-semibold',
                    scrapeAllJob?.status === 'SUCCESS' ? 'bg-emerald-100 text-emerald-700' :
                    scrapeAllJob?.status === 'PARTIAL_SUCCESS' ? 'bg-amber-100 text-amber-700' :
                    scrapeAllJob?.status === 'FAILED' ? 'bg-rose-100 text-rose-700' :
                    'bg-muted text-muted-foreground',
                  ]"
                >
                  {{ scrapeAllJob?.status ?? 'ERROR' }}
                </span>
                <span v-if="scrapeAllJob?.id" class="text-muted-foreground">#{{ scrapeAllJob.id }}</span>
                <span v-if="scrapeAllError" class="text-rose-600">{{ scrapeAllError }}</span>
                <span v-else-if="scrapeAllNote" class="text-sky-700">{{ scrapeAllNote }}</span>
                <span v-else-if="scrapeAllJob?.error_summary" class="text-rose-600">{{ scrapeAllJob.error_summary }}</span>
              </div>
              <div class="hidden lg:flex items-center gap-2 text-muted-foreground">
                <span>Provider mapping</span>
                <span>History context</span>
                <span>Lineup</span>
                <span>Player stats</span>
                <span>Manager</span>
                <span>Odds</span>
                <span>Final audit</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- ════════════════════════════════════════
           TAB CONTENT AREA
      ════════════════════════════════════════ -->
      <div class="p-8 max-w-5xl mx-auto">

        <!-- ┌─────────────────────────────────────┐
             │  TAB 1: PREDIKSI                    │
             └─────────────────────────────────────┘ -->
        <div v-if="activeTab === 'prediksi'" data-tour="prediksi-section" class="space-y-6">
          <div
            v-if="shouldShowMarketReadinessNotice"
            class="rounded-xl border border-amber-200 bg-amber-50 p-5 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between"
          >
            <div class="flex items-start gap-3">
              <AlertCircle class="w-5 h-5 text-amber-600 shrink-0 mt-0.5" />
              <div class="space-y-1">
                <p class="font-semibold text-amber-900">
                  Best Bet ditahan sampai data inti taruhan siap.
                </p>
                <div class="flex flex-wrap gap-1.5">
                  <span
                    v-for="reason in predictionReadiness?.blocking_reason_codes ?? predictionReadiness?.reason_codes ?? []"
                    :key="reason"
                    class="px-2 py-0.5 rounded-md bg-white/70 text-[11px] font-semibold text-amber-800"
                  >
                    {{ readinessReasonText(reason) }}
                  </span>
                </div>
                <p v-if="oddsRefreshError" class="text-xs text-rose-600">{{ oddsRefreshError }}</p>
              </div>
            </div>
            <button
              v-if="needsOddsRefresh"
              class="inline-flex items-center justify-center gap-2 px-4 py-2 rounded-lg text-sm font-semibold transition-colors disabled:opacity-50"
              :class="oddsScraping ? 'bg-muted text-muted-foreground' : 'bg-amber-600 text-white hover:bg-amber-700'"
              :disabled="oddsScraping"
              @click="scrapeOdds"
            >
              <Loader2 v-if="oddsScraping" class="w-4 h-4 animate-spin" />
              <RefreshCw v-else class="w-4 h-4" />
              {{ oddsScraping ? 'Refreshing…' : 'Refresh 1xBet Odds' }}
            </button>
          </div>

          <!-- State: loading prediksi -->
          <div
            v-if="isLoading"
            class="bg-card rounded-2xl border border-border p-8 flex flex-col items-center gap-5"
          >
            <div class="flex items-center gap-3">
              <Loader2 class="w-5 h-5 animate-spin text-[#5478FF]" />
              <span class="font-semibold">Generating prediksi…</span>
              <span class="text-muted-foreground text-sm tabular-nums">
                {{ elapsedFormatted }}
              </span>
            </div>

            <!-- Stream log -->
            <div
              v-if="streamLog.length"
              class="w-full max-h-48 overflow-y-auto rounded-xl bg-muted/50 border border-border p-4 font-mono text-xs text-muted-foreground space-y-0.5"
            >
              <p v-for="(line, i) in streamLog" :key="i">{{ line }}</p>
            </div>
          </div>

          <!-- State: error predict -->
          <div
            v-else-if="predictError"
            class="bg-red-50 dark:bg-red-900/10 rounded-2xl border border-red-200 dark:border-red-800 p-6 flex items-start gap-3"
          >
            <XCircle class="w-5 h-5 text-red-500 shrink-0 mt-0.5" />
            <div>
              <p class="font-semibold text-red-600 dark:text-red-400">Prediksi gagal</p>
              <p class="text-sm text-red-500 mt-1">{{ predictError }}</p>
            </div>
          </div>

          <!-- State: belum ada prediksi -->
          <template v-else-if="!hasPredictions">
            <div class="bg-card rounded-2xl border border-border p-12 flex flex-col items-center gap-6 text-center">
              <div class="w-16 h-16 rounded-full bg-[#5478FF]/10 flex items-center justify-center">
                <Zap class="w-7 h-7 text-[#5478FF]" />
              </div>
              <div class="space-y-1">
                <p class="font-semibold text-lg">Belum ada prediksi</p>
                <p class="text-sm text-muted-foreground">
                  Generate prediksi menggunakan model AI untuk pertandingan ini
                </p>
              </div>
              <!-- Pilihan musim data (default: musim berjalan / terbaru) -->
              <div v-if="availableSeasons.length" class="flex items-center gap-2 text-sm">
                <span class="text-muted-foreground">Musim data:</span>
                <select
                  v-model="selectedSeason"
                  class="px-3 py-1.5 rounded-lg border border-border bg-card text-foreground text-sm font-medium focus:outline-none focus:ring-2 focus:ring-[#5478FF]/40"
                >
                  <option v-for="s in availableSeasons" :key="s" :value="s">{{ s }}</option>
                </select>
              </div>
              <button
                data-tour="predict-btn"
                class="px-6 py-3 rounded-xl font-semibold text-white transition-opacity hover:opacity-90 active:scale-95 disabled:opacity-50 disabled:cursor-not-allowed"
                :class="backtestLoading ? 'bg-[#111FA2]/70' : 'bg-[#111FA2] hover:bg-[#0d1880]'"
                :disabled="backtestLoading"
                @click="match.status === 'finished' ? runBacktest() : runPredict()"
              >
                <span v-if="backtestLoading" class="flex items-center gap-2">
                  <Loader2 class="w-4 h-4 animate-spin" />
                  Generating...
                </span>
                <span v-else>Generate Prediksi</span>
              </button>
            </div>
          </template>

          <!-- State: sudah ada prediksi -->
          <template v-else>
            <!-- Best Bet card -->
            <div
              v-if="match.best_bet && !shouldShowMarketReadinessNotice"
              class="rounded-2xl border p-6 space-y-4 bg-[#5478FF]/5 border border-[#5478FF]/20"
            >
              <p class="text-xs font-semibold uppercase tracking-wider text-[#5478FF]">
                Best Bet
              </p>

              <div class="flex items-start justify-between gap-4 flex-wrap">
                <div class="space-y-1">
                  <p class="text-xs text-muted-foreground font-medium">
                    {{ bestBetMarketLabel(match.best_bet.market) }}
                  </p>
                  <p class="text-2xl font-bold capitalize">
                    {{ match.best_bet.selection }}
                    <span v-if="match.best_bet.line != null" class="text-muted-foreground">
                      {{ formatLine(match.best_bet.line) }}
                    </span>
                  </p>
                </div>

                <div class="flex gap-6">
                  <div class="text-right">
                    <p class="text-xs text-muted-foreground mb-0.5">Odds</p>
                    <p
                      class="text-xl font-bold tabular-nums"
                      :class="match.best_bet.odds ? 'text-foreground' : 'text-muted-foreground'"
                    >
                      {{ match.best_bet.odds?.toFixed(2) ?? '—' }}
                    </p>
                  </div>
                  <div class="text-right">
                    <p class="text-xs text-muted-foreground mb-0.5">Kepercayaan</p>
                    <p class="text-xl font-bold text-[#5478FF]">
                      {{ formatConfidencePct(match.best_bet.confidence) }}
                    </p>
                  </div>
                </div>
              </div>

              <ConfidenceBar :value="match.best_bet.confidence" :show-label="false" />
            </div>

            <div
              v-else-if="match.best_bet_suppressed?.candidate"
              class="rounded-2xl border border-amber-200 bg-amber-50 p-6 space-y-3"
            >
              <p class="text-xs font-semibold uppercase tracking-wider text-amber-700">
                Best Bet Ditahan
              </p>
              <p class="text-sm text-amber-900">
                Kandidat {{ bestBetMarketLabel(match.best_bet_suppressed.candidate.market) }}
                <span class="font-semibold">{{ match.best_bet_suppressed.candidate.selection }}</span>
                tidak aktif sampai blokir data inti terselesaikan.
              </p>
              <div class="flex flex-wrap gap-1.5">
                <span
                  v-for="reason in match.best_bet_suppressed.blocking_reason_codes ?? []"
                  :key="reason"
                  class="px-2 py-0.5 rounded-md bg-white/70 text-[11px] font-semibold text-amber-800"
                >
                  {{ readinessReasonText(reason) }}
                </span>
              </div>
            </div>

            <!-- Market breakdown grid -->
            <div>
              <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-4">
                Semua Market
              </p>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                <div
                  v-for="pred in sortedPredictions"
                  :key="pred.type"
                  class="bg-card rounded-2xl border border-border p-5 space-y-3"
                >
                  <div class="flex items-center justify-between">
                    <span class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                      {{ TYPE_LABELS[pred.type] ?? pred.type }}
                    </span>
                    <div class="flex items-center gap-1.5">
                      <span
                        v-if="pred.is_gated"
                        class="px-2 py-0.5 rounded-md text-[10px] font-bold bg-red-100 text-red-700"
                        title="NO BET: arah/probabilitas tetap ditampilkan untuk audit, tetapi market ini sengaja dikecualikan dari Best Bet dan value bet. 52% adalah sentinel gate, bukan estimasi terkalibrasi. Detail di reasoning."
                      >
                        ⛔ NO BET
                      </span>
                      <span
                        v-if="pred.is_value_bet"
                        class="px-2 py-0.5 rounded-md text-[10px] font-bold bg-emerald-100 text-emerald-700"
                      >
                        VALUE +{{ pred.value_bet_edge != null ? Math.round(pred.value_bet_edge * 100) : '?' }}%
                      </span>
                    </div>
                  </div>

                  <div class="flex items-center justify-between gap-3">
                    <span
                      :class="[
                        'px-3 py-1 rounded-lg text-sm font-semibold capitalize',
                        outcomeClass(pred.prediction),
                      ]"
                    >
                      {{ pred.type === 'double_chance' ? (DC_LABELS[pred.prediction] ?? pred.prediction) : pred.prediction }}
                      <span v-if="pred.line != null">{{ formatLine(pred.line) }}</span>
                    </span>
                    <!-- EU handicap: semantik garis tak jelas dari angkanya sendiri
                         (beda dari AH). Garis 0 di-retire 2026-07-28 — labelnya
                         disimpan supaya baris historis tetap terbaca jujur. -->
                    <span
                      v-if="pred.type === 'eu_handicap' && euLineHint(pred.line) "
                      class="text-[11px] text-muted-foreground"
                    >{{ euLineHint(pred.line) }}</span>
                    <div class="text-right">
                      <p class="text-xs text-muted-foreground">Odds</p>
                      <p class="text-sm font-semibold tabular-nums">
                        {{ pred.odds?.toFixed(2) ?? '—' }}
                      </p>
                    </div>
                  </div>

                  <div class="space-y-1">
                    <div class="flex items-center justify-between">
                      <span class="text-xs text-muted-foreground">Kepercayaan</span>
                      <span class="text-xs font-semibold tabular-nums">
                        {{ formatConfidencePct(pred.confidence) }}
                      </span>
                    </div>
                    <ConfidenceBar
                      v-if="pred.confidence != null"
                      :value="pred.confidence"
                    />
                  </div>
                </div>
              </div>
            </div>

            <!-- Analisis AI (OpenAI) -->
            <div class="rounded-2xl border border-border bg-card p-5 space-y-3">
              <div class="flex items-center justify-between gap-2">
                <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  ✨ Analisis AI
                </p>
                <button
                  v-if="aiAnalysis"
                  class="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground px-2.5 py-1 rounded-lg hover:bg-muted transition-colors disabled:opacity-50"
                  :disabled="aiLoading"
                  @click="generateAiAnalysis(true)"
                >
                  <Loader2 v-if="aiLoading" class="w-3.5 h-3.5 animate-spin" />
                  <RefreshCw v-else class="w-3.5 h-3.5" />
                  Perbarui
                </button>
              </div>

              <!-- Belum ada analisis → tombol generate -->
              <div v-if="!aiAnalysis && !aiLoading" class="space-y-2">
                <p class="text-sm text-muted-foreground">
                  Minta AI memberi narasi pendukung; AI hanya menjadi fallback jika Best Bet model tidak tersedia.
                </p>
                <button
                  class="flex items-center gap-1.5 text-sm font-medium px-3 py-1.5 rounded-lg bg-[#5478FF]/10 text-[#5478FF] hover:bg-[#5478FF]/20 transition-colors"
                  @click="generateAiAnalysis(false)"
                >
                  ✨ Buat Analisis AI
                </button>
              </div>

              <!-- Loading -->
              <div v-else-if="aiLoading && !aiAnalysis" class="flex items-center gap-2 text-sm text-muted-foreground py-2">
                <Loader2 class="w-4 h-4 animate-spin" /> Menganalisis hasil prediksi…
              </div>

              <!-- Hasil analisis -->
              <template v-if="aiAnalysis">
                <p
                  v-if="aiAnalysis.stale"
                  class="text-[11px] text-amber-600 bg-amber-50 rounded-md px-2 py-1"
                >
                  ⚠ Prediksi sudah berubah sejak analisis ini dibuat — klik "Perbarui".
                </p>
                <p class="text-sm leading-relaxed text-foreground whitespace-pre-line">
                  {{ aiAnalysis.analysis }}
                </p>

                <!-- Konsensus arah — badge HANYA bila ≥2 sumber arah (lihat FIX #2
                     di ai_analysis_service: dulu 1 sumber pun dilabeli "unanimous") -->
                <div v-if="aiAnalysis.consensus?.sources" class="flex items-center gap-2 flex-wrap text-xs">
                  <span class="text-muted-foreground">Konsensus arah:</span>
                  <span
                    v-if="aiAnalysis.consensus.agreement"
                    class="px-2 py-0.5 rounded-md font-semibold"
                    :class="aiAnalysis.consensus.agreement.unanimous ? 'bg-emerald-100 text-emerald-700' : 'bg-amber-100 text-amber-700'"
                  >
                    {{ aiAnalysis.consensus.agreement.count }}/{{ aiAnalysis.consensus.agreement.total }} → {{ aiAnalysis.consensus.agreement.team }}
                  </span>
                  <span v-else class="px-2 py-0.5 rounded-md font-medium bg-muted text-muted-foreground">
                    tak tersedia · {{ aiAnalysis.consensus.n_dir_sources ?? 0 }} sumber arah
                  </span>
                  <span class="text-muted-foreground">({{ Object.entries(aiAnalysis.consensus.sources).map(([k,v]) => `${k}: ${v}`).join(' · ') }})</span>
                </div>

              <div
                v-if="aiAnalysis.recommendation_status === 'MODEL_PRIMARY'"
                class="rounded-xl border border-[#5478FF]/20 bg-[#5478FF]/5 p-4 text-xs text-[#3656C9]"
              >
                Best Bet model adalah rekomendasi utama. Analis AI hanya memberikan narasi pendukung.
              </div>

              <!-- AI fallback hanya muncul jika Best Bet model tidak tersedia. -->
              <div
                v-if="aiAnalysis.recommendation_status === 'BLOCKED'"
                class="rounded-xl border border-amber-200 bg-amber-50 p-4 text-xs text-amber-800"
              >
                Analis AI tidak memberi Best Bet karena market selection diblokir:
                {{ (aiAnalysis.prediction_readiness?.blocking_reason_codes || []).map(readinessReasonText).join(' · ') || 'data inti taruhan belum siap' }}.
              </div>

              <div
                v-if="aiAnalysis.recommendation_status === 'AI_FALLBACK' && aiAnalysis.suggestion"
                class="rounded-xl border border-[#5478FF]/20 bg-[#5478FF]/5 p-4 space-y-1.5"
              >
                  <p class="text-[11px] font-semibold uppercase tracking-wider text-[#5478FF]">
                    Best Bet Analis AI · Fallback
                  </p>
                  <div class="flex items-center gap-2 flex-wrap">
                    <span class="text-xs text-muted-foreground">{{ aiAnalysis.suggestion.label }}</span>
                    <span class="px-2.5 py-1 rounded-lg text-sm font-semibold capitalize bg-[#5478FF]/10 text-[#5478FF]">
                      {{ aiAnalysis.suggestion.selection }}
                    </span>
                    <span v-if="aiAnalysis.suggestion.odds != null" class="px-2 py-0.5 rounded-md text-xs font-bold bg-emerald-100 text-emerald-700 tabular-nums">
                      @ {{ aiAnalysis.suggestion.odds.toFixed(2) }}
                    </span>
                    <span class="text-xs text-muted-foreground tabular-nums">
                      conf {{ aiAnalysis.suggestion.confidence_pct }}%<template v-if="aiAnalysis.suggestion.edge_pp != null"> · edge {{ aiAnalysis.suggestion.edge_pp > 0 ? '+' : '' }}{{ aiAnalysis.suggestion.edge_pp }}pp {{ aiAnalysis.suggestion.edge_source === 'baseline' ? 'vs baseline' : 'vs pasar' }}</template><template v-else> · edge tak diketahui</template>
                    </span>
                    <span
                      v-if="aiAnalysis.suggestion.data_quality_warning"
                      class="px-2 py-0.5 rounded-md text-[11px] font-semibold bg-amber-100 text-amber-700"
                      :title="(aiAnalysis.suggestion.data_quality_issues || []).join('; ')"
                    >
                      Data {{ aiAnalysis.suggestion.data_quality_tier === 'low' ? 'rendah' : 'terbatas' }}
                    </span>
                  </div>
                  <p v-if="aiAnalysis.suggestion.rationale" class="text-xs text-foreground">
                    {{ aiAnalysis.suggestion.rationale }}
                  </p>
                  <p v-if="aiAnalysis.suggestion.caveat" class="text-xs text-amber-600">
                    ⚠ {{ aiAnalysis.suggestion.caveat }}
                  </p>
                </div>

                <p class="text-[10px] text-muted-foreground">
                  {{ aiAnalysis.model }} · analisis naratif, bukan saran finansial.
                </p>
              </template>

              <p v-if="aiError" class="text-xs text-rose-500">{{ aiError }}</p>
            </div>

            <!-- Re-generate + Backtest -->
            <div class="flex items-center justify-between flex-wrap gap-2">
              <div class="flex items-center gap-2">
                <!-- Backtest (untuk match finished) -->
                <template v-if="match.status === 'finished'">
                  <button
                    class="flex items-center gap-1.5 text-sm font-medium px-3 py-1.5 rounded-lg transition-colors disabled:opacity-50"
                    :class="backtestLoading ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#111FA2]/10 text-[#111FA2] hover:bg-[#111FA2]/20'"
                    :disabled="backtestLoading"
                    @click="runBacktest"
                  >
                    <Loader2 v-if="backtestLoading" class="w-3.5 h-3.5 animate-spin" />
                    <RotateCcw v-else class="w-3.5 h-3.5" />
                    {{ backtestLoading ? 'Menjalankan...' : 'Run Backtest' }}
                  </button>
                  <span v-if="backtestError" class="text-xs text-rose-500">{{ backtestError }}</span>
                </template>
              </div>
              <div class="flex items-center gap-2">
                <!-- Pilihan musim data untuk re-generate -->
                <select
                  v-if="availableSeasons.length"
                  v-model="selectedSeason"
                  class="px-2.5 py-1.5 rounded-lg border border-border bg-card text-foreground text-xs font-medium focus:outline-none focus:ring-2 focus:ring-[#5478FF]/40"
                  title="Musim data TeamStats yang dipakai"
                >
                  <option v-for="s in availableSeasons" :key="s" :value="s">{{ s }}</option>
                </select>
                <button
                  class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground px-3 py-1.5 rounded-lg hover:bg-muted transition-colors"
                  :disabled="isLoading"
                  @click="match.status === 'finished' ? runBacktest() : runPredict()"
                >
                  <RefreshCw class="w-3.5 h-3.5" />
                  Re-generate
                </button>
              </div>
            </div>

            <!-- BacktestCard (untuk match finished) -->
            <BacktestCard
              v-if="match.status === 'finished' && match.backtest"
              :result="match.backtest"
              :best-bet="match.best_bet"
            />
          </template>

        </div>

        <!-- ┌─────────────────────────────────────┐
             │  TAB 2: STATISTIK                   │
             └─────────────────────────────────────┘ -->
        <div v-else-if="activeTab === 'statistik'" class="space-y-2">
          <!-- Loading skeleton -->
          <template v-if="statsPending">
            <div class="bg-card rounded-2xl border border-border p-6 space-y-5">
              <div class="grid grid-cols-3 gap-4" v-for="i in 8" :key="i">
                <Skeleton class="h-5 w-16 ml-auto" />
                <Skeleton class="h-5 w-24 mx-auto" />
                <Skeleton class="h-5 w-16" />
              </div>
            </div>
          </template>

          <!-- No data state -->
          <template v-else-if="!teamStatistics && !dataSummary && !historyContext && !graphPlayerStats">
            <div class="bg-card rounded-2xl border border-border p-12 text-center space-y-3">
              <AlertCircle class="w-8 h-8 text-muted-foreground mx-auto" />
              <p class="text-muted-foreground text-sm">Belum ada data statistik untuk kedua tim ini.</p>
            </div>
          </template>

          <template v-else>
            <!-- Sticky team header -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="grid grid-cols-3 items-center px-6 py-3 bg-muted/30">
                <p class="font-semibold text-right text-[#5478FF] truncate">{{ match.home_team }}</p>
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground text-center">Statistik</p>
                <p class="font-semibold text-left text-[#53CBF3] truncate">{{ match.away_team }}</p>
              </div>
              <div class="px-5 py-2 flex items-center justify-between text-xs text-muted-foreground border-t border-border bg-muted/10">
                <span>Team stats: {{ teamStatsSourceLabel }}</span>
                <span class="text-muted-foreground/40">match graph</span>
                <span>{{ teamStatistics?.status ?? '—' }}</span>
              </div>
            </div>

            <div class="bg-card rounded-2xl border border-border p-4">
              <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Source</p>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs text-muted-foreground">
                <span>Team stats: {{ teamStatsSourceLabel }}</span>
                <span>Recent form: WhoScored DOM</span>
                <span>Player stats: FotMob pre-match profile</span>
                <span>Odds: 1xBet</span>
                <span>FIFA ranking: FotMob</span>
              </div>
            </div>

            <div
              v-if="teamStatistics?.status === 'NOT_AVAILABLE'"
              class="bg-card rounded-2xl border border-border p-6 space-y-2"
            >
              <p class="font-semibold">WhoScored team statistics belum tersedia untuk stage ini.</p>
              <p class="text-sm text-muted-foreground">
                {{ teamStatistics.reason ?? 'WHOSCORED_TEAM_STATISTICS_NOT_AVAILABLE_FOR_STAGE' }}
              </p>
            </div>

            <div
              v-else-if="teamStatistics?.status === 'AVAILABLE' || teamStatistics?.status === 'PARTIAL'"
              class="bg-card rounded-2xl border border-border overflow-hidden"
            >
              <div class="px-5 py-3 border-b border-border bg-muted/30 flex items-center justify-between gap-4">
                <div>
                  <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">{{ teamStatsSourceLabel }}</p>
                  <p class="text-[11px] text-muted-foreground mt-0.5">
                    {{ teamStatistics.metadata?.competition ?? teamStatistics.metadata?.stage_id ?? 'TeamStatistics' }}
                  </p>
                </div>
                <div class="flex items-center gap-2">
                  <!-- Mode toggle -->
                  <div class="flex rounded-md border border-border overflow-hidden text-[11px] font-semibold">
                    <button
                      :class="['px-3 py-1.5 transition-colors', wsStatsMode === 'summary' ? 'bg-primary text-primary-foreground' : 'bg-muted/40 text-muted-foreground hover:bg-muted/70']"
                      @click="switchToSummary"
                    >
                      Summary
                    </button>
                    <button
                      :class="['px-3 py-1.5 transition-colors flex items-center gap-1', wsStatsMode === 'all_fields' ? 'bg-primary text-primary-foreground' : 'bg-muted/40 text-muted-foreground hover:bg-muted/70']"
                      :disabled="allFieldsLoading"
                      @click="switchToAllFields"
                    >
                      <span v-if="allFieldsLoading" class="w-3 h-3 border border-current border-t-transparent rounded-full animate-spin" />
                      All Fields
                    </button>
                  </div>
                  <span
                    :class="[
                      'text-[10px] px-2 py-1 rounded-md font-semibold',
                      teamStatistics.status === 'AVAILABLE' ? 'bg-emerald-100 text-emerald-700' : 'bg-amber-100 text-amber-700',
                    ]"
                  >
                    {{ teamStatistics.status }}
                  </span>
                </div>
              </div>

              <!-- Error state for all_fields -->
              <div v-if="allFieldsError && wsStatsMode === 'all_fields'" class="px-5 py-4 text-sm text-red-500">
                {{ allFieldsError }}
              </div>

              <!-- Summary mode -->
              <div v-else-if="wsStatsMode === 'summary'" class="divide-y divide-border">
                <div v-if="estimatedXgLabel" class="px-5 py-3 bg-amber-50/70 text-xs text-amber-800 border-b border-amber-200">
                  {{ estimatedXgLabel }}
                </div>
                <div
                  v-for="section in [
                    { title: 'Dasar', rows: teamStatRows([
                      { label: 'xG/match', key: 'xg_for' },
                      { label: 'xGA/match', key: 'xg_against' },
                      { label: 'Goals/match', key: 'goals_for' },
                      { label: 'Goals conceded/match', key: 'goals_against' },
                    ]) },
                    { title: 'Serangan', rows: teamStatRows([
                      { label: 'Shots/match', key: 'shots' },
                      { label: 'Shots on target/match', key: 'shots_on_target' },
                      { label: 'Key passes', key: 'key_passes' },
                      { label: 'Chances created', key: 'chances_created' },
                      { label: 'Dribbles', key: 'dribbles' },
                      { label: 'Dribble success', key: 'dribble_success' },
                    ]) },
                    { title: 'Penguasaan & Umpan', rows: teamStatRows([
                      { label: 'Possession', key: 'possession' },
                      { label: 'Passes', key: 'passes' },
                      { label: 'Pass accuracy', key: 'pass_success' },
                      { label: 'Long balls', key: 'long_balls' },
                      { label: 'Long ball share', key: 'long_ball_share' },
                      { label: 'Crosses', key: 'crosses' },
                    ]) },
                    { title: 'Pertahanan', rows: teamStatRows([
                      { label: 'Tackles', key: 'tackles' },
                      { label: 'Interceptions', key: 'interceptions' },
                      { label: 'Clearances', key: 'clearances' },
                      { label: 'Blocks', key: 'blocks' },
                      { label: 'Saves', key: 'saves' },
                      { label: 'Shots against/match', key: 'shots_against' },
                    ]) },
                    { title: 'Disiplin', rows: teamStatRows([
                      { label: 'Fouls', key: 'fouls' },
                      { label: 'Yellow cards', key: 'yellow_cards' },
                      { label: 'Red cards', key: 'red_cards' },
                    ]) },
                    { title: 'xG split / venue split', rows: teamStatRows([
                      { label: 'Home xG', key: 'xg_home' },
                      { label: 'Home xGA', key: 'xga_home' },
                      { label: 'Away xG', key: 'xg_away' },
                      { label: 'Away xGA', key: 'xga_away' },
                    ]) },
                  ]"
                  :key="section.title"
                  class="p-5"
                >
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-3">{{ section.title }}</p>
                  <div class="divide-y divide-border/60">
                    <div
                      v-for="row in section.rows"
                      :key="row.key"
                      class="py-2 grid grid-cols-3 items-center gap-3 text-sm"
                    >
                      <p class="text-right font-semibold tabular-nums">{{ formatGraphMetric(row.home, row.digits ?? 2) }}</p>
                      <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                      <p class="font-semibold tabular-nums">{{ formatGraphMetric(row.away, row.digits ?? 2) }}</p>
                    </div>
                  </div>
                </div>
              </div>

              <!-- All Fields mode -->
              <div v-else-if="wsStatsMode === 'all_fields' && teamStatistics.all_fields" class="divide-y divide-border">
                <!-- Group sections -->
                <div
                  v-for="group in teamStatistics.all_fields.groups"
                  :key="group.category"
                  class="p-5"
                >
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-3">{{ group.category.replace(/-/g, ' ') }}</p>
                  <div class="divide-y divide-border/60">
                    <div
                      v-for="field in group.fields"
                      :key="field.raw_field_name"
                      class="py-2 grid grid-cols-[1fr_auto_1fr] items-center gap-2 text-sm"
                    >
                      <p class="text-right font-semibold tabular-nums">
                        {{ field.home_value != null ? Number(field.home_value.toFixed(2)) : '—' }}
                      </p>
                      <div class="flex flex-col items-center gap-0.5 min-w-0 px-1">
                        <p class="text-xs text-muted-foreground text-center leading-tight">{{ field.display_name }}</p>
                        <div class="flex gap-1 flex-wrap justify-center">
                          <span
                            v-if="field.shown_in_curated_ui"
                            class="text-[8px] px-1 py-0.5 rounded bg-blue-100 text-blue-700 font-bold uppercase tracking-wider"
                          >curated</span>
                          <span
                            v-if="field.source === 'canonical'"
                            class="text-[8px] px-1 py-0.5 rounded bg-emerald-100 text-emerald-700 font-bold uppercase tracking-wider"
                          >canonical</span>
                          <span
                            v-else-if="field.source === 'stats_json'"
                            class="text-[8px] px-1 py-0.5 rounded bg-sky-100 text-sky-700 font-bold uppercase tracking-wider"
                          >json</span>
                          <span
                            v-else
                            class="text-[8px] px-1 py-0.5 rounded bg-amber-100 text-amber-700 font-bold uppercase tracking-wider"
                          >raw</span>
                        </div>
                      </div>
                      <p class="font-semibold tabular-nums">
                        {{ field.away_value != null ? Number(field.away_value.toFixed(2)) : '—' }}
                      </p>
                    </div>
                  </div>
                </div>

                <!-- Unmapped raw fields -->
                <div v-if="teamStatistics.all_fields.unmapped_raw_fields.length" class="p-5">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-3">
                    Unmapped Raw Fields ({{ teamStatistics.all_fields.unmapped_raw_fields.length }})
                  </p>
                  <div class="divide-y divide-border/60">
                    <div
                      v-for="field in teamStatistics.all_fields.unmapped_raw_fields"
                      :key="field.raw_field_name"
                      class="py-2 grid grid-cols-[1fr_auto_1fr] items-center gap-2 text-sm"
                    >
                      <p class="text-right font-semibold tabular-nums">
                        {{ field.home_value != null ? Number(field.home_value.toFixed(2)) : '—' }}
                      </p>
                      <div class="flex flex-col items-center gap-0.5 px-1">
                        <p class="text-xs text-muted-foreground text-center leading-tight">{{ field.raw_field_name }}</p>
                        <span class="text-[8px] px-1 py-0.5 rounded bg-gray-100 text-gray-600 font-bold uppercase tracking-wider">unmapped</span>
                      </div>
                      <p class="font-semibold tabular-nums">
                        {{ field.away_value != null ? Number(field.away_value.toFixed(2)) : '—' }}
                      </p>
                    </div>
                  </div>
                </div>

                <!-- Null fields list -->
                <div v-if="teamStatistics.all_fields.null_fields.length" class="p-5">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">
                    Null Fields — no data for either team ({{ teamStatistics.all_fields.null_fields.length }})
                  </p>
                  <div class="flex flex-wrap gap-1">
                    <span
                      v-for="f in teamStatistics.all_fields.null_fields"
                      :key="f"
                      class="text-[10px] px-1.5 py-0.5 rounded bg-red-50 text-red-400 font-mono"
                    >{{ f }}</span>
                  </div>
                </div>

                <!-- Coverage panel -->
                <div class="px-5 py-4 bg-muted/10">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Coverage</p>
                  <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
                    <div class="rounded-md bg-muted/40 px-3 py-2">
                      <p class="text-muted-foreground text-[10px]">Registry</p>
                      <p class="font-semibold tabular-nums">{{ teamStatistics.all_fields.coverage.field_registry_count }}</p>
                    </div>
                    <div class="rounded-md bg-muted/40 px-3 py-2">
                      <p class="text-muted-foreground text-[10px]">Raw fields</p>
                      <p class="font-semibold tabular-nums">{{ teamStatistics.all_fields.coverage.raw_fields_count }}</p>
                    </div>
                    <div class="rounded-md bg-muted/40 px-3 py-2">
                      <p class="text-muted-foreground text-[10px]">Displayed</p>
                      <p class="font-semibold tabular-nums">{{ teamStatistics.all_fields.coverage.displayed_fields }}</p>
                    </div>
                    <div class="rounded-md bg-muted/40 px-3 py-2">
                      <p class="text-muted-foreground text-[10px]">Null / unmapped</p>
                      <p class="font-semibold tabular-nums">{{ teamStatistics.all_fields.coverage.null_fields }} / {{ teamStatistics.all_fields.coverage.unmapped_raw }}</p>
                    </div>
                  </div>
                </div>
              </div>

              <div class="px-5 py-3 bg-muted/20 border-t border-border text-xs text-muted-foreground flex flex-wrap gap-x-4 gap-y-1">
                <span>home ws id: {{ teamStatistics.home?.whoscored_team_id ?? '—' }}</span>
                <span>away ws id: {{ teamStatistics.away?.whoscored_team_id ?? '—' }}</span>
                <span>field completeness: {{ teamStatistics.metadata?.field_completeness != null ? Math.round(teamStatistics.metadata.field_completeness * 100) + '%' : '—' }}</span>
                <span>updated: {{ teamStatistics.metadata?.updated_at ? new Date(teamStatistics.metadata.updated_at).toLocaleString('id-ID') : '—' }}</span>
              </div>
            </div>

            <!-- Match graph summary -->
            <div class="grid grid-cols-1 lg:grid-cols-3 gap-2">
              <div class="bg-card rounded-2xl border border-border p-5 space-y-3">
                <div class="flex items-center justify-between">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">FIFA Ranking</p>
                  <span class="text-[10px] px-2 py-0.5 rounded bg-emerald-500/10 text-emerald-600 font-semibold">
                    {{ dataSummary?.fifa_ranking?.source ?? 'fotmob' }}
                  </span>
                </div>
                <div class="grid grid-cols-3 items-center gap-3">
                  <div class="text-right">
                    <p class="text-2xl font-bold text-[#5478FF]">#{{ dataSummary?.fifa_ranking?.home?.rank ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground tabular-nums">{{ dataSummary?.fifa_ranking?.home?.points?.toFixed?.(2) ?? '—' }} pts</p>
                  </div>
                  <div class="text-center text-xs text-muted-foreground">
                    gap<br>
                    <span class="font-semibold tabular-nums">{{ dataSummary?.fifa_ranking?.ranking_gap ?? '—' }}</span>
                  </div>
                  <div>
                    <p class="text-2xl font-bold text-[#0a5f80]">#{{ dataSummary?.fifa_ranking?.away?.rank ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground tabular-nums">{{ dataSummary?.fifa_ranking?.away?.points?.toFixed?.(2) ?? '—' }} pts</p>
                  </div>
                </div>
              </div>

              <div class="bg-card rounded-2xl border border-border p-5 space-y-3">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Last Form L5</p>
                <div class="space-y-2">
                  <div class="flex items-center justify-between gap-3">
                    <span class="text-xs font-semibold truncate">{{ match.home_team }}</span>
                    <div class="flex gap-1">
                      <span
                        v-for="(row, i) in historyContext?.recent_form?.home?.slice(0, 5) ?? []"
                        :key="`home-form-${i}`"
                        :class="['w-5 h-5 rounded-full text-[10px] font-bold flex items-center justify-center text-white', formColorClass(row.result ?? '')]"
                      >{{ row.result ?? '?' }}</span>
                      <span v-if="!(historyContext?.recent_form?.home?.length)" class="text-xs text-muted-foreground">—</span>
                    </div>
                  </div>
                  <div class="flex items-center justify-between gap-3">
                    <span class="text-xs font-semibold truncate">{{ match.away_team }}</span>
                    <div class="flex gap-1">
                      <span
                        v-for="(row, i) in historyContext?.recent_form?.away?.slice(0, 5) ?? []"
                        :key="`away-form-${i}`"
                        :class="['w-5 h-5 rounded-full text-[10px] font-bold flex items-center justify-center text-white', formColorClass(row.result ?? '')]"
                      >{{ row.result ?? '?' }}</span>
                      <span v-if="!(historyContext?.recent_form?.away?.length)" class="text-xs text-muted-foreground">—</span>
                    </div>
                  </div>
                </div>
                <p class="text-xs text-muted-foreground">
                  H2H: {{ historyContext?.counts?.previous_meetings ?? dataSummary?.history_context?.previous_meetings_count ?? 0 }} pertandingan
                </p>
              </div>

              <div class="bg-card rounded-2xl border border-border p-5 space-y-3">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Data Availability</p>
                <div class="grid grid-cols-2 gap-2 text-xs">
                  <span class="px-2 py-1 rounded bg-muted text-muted-foreground">History: {{ dataSummary?.history_context?.status ?? historyContext?.status ?? '—' }}</span>
                  <span class="px-2 py-1 rounded bg-muted text-muted-foreground">Lineup: {{ graphLineup?.counts?.starters ?? 0 }} starters</span>
                  <span class="px-2 py-1 rounded bg-muted text-muted-foreground">Player: {{ graphPlayerStats?.counts?.rows ?? 0 }} rows</span>
                  <span class="px-2 py-1 rounded bg-muted text-muted-foreground">Odds: {{ graphOdds?.status ?? '—' }}</span>
                </div>
              </div>
            </div>

            <div class="grid grid-cols-1 lg:grid-cols-3 gap-2">
              <div class="bg-card rounded-2xl border border-border p-5 space-y-2">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Managers</p>
                <div class="flex items-center justify-between gap-3 text-sm">
                  <span class="font-semibold text-[#5478FF] truncate">{{ dataSummary?.manager_context?.home?.manager_name ?? managerContext?.home?.manager_name ?? '—' }}</span>
                  <span class="text-muted-foreground">vs</span>
                  <span class="font-semibold text-[#0a5f80] truncate text-right">{{ dataSummary?.manager_context?.away?.manager_name ?? managerContext?.away?.manager_name ?? '—' }}</span>
                </div>
              </div>
              <div class="bg-card rounded-2xl border border-border p-5 space-y-2">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Pre-match player profile stats</p>
                <div class="flex items-center justify-between text-sm">
                  <span class="text-muted-foreground">Squad/profile stats</span>
                  <span class="font-bold tabular-nums">{{ graphPlayerStats?.counts?.rows ?? 0 }}</span>
                </div>
                <div class="flex items-center justify-between text-sm">
                  <span class="text-muted-foreground">Confirmed starters</span>
                  <span class="font-bold tabular-nums">{{ graphLineup?.counts?.starters ?? 0 }}</span>
                </div>
              </div>
              <div class="bg-card rounded-2xl border border-border p-5 space-y-2">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">1xBet odds</p>
                <div class="flex items-center justify-between text-sm">
                  <span class="text-muted-foreground">1X2</span>
                  <span class="font-semibold tabular-nums">
                    {{ oddsSummary?.h2h ? `${oddsSummary.h2h.home.toFixed(2)} / ${oddsSummary.h2h.draw.toFixed(2)} / ${oddsSummary.h2h.away.toFixed(2)}` : '—' }}
                  </span>
                </div>
                <div class="flex items-center justify-between text-sm">
                  <span class="text-muted-foreground">Updated</span>
                  <span class="font-semibold">{{ graphOdds?.latest_snapshot_at ? new Date(graphOdds.latest_snapshot_at).toLocaleString('id-ID') : '—' }}</span>
                </div>
              </div>
            </div>

            <!-- 2 kolom eksplisit agar card langsung nempel satu sama lain -->
            <!-- Blok ini disembunyikan `v-if="false"` di commit aacd81a saat UI
                 di-rebind ke sumber graph, dengan asumsi panel graph
                 menggantikannya. Ternyata tidak: panel graph menyajikan FIFA
                 ranking, form, ketersediaan data, manajer, dan odds — TIDAK ada
                 perbandingan xG/xGA/Gol/PPDA per tim. Jadi fitur ini hilang
                 tanpa pengganti sejak 18 Jun 2026. Digerbangi keberadaan data,
                 bukan dihidupkan tanpa syarat, supaya tak merender tabel penuh
                 "—" saat statistik tim memang tak ada. -->
            <div v-if="homeStats || awayStats" class="flex gap-2 items-start">

            <!-- ─── Kolom Kiri ─── -->
            <div class="flex-1 space-y-2">

            <!-- Section: Dasar -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Dasar</p>
              </div>
              <div class="divide-y divide-border/60">
                <!-- Form -->
                <div class="px-5 py-3 grid grid-cols-3 items-center gap-2">
                  <div class="flex items-center justify-end gap-1">
                    <span v-for="(ch, i) in formChars(homeStats?.form)" :key="i"
                      :class="['w-4 h-4 rounded-full text-[9px] font-bold flex items-center justify-center text-white shrink-0', formColorClass(ch)]">{{ ch }}</span>
                    <span v-if="!homeStats?.form" class="text-muted-foreground text-xs">—</span>
                  </div>
                  <p class="text-xs text-muted-foreground text-center">Form (L5)</p>
                  <div class="flex items-center gap-1">
                    <span v-for="(ch, i) in formChars(awayStats?.form)" :key="i"
                      :class="['w-4 h-4 rounded-full text-[9px] font-bold flex items-center justify-center text-white shrink-0', formColorClass(ch)]">{{ ch }}</span>
                    <span v-if="!awayStats?.form" class="text-muted-foreground text-xs">—</span>
                  </div>
                </div>
                <!-- xG / xGA / Gol / Kebobolan with bars -->
                <template v-for="row in [
                  { label: 'xG/match',        hv: homeStats?.xg_per_match,              av: awayStats?.xg_per_match,              low: false },
                  { label: 'xGA/match',       hv: homeStats?.xga_per_match,             av: awayStats?.xga_per_match,             low: true  },
                  { label: 'Gol/match',       hv: homeStats?.avg_goals_for,             av: awayStats?.avg_goals_for,             low: false },
                  { label: 'Kebobolan/match', hv: homeStats?.avg_goals_against,         av: awayStats?.avg_goals_against,         low: true  },
                ]" :key="row.label">
                  <div class="px-5 py-3 space-y-1.5">
                    <div class="grid grid-cols-3 items-center gap-2">
                      <p :class="['text-right font-bold tabular-nums text-sm', statComparison(row.hv, row.av, row.low).homeWins ? 'text-[#5478FF]' : 'text-foreground']">
                        {{ formatStat(row.hv) }}
                      </p>
                      <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                      <p :class="['text-left font-bold tabular-nums text-sm', statComparison(row.hv, row.av, row.low).awayWins ? 'text-[#53CBF3]' : 'text-foreground']">
                        {{ formatStat(row.av) }}
                      </p>
                    </div>
                    <div v-if="row.hv != null && row.av != null" class="h-1.5 bg-muted rounded-full overflow-hidden flex">
                      <div class="h-full bg-[#5478FF] rounded-l-full" :style="{ width: barWidth(row.hv, row.av) }" />
                      <div class="h-full bg-[#53CBF3] rounded-r-full flex-1" />
                    </div>
                  </div>
                </template>
                <!-- PPDA -->
                <div v-if="homeStats?.ppda != null || awayStats?.ppda != null" class="px-5 py-3 grid grid-cols-3 items-center gap-2">
                  <p :class="['text-right font-bold tabular-nums text-sm', statComparison(homeStats?.ppda, awayStats?.ppda, true).homeWins ? 'text-[#5478FF]' : 'text-foreground']">{{ formatStat(homeStats?.ppda) }}</p>
                  <div class="text-center"><p class="text-xs text-muted-foreground">PPDA</p><p class="text-[9px] text-muted-foreground/50">kecil = lebih baik</p></div>
                  <p :class="['text-left font-bold tabular-nums text-sm', statComparison(homeStats?.ppda, awayStats?.ppda, true).awayWins ? 'text-[#53CBF3]' : 'text-foreground']">{{ formatStat(awayStats?.ppda) }}</p>
                </div>
                <!-- Clean sheets -->
                <div v-if="homeStats?.clean_sheets != null || awayStats?.clean_sheets != null" class="px-5 py-3 grid grid-cols-3 items-center gap-2">
                  <p class="text-right text-sm font-semibold text-foreground tabular-nums">
                    {{ homeStats?.clean_sheets != null ? `${homeStats.clean_sheets} (${homeStats.clean_sheet_pct ?? '?'}%)` : '—' }}
                  </p>
                  <p class="text-xs text-muted-foreground text-center">Clean Sheet</p>
                  <p class="text-left text-sm font-semibold text-foreground tabular-nums">
                    {{ awayStats?.clean_sheets != null ? `${awayStats.clean_sheets} (${awayStats.clean_sheet_pct ?? '?'}%)` : '—' }}
                  </p>
                </div>
              </div>
            </div>

            <!-- Section: xG Last 5 + Venue Split -->
            <div v-if="homeStats?.xg_last5 != null || awayStats?.xg_last5 != null || homeStats?.xg_home_pm != null" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">xG & Venue Split</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'xG/match (L5)',        hv: homeStats?.xg_last5,         av: awayStats?.xg_last5,         show: homeStats?.xg_last5 != null || awayStats?.xg_last5 != null },
                  { label: 'xGA/match (L5)',       hv: homeStats?.xga_last5,        av: awayStats?.xga_last5,        show: homeStats?.xg_last5 != null || awayStats?.xg_last5 != null },
                  { label: 'Gol/match (L5)',       hv: homeStats?.goals_for_last5,  av: awayStats?.goals_for_last5,  show: homeStats?.xg_last5 != null || awayStats?.xg_last5 != null },
                  { label: 'Kebobolan/match (L5)', hv: homeStats?.goals_against_last5, av: awayStats?.goals_against_last5, show: homeStats?.xg_last5 != null || awayStats?.xg_last5 != null },
                  { label: 'xG Kandang',           hv: homeStats?.xg_home_pm,       av: awayStats?.xg_home_pm,       show: homeStats?.xg_home_pm != null || awayStats?.xg_home_pm != null },
                  { label: 'xGA Kandang',          hv: homeStats?.xga_home_pm,      av: awayStats?.xga_home_pm,      show: homeStats?.xg_home_pm != null || awayStats?.xg_home_pm != null },
                  { label: 'xG Tandang',           hv: homeStats?.xg_away_pm,       av: awayStats?.xg_away_pm,       show: homeStats?.xg_away_pm != null || awayStats?.xg_away_pm != null },
                  { label: 'xGA Tandang',          hv: homeStats?.xga_away_pm,      av: awayStats?.xga_away_pm,      show: homeStats?.xg_away_pm != null || awayStats?.xg_away_pm != null },
                ].filter(r => r.show)" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ formatStat(row.hv) }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ formatStat(row.av) }}</p>
                  </div>
                </template>
                <!-- Matchup rows -->
                <div v-if="homeStats?.xg_home_pm != null && awayStats?.xga_away_pm != null" class="px-5 py-2.5 space-y-0.5">
                  <div class="grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-[#5478FF]/80">{{ formatStat(homeStats?.xg_home_pm) }}</p>
                    <p class="text-xs text-muted-foreground text-center">xG Kand vs xGA Tand</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-[#53CBF3]/80">{{ formatStat(awayStats?.xga_away_pm) }}</p>
                  </div>
                  <div class="grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-[#5478FF]/80">{{ formatStat(homeStats?.xga_home_pm) }}</p>
                    <p class="text-xs text-muted-foreground text-center">xGA Kand vs xG Tand</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-[#53CBF3]/80">{{ formatStat(awayStats?.xg_away_pm) }}</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- Section: Serangan (WhoScored) -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20 flex items-center justify-between">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Serangan</p>
                <span v-if="wsStats?.home || wsStats?.away" class="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-500 font-bold uppercase tracking-wider">WhoScored</span>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in ([
                  { label: 'Penguasaan bola',
                    hv: wsStats?.home?.possession != null ? `${(wsStats.home.possession*100).toFixed(1)}%` : homeStats?.avg_possession != null ? `${homeStats.avg_possession}%` : null,
                    av: wsStats?.away?.possession != null ? `${(wsStats.away.possession*100).toFixed(1)}%` : awayStats?.avg_possession != null ? `${awayStats.avg_possession}%` : null },
                  { label: 'Tembakan/match',
                    hv: wsStats?.home?.shots_pm?.toFixed(1) ?? formatStat(homeStats?.avg_shots),
                    av: wsStats?.away?.shots_pm?.toFixed(1) ?? formatStat(awayStats?.avg_shots) },
                  { label: 'Tepat sasaran/match',
                    hv: wsStats?.home?.shots_on_target_pm?.toFixed(1) ?? formatStat(homeStats?.avg_shots_on_target),
                    av: wsStats?.away?.shots_on_target_pm?.toFixed(1) ?? formatStat(awayStats?.avg_shots_on_target) },
                  { label: 'Akurasi tepat sasaran',
                    hv: wsStats?.home?.shot_on_target_rate != null ? `${(wsStats.home.shot_on_target_rate*100).toFixed(1)}%` : null,
                    av: wsStats?.away?.shot_on_target_rate != null ? `${(wsStats.away.shot_on_target_rate*100).toFixed(1)}%` : null },
                  { label: 'Total tembakan',
                    hv: wsStats?.home?.shots_for_total?.toFixed(0) ?? null,
                    av: wsStats?.away?.shots_for_total?.toFixed(0) ?? null },
                  { label: 'xG/match',
                    hv: wsStats?.home?.xg_pm?.toFixed(3) ?? formatStat(homeStats?.xg_per_match),
                    av: wsStats?.away?.xg_pm?.toFixed(3) ?? formatStat(awayStats?.xg_per_match) },
                  { label: 'xG total',
                    hv: wsStats?.home?.xg_total?.toFixed(2) ?? null,
                    av: wsStats?.away?.xg_total?.toFixed(2) ?? null },
                  { label: 'xG/shot',
                    hv: wsStats?.home?.xg_per_shot_for?.toFixed(3) ?? null,
                    av: wsStats?.away?.xg_per_shot_for?.toFixed(3) ?? null },
                  { label: 'Gol (excl. OG)/match',
                    hv: wsStats?.home?.goals_excl_own_total?.toFixed(2) ?? null,
                    av: wsStats?.away?.goals_excl_own_total?.toFixed(2) ?? null },
                  { label: 'xG diff (gol−xG)',
                    hv: wsStats?.home?.xg_diff_for?.toFixed(2) ?? null,
                    av: wsStats?.away?.xg_diff_for?.toFixed(2) ?? null },
                  { label: 'xG diff/match',
                    hv: wsStats?.home?.goals_for_minus_xg_pm?.toFixed(3) ?? null,
                    av: wsStats?.away?.goals_for_minus_xg_pm?.toFixed(3) ?? null },
                  { label: 'Dribel sukses/match',
                    hv: wsStats?.home?.dribble_won_pm?.toFixed(1) ?? formatStat(homeStats?.dribbles_pm),
                    av: wsStats?.away?.dribble_won_pm?.toFixed(1) ?? formatStat(awayStats?.dribbles_pm) },
                  { label: 'Offside diberikan/match',
                    hv: wsStats?.home?.offside_given_pm?.toFixed(1) ?? null,
                    av: wsStats?.away?.offside_given_pm?.toFixed(1) ?? null },
                  { label: 'Tendangan pojok/match',
                    hv: formatStat(homeStats?.avg_corners),
                    av: formatStat(awayStats?.avg_corners) },
                ] as {label:string,hv:string|null,av:string|null}[]).filter(r => r.hv != null && r.hv !== '—' || r.av != null && r.av !== '—')"
                :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av ?? '—' }}</p>
                  </div>
                </template>
              </div>
            </div>

            </div><!-- /kolom kiri -->

            <!-- ─── Kolom Kanan ─── -->
            <div class="flex-1 space-y-2">

            <!-- Section: Pertahanan (WhoScored) -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20 flex items-center justify-between">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Pertahanan</p>
                <span v-if="wsStats?.home || wsStats?.away" class="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-500 font-bold uppercase tracking-wider">WhoScored</span>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in ([
                  { label: 'Tembakan kemasukan/match',
                    hv: wsStats?.home?.shots_conceded_pm?.toFixed(1) ?? null,
                    av: wsStats?.away?.shots_conceded_pm?.toFixed(1) ?? null },
                  { label: 'xGA/match',
                    hv: wsStats?.home?.xga_pm?.toFixed(3) ?? formatStat(homeStats?.xga_per_match),
                    av: wsStats?.away?.xga_pm?.toFixed(3) ?? formatStat(awayStats?.xga_per_match) },
                  { label: 'xGA total',
                    hv: wsStats?.home?.xga_total?.toFixed(2) ?? null,
                    av: wsStats?.away?.xga_total?.toFixed(2) ?? null },
                  { label: 'xGA/shot conceded',
                    hv: wsStats?.home?.xga_per_shot_against?.toFixed(3) ?? null,
                    av: wsStats?.away?.xga_per_shot_against?.toFixed(3) ?? null },
                  { label: 'Total tembakan kemasukan',
                    hv: wsStats?.home?.shots_against_total?.toFixed(0) ?? null,
                    av: wsStats?.away?.shots_against_total?.toFixed(0) ?? null },
                  { label: 'Gol kemasukan (dari xGA)',
                    hv: wsStats?.home?.goals_conceded_total?.toFixed(2) ?? null,
                    av: wsStats?.away?.goals_conceded_total?.toFixed(2) ?? null },
                  { label: 'xGA diff (gol−xGA)',
                    hv: wsStats?.home?.xg_diff_against?.toFixed(2) ?? null,
                    av: wsStats?.away?.xg_diff_against?.toFixed(2) ?? null },
                  { label: 'Tekel/match',
                    hv: wsStats?.home?.tackle_pm?.toFixed(1) ?? formatStat(homeStats?.tackles_pm),
                    av: wsStats?.away?.tackle_pm?.toFixed(1) ?? formatStat(awayStats?.tackles_pm) },
                  { label: 'Intersep/match',
                    hv: wsStats?.home?.interception_pm?.toFixed(1) ?? formatStat(homeStats?.interceptions_pm),
                    av: wsStats?.away?.interception_pm?.toFixed(1) ?? formatStat(awayStats?.interceptions_pm) },
                  { label: 'Duel udara menang/match',
                    hv: wsStats?.home?.aerial_won_pm?.toFixed(1) ?? null,
                    av: wsStats?.away?.aerial_won_pm?.toFixed(1) ?? null },
                  { label: 'Sapuan/match',        hv: formatStat(homeStats?.clearances_pm),        av: formatStat(awayStats?.clearances_pm) },
                  { label: 'Penyelamatan/match',  hv: formatStat(homeStats?.sc_saves_pm),           av: formatStat(awayStats?.sc_saves_pm) },
                ] as {label:string,hv:string|null,av:string|null}[]).filter(r => r.hv != null && r.hv !== '—' || r.av != null && r.av !== '—')"
                :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av ?? '—' }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Umpan & Disiplin (WhoScored) -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20 flex items-center justify-between">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Umpan & Disiplin</p>
                <span v-if="wsStats?.home || wsStats?.away" class="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-500 font-bold uppercase tracking-wider">WhoScored</span>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in ([
                  { label: 'Akurasi umpan',
                    hv: wsStats?.home?.pass_pct != null ? `${(wsStats.home.pass_pct*100).toFixed(1)}%` : homeStats?.accurate_passes_pct != null ? `${homeStats.accurate_passes_pct}%` : null,
                    av: wsStats?.away?.pass_pct != null ? `${(wsStats.away.pass_pct*100).toFixed(1)}%` : awayStats?.accurate_passes_pct != null ? `${awayStats.accurate_passes_pct}%` : null },
                  { label: 'Pelanggaran diterima/match',
                    hv: wsStats?.home?.foul_given_pm?.toFixed(1) ?? null,
                    av: wsStats?.away?.foul_given_pm?.toFixed(1) ?? null },
                  { label: 'Pelanggaran dibuat/match',
                    hv: wsStats?.home?.fouls_pm?.toFixed(1) ?? formatStat(homeStats?.fouls_pm),
                    av: wsStats?.away?.fouls_pm?.toFixed(1) ?? formatStat(awayStats?.fouls_pm) },
                  { label: 'Kartu kuning/match',
                    hv: wsStats?.home?.yellow_pm?.toFixed(2) ?? formatStat(homeStats?.avg_yellow_cards),
                    av: wsStats?.away?.yellow_pm?.toFixed(2) ?? formatStat(awayStats?.avg_yellow_cards) },
                  { label: 'Kartu merah/match',
                    hv: wsStats?.home?.red_pm?.toFixed(2) ?? formatStat(homeStats?.avg_red_cards),
                    av: wsStats?.away?.red_pm?.toFixed(2) ?? formatStat(awayStats?.avg_red_cards) },
                ] as {label:string,hv:string|null,av:string|null}[]).filter(r => r.hv != null && r.hv !== '—' || r.av != null && r.av !== '—')"
                :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av ?? '—' }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Disiplin & Lainnya -->
            <div
              v-if="homeStats?.avg_yellow_cards != null || awayStats?.avg_yellow_cards != null
                    || homeStats?.fouls_pm != null || awayStats?.fouls_pm != null"
              class="bg-card rounded-2xl border border-border overflow-hidden"
            >
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Disiplin</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in ([
                  { label: 'Pelanggaran/match',  hv: formatStat(homeStats?.fouls_pm),         av: formatStat(awayStats?.fouls_pm) },
                  { label: 'Kartu kuning/match', hv: formatStat(homeStats?.avg_yellow_cards),  av: formatStat(awayStats?.avg_yellow_cards) },
                  { label: 'Kartu merah/match',  hv: formatStat(homeStats?.avg_red_cards),     av: formatStat(awayStats?.avg_red_cards) },
                ] as {label:string,hv:string,av:string}[]).filter(r => r.hv !== '—' || r.av !== '—')" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Rating WhoScored -->
            <div v-if="wsStats?.home?.rating != null || wsStats?.away?.rating != null" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20 flex items-center justify-between">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Rating Kompetisi</p>
                <span class="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/10 text-emerald-500 font-bold uppercase tracking-wider">WhoScored</span>
              </div>
              <div class="divide-y divide-border/60">
                <div class="px-5 py-3 grid grid-cols-3 items-center gap-2">
                  <p :class="['text-right text-lg font-bold tabular-nums', (wsStats.home?.rating ?? 0) >= (wsStats.away?.rating ?? 0) ? 'text-[#5478FF]' : 'text-foreground']">
                    {{ wsStats.home?.rating?.toFixed(2) ?? '—' }}
                  </p>
                  <p class="text-xs text-muted-foreground text-center">Rating WS</p>
                  <p :class="['text-left text-lg font-bold tabular-nums', (wsStats.away?.rating ?? 0) > (wsStats.home?.rating ?? 0) ? 'text-[#53CBF3]' : 'text-foreground']">
                    {{ wsStats.away?.rating?.toFixed(2) ?? '—' }}
                  </p>
                </div>
                <div v-if="wsStats.home?.competition || wsStats.away?.competition" class="px-5 py-2 grid grid-cols-3 items-center gap-2">
                  <p class="text-right text-[10px] text-muted-foreground truncate">{{ wsStats.home?.competition ?? '—' }}</p>
                  <p class="text-[10px] text-muted-foreground text-center">Kompetisi</p>
                  <p class="text-left text-[10px] text-muted-foreground truncate">{{ wsStats.away?.competition ?? '—' }}</p>
                </div>
              </div>
            </div>

            </div><!-- /kolom kanan -->

            </div><!-- /flex 2 kolom -->

          </template>
        </div>

        <!-- ┌─────────────────────────────────────┐
             │  TAB 3: ODDS                        │
             └─────────────────────────────────────┘ -->
        <div v-else-if="activeTab === 'odds'" data-tour="odds-section" class="space-y-6">
          <!-- Loading -->
          <template v-if="oddsPending">
            <div class="bg-card rounded-2xl border border-border p-6 space-y-4">
              <Skeleton v-for="i in 5" :key="i" class="h-10 w-full" />
            </div>
          </template>

          <!-- Tidak ada data -->
          <template v-else-if="!oddsSummary">
            <div class="bg-card rounded-2xl border border-border p-12 flex flex-col items-center gap-5 text-center">
              <DollarSign class="w-10 h-10 text-muted-foreground" />
              <div class="space-y-1">
                <p class="font-semibold">Belum ada data odds</p>
                <p class="text-sm text-muted-foreground">
                  Odds 1xBet belum tersedia.
                </p>
              </div>
              <button
                v-if="needsOddsRefresh"
                data-tour="scrape-odds"
                :disabled="oddsScraping"
                class="flex items-center gap-2 px-5 py-2.5 rounded-xl font-semibold text-sm transition-all"
                :class="oddsScraping ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#53CBF3]/20 text-[#0a5f80] hover:bg-[#53CBF3]/30'"
                @click="scrapeOdds"
              >
                <Loader2 v-if="oddsScraping" class="w-4 h-4 animate-spin" />
                <DollarSign v-else class="w-4 h-4" />
                {{ oddsScraping ? 'Refreshing…' : 'Refresh 1xBet Odds' }}
              </button>
              <p v-if="oddsRefreshError" class="text-xs text-rose-600">{{ oddsRefreshError }}</p>
            </div>
          </template>

          <!-- Ada data odds -->
          <template v-else>

            <!-- Meta baris: sumber + timestamp -->
            <div class="flex items-center justify-between gap-4 text-xs text-muted-foreground">
              <span>
                Bookmaker: 1xBet
                <span v-if="oddsSummary.h2h?.vig_pct"> · Vig: {{ oddsSummary.h2h.vig_pct }}%</span>
                <span v-if="graphOdds?.status === 'STALE'" class="ml-1 text-amber-600">· stale</span>
              </span>
              <span v-if="oddsSummary.fetched_at">
                Update: {{ new Date(oddsSummary.fetched_at).toLocaleString('id-ID') }}
              </span>
            </div>

            <div v-if="graphOdds?.markets_available?.length" class="flex flex-wrap gap-2">
              <span
                v-for="market in graphOdds.markets_available"
                :key="market"
                class="text-[10px] font-semibold uppercase tracking-wider px-2 py-1 rounded-md bg-muted text-muted-foreground"
              >
                {{ market === '1X2' ? '1X2' : market.replace('_', ' ') }}
              </span>
            </div>

            <!-- Value bets -->
            <div
              v-if="false"
              class="rounded-2xl border p-5 space-y-3 bg-emerald-50 border-emerald-200"
            >
              <p class="text-xs font-bold uppercase tracking-wider text-emerald-800">Value Bets</p>
              <div class="space-y-2">
                <div
                  v-for="vb in oddsData!.value_bets"
                  :key="`${vb.type}-${vb.value}`"
                  class="flex items-center justify-between gap-4 py-2 border-b border-emerald-200/60 last:border-0"
                >
                  <div>
                    <p class="text-xs text-emerald-700/70">{{ TYPE_LABELS[vb.type] ?? vb.type }}</p>
                    <p class="font-semibold capitalize text-emerald-900">{{ vb.value }}</p>
                  </div>
                  <div class="flex items-center gap-5 text-right">
                    <div v-if="vb.confidence != null">
                      <p class="text-xs text-emerald-700/70">Model</p>
                      <p class="font-semibold tabular-nums text-emerald-800">{{ Math.round(vb.confidence * 100) }}%</p>
                    </div>
                    <div v-if="vb.implied_prob != null">
                      <p class="text-xs text-emerald-700/70">Implied</p>
                      <p class="font-semibold tabular-nums text-emerald-800">{{ Math.round(vb.implied_prob * 100) }}%</p>
                    </div>
                    <div v-if="vb.edge_pct != null">
                      <p class="text-xs text-emerald-700/70">Edge</p>
                      <p class="font-bold tabular-nums text-emerald-600">+{{ vb.edge_pct }}%</p>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- 1X2 Full Time -->
            <div v-if="oddsSummary.h2h" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">1X2 Full Time</p>
              </div>
              <div class="px-5 py-4">
                <div class="grid grid-cols-3 gap-3">
                  <div class="text-center p-3 rounded-xl bg-[#5478FF]/5 border border-[#5478FF]/10">
                    <p class="text-xs text-muted-foreground mb-1">Kandang</p>
                    <p class="text-xl font-bold tabular-nums text-[#5478FF]">{{ oddsSummary.h2h.home.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h.implied_home * 100) }}%</p>
                  </div>
                  <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                    <p class="text-xs text-muted-foreground mb-1">Seri</p>
                    <p class="text-xl font-bold tabular-nums text-foreground">{{ oddsSummary.h2h.draw.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h.implied_draw * 100) }}%</p>
                  </div>
                  <div class="text-center p-3 rounded-xl bg-[#53CBF3]/10 border border-[#53CBF3]/20">
                    <p class="text-xs text-muted-foreground mb-1">Tandang</p>
                    <p class="text-xl font-bold tabular-nums text-[#0a5f80]">{{ oddsSummary.h2h.away.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h.implied_away * 100) }}%</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- Over/Under — semua line -->
            <div v-if="oddsSummary.totals_lines?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Over / Under</p>
              </div>
              <div class="divide-y divide-border">
                <div
                  v-for="t in oddsSummary.totals_lines"
                  :key="t.line"
                  class="px-5 py-3 grid grid-cols-3 items-center gap-4"
                >
                  <p class="text-sm font-semibold text-center text-muted-foreground tabular-nums">{{ t.line }}</p>
                  <div class="text-center">
                    <p class="text-xs text-muted-foreground mb-0.5">Over</p>
                    <p class="font-bold tabular-nums">{{ t.over.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground">{{ Math.round(t.implied_over * 100) }}%</p>
                  </div>
                  <div class="text-center">
                    <p class="text-xs text-muted-foreground mb-0.5">Under</p>
                    <p class="font-bold tabular-nums">{{ t.under.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground">{{ Math.round(t.implied_under * 100) }}%</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- Asian Handicap — semua line -->
            <div v-if="oddsSummary.spreads_lines?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Asian Handicap</p>
              </div>
              <div class="divide-y divide-border">
                <div
                  v-for="s in oddsSummary.spreads_lines"
                  :key="s.line"
                  class="px-5 py-3 grid grid-cols-3 items-center gap-4"
                >
                  <p class="text-sm font-semibold text-center text-muted-foreground tabular-nums">
                    {{ s.line > 0 ? '+' : '' }}{{ s.line }}
                  </p>
                  <div class="text-center">
                    <p class="text-xs text-muted-foreground mb-0.5">Kandang</p>
                    <p class="font-bold tabular-nums text-[#5478FF]">{{ s.home.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground">{{ Math.round(s.implied_home * 100) }}%</p>
                  </div>
                  <div class="text-center">
                    <p class="text-xs text-muted-foreground mb-0.5">Tandang</p>
                    <p class="font-bold tabular-nums text-[#0a5f80]">{{ s.away.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground">{{ Math.round(s.implied_away * 100) }}%</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- EU Handicap (derived: EU-2=AH-2.5, EU-1=AH-1.5, EU0=1X2, EU+1=DC).
                 Tabel ini tetap menampilkan garis 0 sebagai INFORMASI HARGA — yang
                 di-retire 2026-07-28 adalah kelayakannya jadi PICK, bukan tampilannya.
                 Catatan: bandar tak menguotasi EU handicap, semua baris di sini
                 sintetis (lihat backend/core/eu_anchor.py). -->
            <div v-if="graphOdds?.markets?.eu_handicap?.lines?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30 flex items-center gap-2">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">EU Handicap</p>
                <span class="text-[9px] px-1.5 py-0.5 rounded bg-muted text-muted-foreground/60 font-mono">derived</span>
              </div>
              <div class="divide-y divide-border">
                <div
                  v-for="eu in graphOdds.markets.eu_handicap.lines"
                  :key="eu.line"
                  class="px-5 py-3 grid items-center gap-3"
                  :style="eu.draw != null ? 'grid-template-columns:80px 1fr 1fr 1fr' : 'grid-template-columns:80px 1fr 1fr'"
                >
                  <div>
                    <p class="text-sm font-bold tabular-nums text-center">{{ eu.line > 0 ? '+' : '' }}{{ eu.line }}</p>
                    <!-- `label` dibangun backend (odds_service._build_eu_lines, mis.
                         "EU 0 (1X2)") tapi dulu tak pernah dirender — UI hanya mencetak
                         `source` mentah. Sekarang label dulu, source sbg fallback. -->
                    <p class="text-[9px] text-muted-foreground/60 text-center font-mono leading-tight">{{ eu.label ?? eu.source }}</p>
                    <p v-if="eu.line === 0" class="text-[9px] text-amber-600 text-center leading-tight">pensiun</p>
                  </div>
                  <div class="text-center">
                    <p class="text-[10px] text-muted-foreground mb-0.5">Kandang</p>
                    <p class="font-bold tabular-nums text-[#5478FF]">{{ eu.home?.toFixed(2) ?? '—' }}</p>
                  </div>
                  <div v-if="eu.draw != null" class="text-center">
                    <p class="text-[10px] text-muted-foreground mb-0.5">Seri</p>
                    <p class="font-bold tabular-nums">{{ eu.draw.toFixed(2) }}</p>
                  </div>
                  <div class="text-center">
                    <p class="text-[10px] text-muted-foreground mb-0.5">Tandang</p>
                    <p class="font-bold tabular-nums text-[#0a5f80]">{{ eu.away?.toFixed(2) ?? '—' }}</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- BTTS -->
            <div v-if="oddsSummary.btts" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Both Teams to Score</p>
              </div>
              <div class="px-5 py-4 grid grid-cols-2 gap-4">
                <div class="text-center p-3 rounded-xl bg-emerald-50 border border-emerald-200">
                  <p class="text-xs text-muted-foreground mb-1">Ya</p>
                  <p class="text-xl font-bold tabular-nums text-emerald-700">{{ oddsSummary.btts.home_odds.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.btts.implied_yes * 100) }}%</p>
                </div>
                <div class="text-center p-3 rounded-xl bg-rose-50 border border-rose-200">
                  <p class="text-xs text-muted-foreground mb-1">Tidak</p>
                  <p class="text-xl font-bold tabular-nums text-rose-700">{{ oddsSummary.btts.away_odds.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.btts.implied_no * 100) }}%</p>
                </div>
              </div>
            </div>

            <!-- Double Chance -->
            <div v-if="oddsSummary.double_chance" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Double Chance</p>
              </div>
              <div class="px-5 py-4 grid grid-cols-3 gap-3">
                <div v-if="oddsSummary.double_chance['1X']" class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">1X</p>
                  <p class="text-lg font-bold tabular-nums">{{ oddsSummary.double_chance['1X']!.toFixed(2) }}</p>
                </div>
                <div v-if="oddsSummary.double_chance['12']" class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">12</p>
                  <p class="text-lg font-bold tabular-nums">{{ oddsSummary.double_chance['12']!.toFixed(2) }}</p>
                </div>
                <div v-if="oddsSummary.double_chance['X2']" class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">X2</p>
                  <p class="text-lg font-bold tabular-nums">{{ oddsSummary.double_chance['X2']!.toFixed(2) }}</p>
                </div>
              </div>
            </div>

            <!-- Draw No Bet -->
            <div v-if="oddsSummary.dnb" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Draw No Bet</p>
              </div>
              <div class="px-5 py-4 grid grid-cols-2 gap-4">
                <div class="text-center p-3 rounded-xl bg-[#5478FF]/5 border border-[#5478FF]/10">
                  <p class="text-xs text-muted-foreground mb-1">Kandang</p>
                  <p class="text-xl font-bold tabular-nums text-[#5478FF]">{{ oddsSummary.dnb.home.toFixed(2) }}</p>
                </div>
                <div class="text-center p-3 rounded-xl bg-[#53CBF3]/10 border border-[#53CBF3]/20">
                  <p class="text-xs text-muted-foreground mb-1">Tandang</p>
                  <p class="text-xl font-bold tabular-nums text-[#0a5f80]">{{ oddsSummary.dnb.away.toFixed(2) }}</p>
                </div>
              </div>
            </div>

            <!-- Half Time 1X2 -->
            <div v-if="oddsSummary.h2h_ht" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">1X2 Babak Pertama</p>
              </div>
              <div class="px-5 py-4">
                <div class="grid grid-cols-3 gap-3">
                  <div class="text-center p-3 rounded-xl bg-[#5478FF]/5 border border-[#5478FF]/10">
                    <p class="text-xs text-muted-foreground mb-1">Kandang</p>
                    <p class="text-xl font-bold tabular-nums text-[#5478FF]">{{ oddsSummary.h2h_ht.home.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h_ht.implied_home * 100) }}%</p>
                  </div>
                  <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                    <p class="text-xs text-muted-foreground mb-1">Seri</p>
                    <p class="text-xl font-bold tabular-nums text-foreground">{{ oddsSummary.h2h_ht.draw.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h_ht.implied_draw * 100) }}%</p>
                  </div>
                  <div class="text-center p-3 rounded-xl bg-[#53CBF3]/10 border border-[#53CBF3]/20">
                    <p class="text-xs text-muted-foreground mb-1">Tandang</p>
                    <p class="text-xl font-bold tabular-nums text-[#0a5f80]">{{ oddsSummary.h2h_ht.away.toFixed(2) }}</p>
                    <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.h2h_ht.implied_away * 100) }}%</p>
                  </div>
                </div>
              </div>
            </div>

            <!-- Cards O/U -->
            <div v-if="oddsSummary.cards_ou" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Kartu O/U (line {{ oddsSummary.cards_ou.line }})</p>
              </div>
              <div class="px-5 py-4 grid grid-cols-2 gap-4">
                <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">Over</p>
                  <p class="text-xl font-bold tabular-nums">{{ oddsSummary.cards_ou.over.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.cards_ou.implied_over * 100) }}%</p>
                </div>
                <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">Under</p>
                  <p class="text-xl font-bold tabular-nums">{{ oddsSummary.cards_ou.under.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.cards_ou.implied_under * 100) }}%</p>
                </div>
              </div>
            </div>

            <!-- Corners O/U -->
            <div v-if="oddsSummary.corners_ou" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Corners O/U (line {{ oddsSummary.corners_ou.line }})</p>
              </div>
              <div class="px-5 py-4 grid grid-cols-2 gap-4">
                <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">Over</p>
                  <p class="text-xl font-bold tabular-nums">{{ oddsSummary.corners_ou.over.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.corners_ou.implied_over * 100) }}%</p>
                </div>
                <div class="text-center p-3 rounded-xl bg-muted/30 border border-border">
                  <p class="text-xs text-muted-foreground mb-1">Under</p>
                  <p class="text-xl font-bold tabular-nums">{{ oddsSummary.corners_ou.under.toFixed(2) }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">{{ Math.round(oddsSummary.corners_ou.implied_under * 100) }}%</p>
                </div>
              </div>
            </div>

            <!-- Refresh -->
            <div class="flex justify-end">
              <button
                v-if="needsOddsRefresh"
                class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground px-3 py-1.5 rounded-lg hover:bg-muted transition-colors"
                :disabled="oddsScraping"
                @click="scrapeOdds"
              >
                <RefreshCw :class="['w-3.5 h-3.5', oddsScraping && 'animate-spin']" />
                Refresh Odds
              </button>
            </div>
          </template>
        </div>

        <!-- ┌─────────────────────────────────────┐
             │  TAB 4: LINEUP                      │
             └─────────────────────────────────────┘ -->
        <div v-else-if="activeTab === 'lineup'" data-tour="lineup-section" class="space-y-6">
          <!-- Loading -->
          <template v-if="lineupPending">
            <div class="grid grid-cols-2 gap-6">
              <div class="bg-card rounded-2xl border border-border p-6 space-y-3">
                <Skeleton class="h-5 w-32" />
                <Skeleton v-for="i in 11" :key="i" class="h-4 w-full" />
              </div>
              <div class="bg-card rounded-2xl border border-border p-6 space-y-3">
                <Skeleton class="h-5 w-32" />
                <Skeleton v-for="i in 11" :key="i" class="h-4 w-full" />
              </div>
            </div>
          </template>

          <!-- Tidak ada lineup -->
          <template v-else-if="!lineup?.home_starting?.length">
            <div class="bg-card rounded-2xl border border-border p-12 flex flex-col items-center gap-5 text-center">
              <Users class="w-10 h-10 text-muted-foreground" />
              <div class="space-y-1">
                <p class="font-semibold">Belum ada lineup</p>
                <p class="text-sm text-muted-foreground">
                  Data lineup belum tersedia di graph match detail.
                </p>
              </div>
              <button
                data-tour="scrape-lineup"
                :disabled="lineupScraping"
                class="flex items-center gap-2 px-5 py-2.5 rounded-xl font-semibold text-sm transition-all"
                :class="lineupScraping ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#53CBF3]/20 text-[#0a5f80] hover:bg-[#53CBF3]/30'"
                @click="scrapeLineup"
              >
                <Loader2 v-if="lineupScraping" class="w-4 h-4 animate-spin" />
                <Users v-else class="w-4 h-4" />
                {{ lineupScraping ? 'Mengambil data…' : 'Scrape All Match Data' }}
              </button>
              <p v-if="lineupScrapeError" class="text-xs text-sky-700 max-w-md">
                {{ lineupScrapeError }}
              </p>
            </div>
          </template>

          <!-- Ada lineup -->
          <template v-else>
            <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div class="bg-card rounded-2xl border border-border p-4">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-1">Confirmed starters</p>
                <p class="text-2xl font-bold tabular-nums">{{ graphLineup?.counts?.starters ?? lineup.home_starting?.length ?? 0 }}</p>
              </div>
              <div class="bg-card rounded-2xl border border-border p-4">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-1">Squad/profile stats</p>
                <p class="text-2xl font-bold tabular-nums">{{ graphPlayerStats?.counts?.rows ?? 0 }}</p>
              </div>
              <div class="bg-card rounded-2xl border border-border p-4">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-1">Stats type</p>
                <p class="text-sm font-semibold">Pre-match player profile stats</p>
              </div>
            </div>

            <details class="bg-card rounded-2xl border border-border p-4 text-xs text-muted-foreground">
              <summary class="cursor-pointer font-semibold text-foreground">Graph binding debug</summary>
              <div class="grid grid-cols-2 md:grid-cols-5 gap-2 mt-3">
                <span>lineup players: {{ lineupStatsDebug.lineupPlayers }}</span>
                <span>player stats rows: {{ lineupStatsDebug.playerStatsRows }}</span>
                <span>joined lineup stats: {{ lineupStatsDebug.joinedLineupStats }}</span>
                <span>missing lineup stats: {{ lineupStatsDebug.missingLineupStats }}</span>
                <span>stats_type: {{ lineupStatsDebug.statsType }}</span>
              </div>
            </details>

            <!-- Formasi visual: kedua tim dalam satu lapangan horizontal -->
            <div v-if="lineup!.home_formation && lineup!.away_formation" class="space-y-1.5">
              <div class="flex items-center justify-between px-1">
                <p class="text-xs font-semibold text-[#5478FF]">
                  {{ match!.home_team }} · {{ lineup!.home_formation }}
                </p>
                <p class="text-xs font-semibold text-[#0a5f80]">
                  {{ lineup!.away_formation }} · {{ match!.away_team }}
                </p>
              </div>
              <FormationPitch
                :home-formation="lineup!.home_formation"
                :home-players="lineup!.home_starting ?? []"
                home-dot-class="bg-[#5478FF]"
                :away-formation="lineup!.away_formation"
                :away-players="lineup!.away_starting ?? []"
                away-dot-class="bg-[#53CBF3]"
                @player-click="(name, side) => openPlayerDetail(name, side === 'home' ? match!.home_team : match!.away_team)"
              />
            </div>

            <div class="grid grid-cols-2 gap-6">

              <!-- Home team -->
              <div class="bg-card rounded-2xl border border-border p-5 space-y-4">
                <!-- Header -->
                <div class="flex items-center justify-between">
                  <p class="font-semibold text-[#5478FF] truncate">{{ match!.home_team }}</p>
                  <span
                    v-if="lineup!.home_formation"
                    class="text-xs px-2 py-1 rounded-md bg-[#5478FF]/10 text-[#5478FF] font-mono font-bold shrink-0 ml-2"
                  >{{ lineup!.home_formation }}</span>
                </div>

                <!-- Starting XI -->
                <div>
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Starting XI</p>
                  <div
                    v-for="(player, i) in lineup!.home_starting"
                    :key="player.name"
                    class="flex items-center gap-2 py-1.5 border-b border-border/40 last:border-0 cursor-pointer hover:bg-muted/50 rounded px-1 -mx-1"
                    @click="openPlayerDetail(player.name, match!.home_team, player.fotmob_player_id)"
                  >
                    <!-- Nomor punggung -->
                    <span class="text-[11px] text-muted-foreground/60 w-5 text-right tabular-nums shrink-0">
                      {{ player.number ?? (i + 1) }}
                    </span>
                    <!-- Nama -->
                    <span class="text-sm font-medium flex-1 truncate">{{ player.name }}</span>
                    <!-- Gol match -->
                    <span v-if="(pmStat(player.fotmob_player_id)?.goals ?? 0) > 0" class="text-[11px] shrink-0" title="Gol">⚽{{ pmStat(player.fotmob_player_id)?.goals }}</span>
                    <!-- Rating match (FotMob per-match) -->
                    <span
                      v-if="pmStat(player.fotmob_player_id)?.rating != null"
                      :class="['text-[11px] font-bold px-1.5 py-0.5 rounded shrink-0 tabular-nums', ratingBadgeCls(pmStat(player.fotmob_player_id)?.rating)]"
                    >{{ pmStat(player.fotmob_player_id)?.rating?.toFixed(1) }}</span>
                    <!-- Posisi -->
                    <span
                      v-if="player.position"
                      :class="[
                        'text-[10px] font-bold px-1.5 py-0.5 rounded shrink-0',
                        player.position === 'G' ? 'bg-amber-100 text-amber-700' :
                        player.position === 'D' ? 'bg-[#5478FF]/10 text-[#5478FF]' :
                        player.position === 'M' ? 'bg-emerald-100 text-emerald-700' :
                        'bg-rose-100 text-rose-600',
                      ]"
                    >{{ player.position }}</span>
                  </div>
                </div>

                <!-- Absen / Doubt -->
                <div v-if="lineup!.home_missing?.length" class="border-t border-border pt-3 space-y-1">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Absen / Ragukan</p>
                  <div
                    v-for="p in lineup!.home_missing"
                    :key="p.name"
                    class="flex items-center gap-2 py-1 cursor-pointer hover:bg-muted/50 rounded px-1 -mx-1"
                    @click="openPlayerDetail(p.name, match!.home_team)"
                  >
                    <XCircle
                      :class="[
                        'w-3.5 h-3.5 shrink-0',
                        p.type === 'doubtful' ? 'text-amber-400' : 'text-rose-400',
                      ]"
                    />
                    <span class="text-sm text-muted-foreground flex-1 truncate">{{ p.name }}</span>
                    <span
                      v-if="p.type"
                      :class="[
                        'text-[10px] font-bold px-1.5 py-0.5 rounded shrink-0',
                        p.type === 'doubtful' ? 'bg-amber-100 text-amber-700' : 'bg-rose-100 text-rose-600',
                      ]"
                    >{{ p.type === 'doubtful' ? 'Doubt' : 'Out' }}</span>
                  </div>
                </div>

                <!-- Manajer -->
                <div v-if="lineup!.home_manager" class="pt-2 border-t border-border flex items-center gap-2">
                  <span class="text-xs text-muted-foreground shrink-0">Manajer:</span>
                  <span class="text-sm font-medium truncate">{{ lineup!.home_manager }}</span>
                </div>
              </div>

              <!-- Away team -->
              <div class="bg-card rounded-2xl border border-border p-5 space-y-4">
                <!-- Header -->
                <div class="flex items-center justify-between">
                  <p class="font-semibold text-[#0a5f80] truncate">{{ match!.away_team }}</p>
                  <span
                    v-if="lineup!.away_formation"
                    class="text-xs px-2 py-1 rounded-md bg-[#53CBF3]/10 text-[#0a5f80] font-mono font-bold shrink-0 ml-2"
                  >{{ lineup!.away_formation }}</span>
                </div>

                <!-- Starting XI -->
                <div>
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Starting XI</p>
                  <div
                    v-for="(player, i) in lineup!.away_starting"
                    :key="player.name"
                    class="flex items-center gap-2 py-1.5 border-b border-border/40 last:border-0 cursor-pointer hover:bg-muted/50 rounded px-1 -mx-1"
                    @click="openPlayerDetail(player.name, match!.away_team, player.fotmob_player_id)"
                  >
                    <span class="text-[11px] text-muted-foreground/60 w-5 text-right tabular-nums shrink-0">
                      {{ player.number ?? (i + 1) }}
                    </span>
                    <span class="text-sm font-medium flex-1 truncate">{{ player.name }}</span>
                    <span v-if="(pmStat(player.fotmob_player_id)?.goals ?? 0) > 0" class="text-[11px] shrink-0" title="Gol">⚽{{ pmStat(player.fotmob_player_id)?.goals }}</span>
                    <span
                      v-if="pmStat(player.fotmob_player_id)?.rating != null"
                      :class="['text-[11px] font-bold px-1.5 py-0.5 rounded shrink-0 tabular-nums', ratingBadgeCls(pmStat(player.fotmob_player_id)?.rating)]"
                    >{{ pmStat(player.fotmob_player_id)?.rating?.toFixed(1) }}</span>
                    <span
                      v-if="player.position"
                      :class="[
                        'text-[10px] font-bold px-1.5 py-0.5 rounded shrink-0',
                        player.position === 'G' ? 'bg-amber-100 text-amber-700' :
                        player.position === 'D' ? 'bg-[#5478FF]/10 text-[#5478FF]' :
                        player.position === 'M' ? 'bg-emerald-100 text-emerald-700' :
                        'bg-rose-100 text-rose-600',
                      ]"
                    >{{ player.position }}</span>
                  </div>
                </div>

                <!-- Absen / Doubt -->
                <div v-if="lineup!.away_missing?.length" class="border-t border-border pt-3 space-y-1">
                  <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-2">Absen / Ragukan</p>
                  <div
                    v-for="p in lineup!.away_missing"
                    :key="p.name"
                    class="flex items-center gap-2 py-1 cursor-pointer hover:bg-muted/50 rounded px-1 -mx-1"
                    @click="openPlayerDetail(p.name, match!.away_team)"
                  >
                    <XCircle
                      :class="[
                        'w-3.5 h-3.5 shrink-0',
                        p.type === 'doubtful' ? 'text-amber-400' : 'text-rose-400',
                      ]"
                    />
                    <span class="text-sm text-muted-foreground flex-1 truncate">{{ p.name }}</span>
                    <span
                      v-if="p.type"
                      :class="[
                        'text-[10px] font-bold px-1.5 py-0.5 rounded shrink-0',
                        p.type === 'doubtful' ? 'bg-amber-100 text-amber-700' : 'bg-rose-100 text-rose-600',
                      ]"
                    >{{ p.type === 'doubtful' ? 'Doubt' : 'Out' }}</span>
                  </div>
                </div>

                <!-- Manajer -->
                <div v-if="lineup!.away_manager" class="pt-2 border-t border-border flex items-center gap-2">
                  <span class="text-xs text-muted-foreground shrink-0">Manajer:</span>
                  <span class="text-sm font-medium truncate">{{ lineup!.away_manager }}</span>
                </div>
              </div>

            </div>

            <!-- Actions row: Refresh Lineup + Refresh Match Data -->
            <div class="space-y-1.5">
              <p v-if="lineupScrapeError" class="text-xs text-destructive">{{ lineupScrapeError }}</p>
              <div class="flex items-center justify-between flex-wrap gap-2">
                <p class="text-xs text-muted-foreground">
                  FotMob match graph data
                </p>
                <div class="flex items-center gap-2 ml-auto">
                  <button
                    :disabled="scrapeAllRunning || lineupScraping"
                    :class="[
                      'flex items-center gap-1.5 text-sm px-3 py-1.5 rounded-lg transition-colors disabled:opacity-40',
                      'text-muted-foreground hover:text-foreground hover:bg-muted',
                    ]"
                    @click="scrapeAllMatchData"
                  >
                    <Loader2 v-if="scrapeAllRunning" class="w-3.5 h-3.5 animate-spin" />
                    <Users v-else class="w-3.5 h-3.5" />
                    {{ scrapeAllRunning ? 'Scraping...' : 'Refresh Match Data' }}
                  </button>
                  <button
                    class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground px-3 py-1.5 rounded-lg hover:bg-muted transition-colors disabled:opacity-40"
                    :disabled="lineupScraping || scrapeAllRunning"
                    @click="scrapeLineup"
                  >
                    <Loader2 v-if="lineupScraping" class="w-3.5 h-3.5 animate-spin" />
                    <RefreshCw v-else class="w-3.5 h-3.5" />
                    {{ lineupScraping ? 'Refreshing...' : 'Refresh Lineup & Stats' }}
                  </button>
                </div>
              </div>
            </div>
          </template>
        </div>

        <!-- ┌─────────────────────────────────────┐
             │  TAB 5: H2H                         │
             └─────────────────────────────────────┘ -->
        <div v-else-if="activeTab === 'h2h'" class="space-y-5">

          <!-- Loading -->
          <template v-if="h2hLoading">
            <div class="bg-card rounded-2xl border border-border p-6 space-y-3">
              <Skeleton class="h-12 w-full" />
              <Skeleton v-for="i in 5" :key="i" class="h-10 w-full" />
            </div>
          </template>

          <!-- Belum ada data -->
          <template v-else-if="!h2hData || h2hData.status === 'NOT_SCRAPED'">
            <div class="bg-card rounded-2xl border border-border p-12 flex flex-col items-center gap-5 text-center">
              <Clock class="w-10 h-10 text-muted-foreground" />
              <div class="space-y-1">
                <p class="font-semibold">Belum ada data H2H</p>
                <p class="text-sm text-muted-foreground">Jalankan Scrape All Match Data untuk mengambil data.</p>
              </div>
              <button
                :disabled="lineupScraping"
                class="flex items-center gap-2 px-5 py-2.5 rounded-xl font-semibold text-sm transition-all"
                :class="lineupScraping ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#53CBF3]/20 text-[#0a5f80] hover:bg-[#53CBF3]/30'"
                @click="scrapeLineup"
              >
                <Loader2 v-if="lineupScraping" class="w-4 h-4 animate-spin" />
                <Clock v-else class="w-4 h-4" />
                {{ lineupScraping ? 'Mengambil data…' : 'Scrape All Match Data' }}
              </button>
            </div>
          </template>

          <!-- Ada data -->
          <template v-else>

            <!-- ── Form strip ringkasan ── -->
            <div v-if="h2hData.recent_form?.home?.length || h2hData.recent_form?.away?.length"
              class="bg-card rounded-2xl border border-border p-4 space-y-3">
              <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Form 5 Match Terakhir</p>
              <!-- home strip -->
              <div v-if="h2hData.recent_form.home?.length" class="flex items-center gap-3">
                <span class="text-xs text-muted-foreground w-28 shrink-0 truncate flex items-center gap-1.5">
                  <span class="w-2 h-2 rounded-full bg-[#5478FF] shrink-0" />
                  {{ match!.home_team }}
                </span>
                <div class="flex gap-1">
                  <span
                    v-for="f in h2hData.recent_form.home"
                    :key="f.order"
                    :title="`vs ${f.opponent_name} ${f.team_score}-${f.opponent_score} (${f.date || ''})`"
                    :class="[
                      'w-6 h-6 rounded-full flex items-center justify-center text-[10px] font-bold text-white cursor-default',
                      f.result === 'W' ? 'bg-emerald-500' : f.result === 'L' ? 'bg-rose-500' : 'bg-zinc-400',
                    ]"
                  >{{ f.result }}</span>
                </div>
              </div>
              <!-- away strip -->
              <div v-if="h2hData.recent_form.away?.length" class="flex items-center gap-3">
                <span class="text-xs text-muted-foreground w-28 shrink-0 truncate flex items-center gap-1.5">
                  <span class="w-2 h-2 rounded-full bg-[#53CBF3] shrink-0" />
                  {{ match!.away_team }}
                </span>
                <div class="flex gap-1">
                  <span
                    v-for="f in h2hData.recent_form.away"
                    :key="f.order"
                    :title="`vs ${f.opponent_name} ${f.team_score}-${f.opponent_score} (${f.date || ''})`"
                    :class="[
                      'w-6 h-6 rounded-full flex items-center justify-center text-[10px] font-bold text-white cursor-default',
                      f.result === 'W' ? 'bg-emerald-500' : f.result === 'L' ? 'bg-rose-500' : 'bg-zinc-400',
                    ]"
                  >{{ f.result }}</span>
                </div>
              </div>
              <p v-if="h2hData.form_source" class="text-[10px] text-muted-foreground/50 pt-0.5">
                Sumber: {{ h2hData.form_source }}
              </p>
            </div>

            <!-- ── Form detail per tim (2 kolom) ── -->
            <div v-if="h2hData.recent_form?.home?.length || h2hData.recent_form?.away?.length"
              class="grid grid-cols-2 gap-3">
              <!-- Home form detail -->
              <div class="bg-card rounded-2xl border border-border overflow-hidden">
                <div class="px-3 py-2 border-b border-border bg-muted/30 flex items-center gap-2">
                  <span class="w-2 h-2 rounded-full bg-[#5478FF] shrink-0" />
                  <p class="text-xs font-bold text-muted-foreground truncate">{{ match!.home_team }}</p>
                </div>
                <div class="divide-y divide-border/50">
                  <div
                    v-for="f in (h2hData.recent_form.home || [])"
                    :key="f.order"
                    class="flex items-center gap-2 px-3 py-2"
                  >
                    <!-- result dot -->
                    <span :class="[
                      'w-5 h-5 rounded-full flex items-center justify-center text-[9px] font-bold text-white shrink-0',
                      f.result === 'W' ? 'bg-emerald-500' : f.result === 'L' ? 'bg-rose-500' : 'bg-zinc-400',
                    ]">{{ f.result }}</span>
                    <!-- info -->
                    <div class="flex-1 min-w-0">
                      <p class="text-[10px] font-medium truncate leading-tight">
                        <span v-if="f.venue_side" class="text-muted-foreground mr-0.5">{{ f.venue_side === 'home' ? 'vs' : '@' }}</span>
                        {{ f.opponent_name }}
                        <span class="font-bold ml-1">{{ f.team_score }}-{{ f.opponent_score }}</span>
                      </p>
                      <p class="text-[9px] text-muted-foreground/60 truncate">{{ f.competition || '—' }}</p>
                    </div>
                    <!-- date -->
                    <span class="text-[9px] text-muted-foreground/50 shrink-0 tabular-nums">
                      {{ f.date ? new Date(f.date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit' }) : '—' }}
                    </span>
                  </div>
                </div>
              </div>

              <!-- Away form detail -->
              <div class="bg-card rounded-2xl border border-border overflow-hidden">
                <div class="px-3 py-2 border-b border-border bg-muted/30 flex items-center gap-2">
                  <span class="w-2 h-2 rounded-full bg-[#53CBF3] shrink-0" />
                  <p class="text-xs font-bold text-muted-foreground truncate">{{ match!.away_team }}</p>
                </div>
                <div class="divide-y divide-border/50">
                  <div
                    v-for="f in (h2hData.recent_form.away || [])"
                    :key="f.order"
                    class="flex items-center gap-2 px-3 py-2"
                  >
                    <span :class="[
                      'w-5 h-5 rounded-full flex items-center justify-center text-[9px] font-bold text-white shrink-0',
                      f.result === 'W' ? 'bg-emerald-500' : f.result === 'L' ? 'bg-rose-500' : 'bg-zinc-400',
                    ]">{{ f.result }}</span>
                    <div class="flex-1 min-w-0">
                      <p class="text-[10px] font-medium truncate leading-tight">
                        <span v-if="f.venue_side" class="text-muted-foreground mr-0.5">{{ f.venue_side === 'home' ? 'vs' : '@' }}</span>
                        {{ f.opponent_name }}
                        <span class="font-bold ml-1">{{ f.team_score }}-{{ f.opponent_score }}</span>
                      </p>
                      <p class="text-[9px] text-muted-foreground/60 truncate">{{ f.competition || '—' }}</p>
                    </div>
                    <span class="text-[9px] text-muted-foreground/50 shrink-0 tabular-nums">
                      {{ f.date ? new Date(f.date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit' }) : '—' }}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <!-- ── Previous Meetings ── -->
            <div v-if="h2hData.previous_meetings?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30 flex items-center justify-between">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">
                  Pertemuan Terakhir
                </p>
                <span class="text-xs text-muted-foreground">{{ h2hData.previous_meetings.length }} pertandingan</span>
              </div>

              <!-- Win/Draw/Loss tally from meetings -->
              <div class="px-5 py-3 border-b border-border">
                <div class="grid grid-cols-3 text-center gap-3">
                  <div>
                    <p class="text-xl font-bold text-[#5478FF]">
                      {{
                        h2hData.previous_meetings.filter((m: any) => {
                          const isHome = m.home_team_name === match!.home_team
                          const gs = isHome ? m.home_score : m.away_score
                          const gc = isHome ? m.away_score : m.home_score
                          return gs != null && gc != null && gs > gc
                        }).length
                      }}
                    </p>
                    <p class="text-[10px] text-muted-foreground truncate mt-0.5">{{ match!.home_team }}</p>
                  </div>
                  <div>
                    <p class="text-xl font-bold text-muted-foreground">
                      {{
                        h2hData.previous_meetings.filter((m: any) =>
                          m.home_score != null && m.home_score === m.away_score
                        ).length
                      }}
                    </p>
                    <p class="text-[10px] text-muted-foreground mt-0.5">Seri</p>
                  </div>
                  <div>
                    <p class="text-xl font-bold text-[#53CBF3]">
                      {{
                        h2hData.previous_meetings.filter((m: any) => {
                          const isHome = m.home_team_name === match!.home_team
                          const gs = isHome ? m.home_score : m.away_score
                          const gc = isHome ? m.away_score : m.home_score
                          return gs != null && gc != null && gs < gc
                        }).length
                      }}
                    </p>
                    <p class="text-[10px] text-muted-foreground truncate mt-0.5">{{ match!.away_team }}</p>
                  </div>
                </div>
              </div>

              <!-- Meeting rows -->
              <div class="divide-y divide-border">
                <div
                  v-for="(ev, i) in h2hData.previous_meetings.slice(0, 10)"
                  :key="i"
                  class="flex items-center gap-3 px-5 py-3"
                >
                  <!-- Date -->
                  <div class="w-14 shrink-0 text-center">
                    <p class="text-[10px] text-muted-foreground/70 tabular-nums font-medium">
                      {{ ev.date ? new Date(ev.date).getFullYear() : '—' }}
                    </p>
                    <p class="text-[10px] text-muted-foreground/50">
                      {{ ev.date ? new Date(ev.date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit' }) : '' }}
                    </p>
                  </div>

                  <!-- Teams + score stacked -->
                  <div class="flex-1 min-w-0 space-y-0.5">
                    <div class="flex items-center justify-between gap-1">
                      <span
                        :class="['text-xs truncate',
                          ev.home_score != null && ev.home_score > (ev.away_score ?? 0)
                            ? 'text-foreground font-semibold' : 'text-muted-foreground']"
                      >{{ ev.home_team_name }}</span>
                      <span v-if="ev.home_score != null"
                        :class="['text-xs font-bold shrink-0 tabular-nums',
                          ev.home_score > (ev.away_score ?? 0) ? 'text-foreground' : 'text-muted-foreground']"
                      >{{ ev.home_score }}</span>
                    </div>
                    <div class="flex items-center justify-between gap-1">
                      <span
                        :class="['text-xs truncate',
                          ev.away_score != null && ev.away_score > (ev.home_score ?? 0)
                            ? 'text-foreground font-semibold' : 'text-muted-foreground']"
                      >{{ ev.away_team_name }}</span>
                      <span v-if="ev.away_score != null"
                        :class="['text-xs font-bold shrink-0 tabular-nums',
                          ev.away_score > (ev.home_score ?? 0) ? 'text-foreground' : 'text-muted-foreground']"
                      >{{ ev.away_score }}</span>
                    </div>
                    <p v-if="ev.competition" class="text-[9px] text-muted-foreground/50 truncate">{{ ev.competition }}</p>
                  </div>

                  <!-- neutral badge -->
                  <span v-if="ev.is_neutral"
                    class="text-[9px] bg-muted text-muted-foreground px-1.5 py-0.5 rounded shrink-0">N</span>
                </div>
              </div>
              <p v-if="h2hData.meeting_source" class="px-5 py-2 text-[10px] text-muted-foreground/50 border-t border-border">
                Sumber: {{ h2hData.meeting_source }}
              </p>
            </div>

            <!-- Placeholder: previous meetings belum tersedia -->
            <div v-else class="bg-card rounded-2xl border border-border p-8 text-center space-y-2">
              <Clock class="w-8 h-8 text-muted-foreground mx-auto" />
              <p class="font-semibold text-sm">Belum ada riwayat pertemuan</p>
              <p class="text-xs text-muted-foreground">
                Jalankan <b>Scrape All Match Data</b> — WhoScored LiveScores akan di-scan otomatis untuk menemukan H2H.
              </p>
            </div>

          </template>
        </div>

        <!-- ══ TAB: STATS TIM (WhoScored) ═══════════════════════════════════ -->
        <div v-else-if="activeTab === 'players'" class="space-y-5">

          <!-- Header -->
          <div class="flex items-center justify-between flex-wrap gap-3">
            <div>
              <h2 class="font-semibold text-foreground">Statistik Tim</h2>
              <p class="text-xs text-muted-foreground mt-0.5">Data kompetisi dari WhoScored</p>
            </div>
            <button
              class="flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-medium bg-muted text-muted-foreground hover:text-foreground border border-border transition-colors"
              @click="wsStatsLoaded = false; fetchWsStats()"
            >
              <RefreshCw class="w-3.5 h-3.5" />
              Refresh
            </button>
          </div>

          <!-- No data state -->
          <div
            v-if="!wsStats || (!wsStats.home && !wsStats.away)"
            class="bg-card rounded-2xl border border-border p-12 text-center text-muted-foreground"
          >
            <TrendingUp class="w-10 h-10 mx-auto mb-3 opacity-40" />
            <p>Tidak ada data WhoScored untuk tim ini</p>
            <p class="text-xs mt-1">Data tersedia untuk tim WC 2026 (UEFA, CONMEBOL, CAF)</p>
          </div>

          <template v-else>
            <!-- Source badges -->
            <div class="flex gap-2 flex-wrap">
              <span
                v-if="wsStats.home"
                class="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full bg-[#5478FF]/10 text-[#5478FF] border border-[#5478FF]/20"
              >
                <span class="w-1.5 h-1.5 rounded-full bg-[#5478FF]" />
                {{ wsStats.home_team }}: {{ wsStats.home.competition }}
                <span class="text-[#5478FF]/60">({{ wsStats.home.apps }} match)</span>
              </span>
              <span
                v-if="wsStats.away"
                class="inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full bg-[#53CBF3]/10 text-[#0a5f80] border border-[#53CBF3]/20"
              >
                <span class="w-1.5 h-1.5 rounded-full bg-[#53CBF3]" />
                {{ wsStats.away_team }}: {{ wsStats.away.competition }}
                <span class="text-[#0a5f80]/60">({{ wsStats.away.apps }} match)</span>
              </span>
            </div>

            <!-- Comparison rows -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden divide-y divide-border">

              <!-- Helper macro: one comparison row -->
              <!-- [label, homeVal, awayVal, unit, higherIsBetter, precision] -->
              <template
                v-for="[label, hv, av, unit, hib, prec] in ([
                  ['Rating WS',              wsStats.home?.rating,            wsStats.away?.rating,            '',  true,  2],
                  ['── SERANGAN ──',         null, null, '', true, 0],
                  ['Goals / Match',          wsStats.home?.goals_pm,          wsStats.away?.goals_pm,          '',  true,  2],
                  ['Goals (excl. OG)',       wsStats.home?.goals_excl_own_total,    wsStats.away?.goals_excl_own_total,    '',  true,  2],
                  ['Shots / Match',          wsStats.home?.shots_pm,          wsStats.away?.shots_pm,          '',  true,  1],
                  ['Total Shots',            wsStats.home?.shots_for_total,   wsStats.away?.shots_for_total,   '',  true,  0],
                  ['Shots OT / Match',       wsStats.home?.shots_on_target_pm,wsStats.away?.shots_on_target_pm,'',  true,  1],
                  ['Shot Accuracy',          wsStats.home?.shot_on_target_rate != null ? wsStats.home.shot_on_target_rate*100 : null, wsStats.away?.shot_on_target_rate != null ? wsStats.away.shot_on_target_rate*100 : null, '%', true,  1],
                  ['Dribble Won / Match',    wsStats.home?.dribble_won_pm,    wsStats.away?.dribble_won_pm,    '',  true,  1],
                  ['Offside Given / Match',  wsStats.home?.offside_given_pm,  wsStats.away?.offside_given_pm,  '',  false, 1],
                  ['Foul Given / Match',     wsStats.home?.foul_given_pm,     wsStats.away?.foul_given_pm,     '',  true,  1],
                  ['── xG SERANGAN ──',      null, null, '', true, 0],
                  ['xG / Match',             wsStats.home?.xg_pm,             wsStats.away?.xg_pm,             '',  true,  3],
                  ['xG Total',               wsStats.home?.xg_total,          wsStats.away?.xg_total,          '',  true,  2],
                  ['xG / Shot',              wsStats.home?.xg_per_shot_for,       wsStats.away?.xg_per_shot_for,       '',  true,  3],
                  ['xG Diff (Gol−xG)',       wsStats.home?.xg_diff_for,           wsStats.away?.xg_diff_for,           '',  true,  2],
                  ['xG Diff / Match',        wsStats.home?.goals_for_minus_xg_pm,        wsStats.away?.goals_for_minus_xg_pm,        '',  true,  3],
                  ['── PERTAHANAN ──',       null, null, '', true, 0],
                  ['Shots Conc / Match',     wsStats.home?.shots_conceded_pm, wsStats.away?.shots_conceded_pm, '',  false, 1],
                  ['Total Shots Against',    wsStats.home?.shots_against_total,wsStats.away?.shots_against_total,'', false, 0],
                  ['Tackle / Match',         wsStats.home?.tackle_pm,         wsStats.away?.tackle_pm,         '',  true,  1],
                  ['Intercept / Match',      wsStats.home?.interception_pm,   wsStats.away?.interception_pm,   '',  true,  1],
                  ['Aerial Won / Match',     wsStats.home?.aerial_won_pm,     wsStats.away?.aerial_won_pm,     '',  true,  1],
                  ['── xGA PERTAHANAN ──',   null, null, '', true, 0],
                  ['xGA / Match',            wsStats.home?.xga_pm,            wsStats.away?.xga_pm,            '',  false, 3],
                  ['xGA Total',              wsStats.home?.xga_total,         wsStats.away?.xga_total,         '',  false, 2],
                  ['xGA / Shot Conceded',    wsStats.home?.xga_per_shot_against,      wsStats.away?.xga_per_shot_against,      '',  false, 3],
                  ['Goals Conc (dari xGA)',  wsStats.home?.goals_conceded_total, wsStats.away?.goals_conceded_total, '',  false, 2],
                  ['xGA Diff (GC−xGA)',      wsStats.home?.xg_diff_against,          wsStats.away?.xg_diff_against,          '',  false, 2],
                  ['── UMPAN & DISIPLIN ──', null, null, '', true, 0],
                  ['Possession',             wsStats.home?.possession != null ? wsStats.home.possession*100 : null, wsStats.away?.possession != null ? wsStats.away.possession*100 : null, '%', true, 1],
                  ['Pass Accuracy',          wsStats.home?.pass_pct != null ? wsStats.home.pass_pct*100 : null, wsStats.away?.pass_pct != null ? wsStats.away.pass_pct*100 : null, '%', true, 1],
                  ['Fouls / Match',          wsStats.home?.fouls_pm,          wsStats.away?.fouls_pm,          '',  false, 1],
                  ['Yellow / Match',         wsStats.home?.yellow_pm,         wsStats.away?.yellow_pm,         '',  false, 2],
                  ['Red / Match',            wsStats.home?.red_pm,            wsStats.away?.red_pm,            '',  false, 2],
                ] as [string, number|null|undefined, number|null|undefined, string, boolean, number][])"
                :key="label"
              >
                <!-- Section header rows -->
                <div
                  v-if="label.startsWith('──')"
                  class="px-5 py-1.5 bg-muted/30"
                >
                  <span class="text-[9px] font-bold uppercase tracking-widest text-muted-foreground">{{ label.replace(/──\s*|\s*──/g, '') }}</span>
                </div>

                <!-- Data rows -->
                <div v-else-if="hv != null || av != null" class="px-5 py-3">
                  <!-- Label -->
                  <div class="flex items-center justify-between mb-2">
                    <span class="text-xs text-muted-foreground font-medium">{{ label }}</span>
                  </div>

                  <!-- Values + bar -->
                  <div class="flex items-center gap-3">
                    <!-- Home value -->
                    <span
                      class="text-sm font-bold tabular-nums w-16 text-right shrink-0"
                      :class="hv != null && av != null
                        ? (hib ? (hv > av ? 'text-[#5478FF]' : hv < av ? 'text-muted-foreground' : 'text-foreground')
                                : (hv < av ? 'text-[#5478FF]' : hv > av ? 'text-muted-foreground' : 'text-foreground'))
                        : 'text-foreground'"
                    >
                      {{ hv != null ? (unit === '%' ? hv.toFixed(prec) + '%' : hv.toFixed(prec)) : '—' }}
                    </span>

                    <!-- Comparison bar -->
                    <div class="flex-1 flex h-2 rounded-full overflow-hidden bg-muted gap-0">
                      <div
                        class="h-full rounded-l-full transition-all duration-500"
                        :class="hv != null && av != null
                          ? (hib ? (hv >= av ? 'bg-[#5478FF]' : 'bg-[#5478FF]/40') : (hv <= av ? 'bg-[#5478FF]' : 'bg-[#5478FF]/40'))
                          : 'bg-[#5478FF]/40'"
                        :style="{
                          width: hv != null && av != null && (hv + av) > 0
                            ? `${(hv / (hv + av)) * 100}%`
                            : hv != null ? '50%' : '0%'
                        }"
                      />
                      <div
                        class="h-full rounded-r-full transition-all duration-500"
                        :class="hv != null && av != null
                          ? (hib ? (av >= hv ? 'bg-[#53CBF3]' : 'bg-[#53CBF3]/40') : (av <= hv ? 'bg-[#53CBF3]' : 'bg-[#53CBF3]/40'))
                          : 'bg-[#53CBF3]/40'"
                        :style="{
                          width: hv != null && av != null && (hv + av) > 0
                            ? `${(av / (hv + av)) * 100}%`
                            : av != null ? '50%' : '0%'
                        }"
                      />
                    </div>

                    <!-- Away value -->
                    <span
                      class="text-sm font-bold tabular-nums w-16 shrink-0"
                      :class="hv != null && av != null
                        ? (hib ? (av > hv ? 'text-[#0a5f80]' : av < hv ? 'text-muted-foreground' : 'text-foreground')
                                : (av < hv ? 'text-[#0a5f80]' : av > hv ? 'text-muted-foreground' : 'text-foreground'))
                        : 'text-foreground'"
                    >
                      {{ av != null ? (unit === '%' ? av.toFixed(prec) + '%' : av.toFixed(prec)) : '—' }}
                    </span>
                  </div>
                </div>
              </template>
            </div>

            <!-- Team name legend -->
            <div class="flex items-center justify-between text-xs text-muted-foreground px-1">
              <span class="flex items-center gap-1.5">
                <span class="w-3 h-2 rounded bg-[#5478FF] inline-block" />
                {{ wsStats.home_team }}
              </span>
              <span class="flex items-center gap-1.5">
                {{ wsStats.away_team }}
                <span class="w-3 h-2 rounded bg-[#53CBF3] inline-block" />
              </span>
            </div>

            <!-- Scraped at -->
            <p v-if="wsStats.scraped_at" class="text-[11px] text-muted-foreground/60 text-center">
              Data di-scrape: {{ wsStats.scraped_at }}
            </p>
          </template>
        </div>
        <!-- /tab players -->

      </div>
      <!-- /tab content -->
    </template>

    <!-- Player detail (klik pemain di lineup) -->
    <PlayerDetailSheet
      :open="playerDetailOpen"
      :name="playerDetailName"
      :team="playerDetailTeam"
      :fotmob-player-id="playerDetailFotmobId"
      :graph-stats="playerDetailGraphStats"
      :stats-type="graphPlayerStats?.stats_type ?? null"
      :debug-info="lineupStatsDebug"
      @close="playerDetailOpen = false"
    />
  </div>
</template>
