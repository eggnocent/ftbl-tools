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
}

interface BestBet {
  market: string
  selection: string
  line?: number | null
  confidence: number
  odds?: number | null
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
  predictions: Prediction[]
  best_bet?: BestBet | null
  forebet_url?: string | null
  forebet_data?: Record<string, unknown> | null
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

watch(
  () => match.value?.league,
  (league) => {
    if (league) fetchStandings()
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

// ─── Team stats ───────────────────────────────────────────────────────────────

const homeStats = ref<TeamStats | null>(null)
const awayStats = ref<TeamStats | null>(null)
const statsPending = ref(false)

async function fetchTeamStats() {
  if (!match.value) return
  statsPending.value = true
  try {
    const [h, a] = await Promise.all([
      $fetch<TeamStats[]>('/stats', {
        baseURL: config.public.apiBase,
        query: { team: match.value.home_team },
      }).catch(() => null),
      $fetch<TeamStats[]>('/stats', {
        baseURL: config.public.apiBase,
        query: { team: match.value.away_team },
      }).catch(() => null),
    ])
    homeStats.value = h?.[0] ?? null
    awayStats.value = a?.[0] ?? null
  } finally {
    statsPending.value = false
  }
}

// ─── Odds ─────────────────────────────────────────────────────────────────────

const oddsData = ref<OddsData | null>(null)
const oddsPending = ref(false)
const oddsScraping = ref(false)

async function fetchOdds() {
  oddsPending.value = true
  try {
    const data = await $fetch<OddsData>(`/odds/${matchId.value}`, {
      baseURL: config.public.apiBase,
    })
    oddsData.value = data
  } catch {
    oddsData.value = null
  } finally {
    oddsPending.value = false
  }
}

async function scrapeOdds() {
  if (oddsScraping.value) return
  oddsScraping.value = true
  try {
    await $fetch(`/scrape/odds/${matchId.value}`, {
      baseURL: config.public.apiBase,
      method: 'POST',
    })
    // poll sampai data ada
    let attempts = 0
    const poll = setInterval(async () => {
      attempts++
      await fetchOdds()
      if (oddsSummary.value != null || attempts >= 12) {
        clearInterval(poll)
        oddsScraping.value = false
      }
    }, 5000)
  } catch {
    oddsScraping.value = false
  }
}

// ─── Lineup ───────────────────────────────────────────────────────────────────

const lineup = ref<Lineup | null>(null)
const lineupPending = ref(false)
const lineupScraping = ref(false)

async function fetchLineup() {
  lineupPending.value = true
  try {
    const data = await $fetch<Lineup>(
      `/scrape/sofascore/${matchId.value}`,
      { baseURL: config.public.apiBase }
    )
    lineup.value = data
  } catch {
    lineup.value = null
  } finally {
    lineupPending.value = false
  }
}

async function scrapeLineup() {
  if (lineupScraping.value) return
  lineupScraping.value = true
  try {
    await $fetch(`/scrape/sofascore/${matchId.value}`, {
      baseURL: config.public.apiBase,
      method: 'POST',
    })
    let attempts = 0
    const poll = setInterval(async () => {
      attempts++
      await fetchLineup()
      if (lineup.value?.home_starting?.length || attempts >= 12) {
        clearInterval(poll)
        lineupScraping.value = false
      }
    }, 5000)
  } catch {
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

const MARKET_ORDER = ['1x2', 'asian_handicap', 'over_under', 'btts', 'eu_handicap']
const TYPE_LABELS: Record<string, string> = {
  '1x2': '1X2',
  asian_handicap: 'Asian Handicap',
  over_under: 'Over/Under',
  btts: 'BTTS',
  eu_handicap: 'EU Handicap',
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
  })
}

// ─── Tab lazy loading ─────────────────────────────────────────────────────────

const statsLoaded = ref(false)
const oddsLoaded = ref(false)
const lineupLoaded = ref(false)

watch(activeTab, (tab) => {
  if (tab === 'statistik' && !statsLoaded.value) {
    statsLoaded.value = true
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
  if (tab === 'players' && !playerStatsLoaded.value) {
    playerStatsLoaded.value = true
    fetchPlayerStats()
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

const oddsSummary = computed(() => oddsData.value?.summary ?? null)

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

// ─── Forebet manual scrape ────────────────────────────────────────────────────

const forebetUrlInput   = ref('')

// Pre-populate input dari forebet_url yang sudah ada di DB
watch(
  () => match.value?.forebet_url,
  (url) => { if (url && !forebetUrlInput.value) forebetUrlInput.value = url },
  { immediate: true }
)
const forebetManualScraping = ref(false)
let forebetManualPoll: ReturnType<typeof setInterval> | null = null

async function scrapeForebetManual() {
  const url = forebetUrlInput.value.trim()
  if (!url || forebetManualScraping.value) return
  forebetManualScraping.value = true
  try {
    await $fetch(`/scrape/forebet/${matchId.value}`, {
      baseURL: config.public.apiBase,
      method: 'POST',
      body: { url },
    })
    let attempts = 0
    forebetManualPoll = setInterval(async () => {
      attempts++
      try {
        const data = await $fetch<{ forebet_data: unknown }>(
          `/scrape/forebet/${matchId.value}`,
          { baseURL: config.public.apiBase }
        )
        if (data.forebet_data != null || attempts >= 24) {
          clearInterval(forebetManualPoll!)
          forebetManualPoll = null
          forebetManualScraping.value = false
          if (data.forebet_data != null) await refreshMatch()
        }
      } catch { /* continue */ }
    }, 5000)
  } catch {
    forebetManualScraping.value = false
  }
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
      { baseURL: config.public.apiBase, method: 'POST', query: { backtest: true } }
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

onUnmounted(() => {
  if (forebetManualPoll) clearInterval(forebetManualPoll)
  if (playerStatsPoll)   clearInterval(playerStatsPoll)
})

// ─── Forebet helpers ──────────────────────────────────────────────────────────

const forebetOpen = ref(true)

function forebetFormChars(form: unknown): string[] {
  if (!form || typeof form !== 'string') return []
  return form.toUpperCase().split('').filter((c) => ['W', 'D', 'L'].includes(c))
}

function forebetFormColor(char: string): string {
  if (char === 'W') return 'text-green-500 font-bold'
  if (char === 'L') return 'text-red-500 font-bold'
  return 'text-muted-foreground font-semibold'
}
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
                { key: 'players', label: 'Pemain', icon: User2 },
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
              v-if="match.best_bet"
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
                    <span
                      v-if="pred.is_value_bet"
                      class="px-2 py-0.5 rounded-md text-[10px] font-bold bg-emerald-100 text-emerald-700"
                    >
                      VALUE +{{ pred.value_bet_edge != null ? Math.round(pred.value_bet_edge * 100) : '?' }}%
                    </span>
                  </div>

                  <div class="flex items-center justify-between gap-3">
                    <span
                      :class="[
                        'px-3 py-1 rounded-lg text-sm font-semibold capitalize',
                        outcomeClass(pred.prediction),
                      ]"
                    >
                      {{ pred.prediction }}
                      <span v-if="pred.line != null">{{ formatLine(pred.line) }}</span>
                    </span>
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
              <button
                class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground px-3 py-1.5 rounded-lg hover:bg-muted transition-colors"
                :disabled="isLoading"
                @click="match.status === 'finished' ? runBacktest() : runPredict()"
              >
                <RefreshCw class="w-3.5 h-3.5" />
                Re-generate
              </button>
            </div>

            <!-- BacktestCard (untuk match finished) -->
            <BacktestCard
              v-if="match.status === 'finished' && match.backtest"
              :result="match.backtest"
              :best-bet="match.best_bet"
            />

            <!-- Forebet Data (if available) -->
            <div v-if="match.forebet_data" class="bg-card rounded-2xl border border-border overflow-hidden">
              <!-- Header with toggle -->
              <button
                class="w-full flex items-center justify-between px-5 py-4 border-b border-border bg-muted/30 hover:bg-muted/50 transition-colors"
                @click="forebetOpen = !forebetOpen"
              >
                <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Forebet (Poisson Algoritmik)
                </p>
                <ChevronRight
                  :class="['w-4 h-4 text-muted-foreground transition-transform', forebetOpen ? 'rotate-90' : '']"
                />
              </button>

              <div v-if="forebetOpen" class="p-5 space-y-5">
                <!-- Predicted score -->
                <div class="text-center">
                  <p class="text-xs text-muted-foreground mb-1">Predicted Score</p>
                  <p class="text-4xl font-extrabold tabular-nums tracking-tight">
                    {{ (match.forebet_data as any).predicted_score ?? '—' }}
                  </p>
                  <div class="flex items-center justify-center gap-4 mt-2">
                    <span
                      v-if="(match.forebet_data as any).avg_goals != null"
                      class="text-xs text-muted-foreground"
                    >
                      Avg goals: <span class="font-semibold text-foreground">{{ (match.forebet_data as any).avg_goals }}</span>
                    </span>
                    <span
                      v-if="(match.forebet_data as any).market_coef != null"
                      class="text-xs text-muted-foreground"
                    >
                      Coef: <span class="font-semibold text-foreground">{{ (match.forebet_data as any).market_coef }}</span>
                    </span>
                  </div>
                </div>

                <!-- Probability bars: home / draw / away -->
                <div class="space-y-2">
                  <!-- Home -->
                  <div class="flex items-center gap-3">
                    <span class="text-xs font-medium w-16 text-right truncate text-[#5478FF]">
                      {{ match.home_team.split(' ')[0] }}
                    </span>
                    <div class="flex-1 h-2 bg-muted rounded-full overflow-hidden">
                      <div
                        class="h-full bg-[#5478FF] rounded-full transition-all"
                        :style="{ width: `${(match.forebet_data as any).prob_home ?? 0}%` }"
                      />
                    </div>
                    <span class="text-xs font-bold tabular-nums text-[#5478FF] w-10 text-right">
                      {{ (match.forebet_data as any).prob_home != null ? `${(match.forebet_data as any).prob_home}%` : '—' }}
                    </span>
                  </div>
                  <!-- Draw -->
                  <div class="flex items-center gap-3">
                    <span class="text-xs font-medium w-16 text-right text-muted-foreground">Seri</span>
                    <div class="flex-1 h-2 bg-muted rounded-full overflow-hidden">
                      <div
                        class="h-full bg-muted-foreground/50 rounded-full transition-all"
                        :style="{ width: `${(match.forebet_data as any).prob_draw ?? 0}%` }"
                      />
                    </div>
                    <span class="text-xs font-bold tabular-nums text-muted-foreground w-10 text-right">
                      {{ (match.forebet_data as any).prob_draw != null ? `${(match.forebet_data as any).prob_draw}%` : '—' }}
                    </span>
                  </div>
                  <!-- Away -->
                  <div class="flex items-center gap-3">
                    <span class="text-xs font-medium w-16 text-right truncate text-[#0a5f80]">
                      {{ match.away_team.split(' ')[0] }}
                    </span>
                    <div class="flex-1 h-2 bg-muted rounded-full overflow-hidden">
                      <div
                        class="h-full bg-[#53CBF3] rounded-full transition-all"
                        :style="{ width: `${(match.forebet_data as any).prob_away ?? 0}%` }"
                      />
                    </div>
                    <span class="text-xs font-bold tabular-nums text-[#0a5f80] w-10 text-right">
                      {{ (match.forebet_data as any).prob_away != null ? `${(match.forebet_data as any).prob_away}%` : '—' }}
                    </span>
                  </div>
                </div>

                <!-- O/U and BTTS pills -->
                <div class="flex flex-wrap gap-2">
                  <span
                    v-if="(match.forebet_data as any).prob_over25 != null"
                    class="px-3 py-1.5 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs font-semibold"
                  >
                    Over 2.5: {{ (match.forebet_data as any).prob_over25 }}%
                  </span>
                  <span
                    v-if="(match.forebet_data as any).prob_over15 != null"
                    class="px-3 py-1.5 rounded-lg bg-emerald-50 border border-emerald-200 text-emerald-700 text-xs font-semibold"
                  >
                    Over 1.5: {{ (match.forebet_data as any).prob_over15 }}%
                  </span>
                  <span
                    v-if="(match.forebet_data as any).prob_btts_yes != null"
                    class="px-3 py-1.5 rounded-lg bg-[#5478FF]/10 border border-[#5478FF]/20 text-[#111FA2] text-xs font-semibold"
                  >
                    BTTS: {{ (match.forebet_data as any).prob_btts_yes }}%
                  </span>
                </div>

                <!-- Form letters -->
                <div
                  v-if="(match.forebet_data as any).home_form || (match.forebet_data as any).away_form"
                  class="grid grid-cols-2 gap-4"
                >
                  <!-- Home form -->
                  <div class="space-y-1">
                    <p class="text-xs text-muted-foreground font-medium">
                      Form {{ match.home_team }}
                    </p>
                    <div class="flex gap-1">
                      <span
                        v-for="(ch, i) in forebetFormChars((match.forebet_data as any).home_form)"
                        :key="i"
                        :class="['text-sm', forebetFormColor(ch)]"
                      >
                        {{ ch }}
                      </span>
                      <span v-if="!forebetFormChars((match.forebet_data as any).home_form).length" class="text-muted-foreground text-xs">—</span>
                    </div>
                  </div>
                  <!-- Away form -->
                  <div class="space-y-1">
                    <p class="text-xs text-muted-foreground font-medium">
                      Form {{ match.away_team }}
                    </p>
                    <div class="flex gap-1">
                      <span
                        v-for="(ch, i) in forebetFormChars((match.forebet_data as any).away_form)"
                        :key="i"
                        :class="['text-sm', forebetFormColor(ch)]"
                      >
                        {{ ch }}
                      </span>
                      <span v-if="!forebetFormChars((match.forebet_data as any).away_form).length" class="text-muted-foreground text-xs">—</span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <!-- Forebet URL scrape (selalu tampil di prediksi tab) -->
          <div
            v-if="match.status !== 'in_progress'"
            class="bg-card rounded-2xl border border-border overflow-hidden"
          >
            <div class="px-5 py-3 border-b border-border bg-muted/30 flex items-center gap-2">
              <BookOpen class="w-3.5 h-3.5 text-muted-foreground" />
              <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex-1">
                Scrape Forebet
              </p>
              <!-- Status badge -->
              <span
                v-if="match.forebet_data"
                class="flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-100 text-emerald-700"
              >
                <CheckCircle2 class="w-3 h-3" />
                Data tersedia
              </span>
              <span
                v-else-if="match.forebet_url"
                class="flex items-center gap-1 px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-100 text-amber-700"
              >
                <Clock class="w-3 h-3" />
                URL tersimpan
              </span>
              <span
                v-else
                class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-muted text-muted-foreground/60"
              >
                Belum ada
              </span>
            </div>
            <div class="px-5 py-4 flex gap-2">
              <input
                v-model="forebetUrlInput"
                type="url"
                placeholder="https://www.forebet.com/en/football-tips-and-predictions-for-..."
                class="flex-1 min-w-0 h-9 rounded-lg border border-border bg-background text-sm px-3 text-foreground placeholder:text-muted-foreground/50 focus:outline-none focus:ring-2 focus:ring-[#53CBF3] transition-shadow"
                @keyup.enter="scrapeForebetManual"
              />
              <button
                :disabled="!forebetUrlInput.trim() || forebetManualScraping"
                class="flex items-center gap-1.5 h-9 px-4 rounded-lg text-sm font-medium transition-all disabled:opacity-40"
                :class="forebetManualScraping
                  ? 'bg-muted text-muted-foreground cursor-not-allowed'
                  : 'bg-sky-500/15 text-sky-700 hover:bg-sky-500/25'"
                @click="scrapeForebetManual"
              >
                <Loader2 v-if="forebetManualScraping" class="w-4 h-4 animate-spin" />
                <Zap v-else class="w-4 h-4" />
                {{ forebetManualScraping ? 'Scraping...' : 'Scrape' }}
              </button>
            </div>
          </div>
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
          <template v-else-if="!homeStats && !awayStats">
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
                <span>{{ homeStats?.matches_played ?? '?' }} pertandingan</span>
                <span class="text-muted-foreground/40">match played</span>
                <span>{{ awayStats?.matches_played ?? '?' }} pertandingan</span>
              </div>
            </div>

            <!-- 2 kolom eksplisit agar card langsung nempel satu sama lain -->
            <div class="flex gap-2 items-start">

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

            <!-- Section: Serangan (Sofascore) -->
            <div v-if="homeStats?.avg_shots != null || awayStats?.avg_shots != null" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Serangan</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'Penguasaan bola', hv: homeStats?.avg_possession != null ? `${homeStats.avg_possession}%` : null, av: awayStats?.avg_possession != null ? `${awayStats.avg_possession}%` : null },
                  { label: 'Tembakan/match',        hv: formatStat(homeStats?.avg_shots),                  av: formatStat(awayStats?.avg_shots) },
                  { label: 'Tepat sasaran/match',   hv: formatStat(homeStats?.avg_shots_on_target),        av: formatStat(awayStats?.avg_shots_on_target) },
                  { label: 'Meleset/match',         hv: formatStat(homeStats?.sc_shots_off_target_pm),     av: formatStat(awayStats?.sc_shots_off_target_pm) },
                  { label: 'Diblok/match',          hv: formatStat(homeStats?.sc_blocked_shots_pm),        av: formatStat(awayStats?.sc_blocked_shots_pm) },
                  { label: 'Peluang emas/match',    hv: formatStat(homeStats?.sc_big_chances_pm),          av: formatStat(awayStats?.sc_big_chances_pm) },
                  { label: 'Peluang diciptakan',    hv: formatStat(homeStats?.big_chances_created_pm),     av: formatStat(awayStats?.big_chances_created_pm) },
                  { label: 'Peluang terbuang',      hv: formatStat(homeStats?.big_chances_missed_pm),      av: formatStat(awayStats?.big_chances_missed_pm) },
                  { label: 'Dribel sukses/match',   hv: formatStat(homeStats?.dribbles_pm),                av: formatStat(awayStats?.dribbles_pm) },
                  { label: 'Tendangan pojok/match', hv: formatStat(homeStats?.avg_corners),                av: formatStat(awayStats?.avg_corners) },
                  { label: 'Tendangan bebas/match', hv: formatStat(homeStats?.sc_free_kicks_pm),           av: formatStat(awayStats?.sc_free_kicks_pm) },
                  { label: 'Kena tiang',            hv: formatStat(homeStats?.sc_hit_woodwork, 0),         av: formatStat(awayStats?.sc_hit_woodwork, 0) },
                  { label: 'Serangan balik',        hv: formatStat(homeStats?.sc_fast_breaks, 0),          av: formatStat(awayStats?.sc_fast_breaks, 0) },
                ].filter(r => r.hv !== '—' || r.av !== '—')" :key="row.label">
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

            <!-- Section: Jenis Gol -->
            <div v-if="homeStats?.sc_penalty_goals != null || awayStats?.sc_penalty_goals != null" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Jenis Gol</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'Penalti (cetak/tendang)',
                    hv: homeStats?.sc_penalty_goals != null ? `${homeStats.sc_penalty_goals}/${homeStats.sc_penalties_taken ?? '?'}` : null,
                    av: awayStats?.sc_penalty_goals != null ? `${awayStats.sc_penalty_goals}/${awayStats.sc_penalties_taken ?? '?'}` : null },
                  { label: 'Gol tendangan bebas',
                    hv: homeStats?.sc_free_kick_goals != null ? `${homeStats.sc_free_kick_goals}/${homeStats.sc_free_kick_shots ?? '?'}` : null,
                    av: awayStats?.sc_free_kick_goals != null ? `${awayStats.sc_free_kick_goals}/${awayStats.sc_free_kick_shots ?? '?'}` : null },
                  { label: 'Dari dalam kotak',
                    hv: homeStats?.sc_goals_inside_box != null ? `${homeStats.sc_goals_inside_box}/${homeStats.sc_shots_inside_box ?? '?'}` : null,
                    av: awayStats?.sc_goals_inside_box != null ? `${awayStats.sc_goals_inside_box}/${awayStats.sc_shots_inside_box ?? '?'}` : null },
                  { label: 'Dari luar kotak',
                    hv: homeStats?.sc_goals_outside_box != null ? `${homeStats.sc_goals_outside_box}/${homeStats.sc_shots_outside_box ?? '?'}` : null,
                    av: awayStats?.sc_goals_outside_box != null ? `${awayStats.sc_goals_outside_box}/${awayStats.sc_shots_outside_box ?? '?'}` : null },
                  { label: 'Kiri / Kanan / Sundul',
                    hv: homeStats?.sc_left_foot_goals != null ? `${homeStats.sc_left_foot_goals}/${homeStats.sc_right_foot_goals ?? '?'}/${homeStats.sc_headed_goals ?? '?'}` : null,
                    av: awayStats?.sc_left_foot_goals != null ? `${awayStats.sc_left_foot_goals}/${awayStats.sc_right_foot_goals ?? '?'}/${awayStats.sc_headed_goals ?? '?'}` : null },
                ].filter(r => r.hv != null || r.av != null)" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av ?? '—' }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Umpan -->
            <div v-if="homeStats?.accurate_passes_pct != null || awayStats?.accurate_passes_pct != null || homeStats?.sc_long_balls_pct != null" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Umpan</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'Akurasi umpan',
                    hv: homeStats?.accurate_passes_pct != null ? `${homeStats.accurate_passes_pct}%` : null,
                    av: awayStats?.accurate_passes_pct != null ? `${awayStats.accurate_passes_pct}%` : null },
                  { label: 'Umpan area sendiri',
                    hv: homeStats?.sc_own_half_passes_pct != null ? (homeStats.sc_own_half_passes_pm != null ? `${homeStats.sc_own_half_passes_pm} (${homeStats.sc_own_half_passes_pct}%)` : `${homeStats.sc_own_half_passes_pct}%`) : null,
                    av: awayStats?.sc_own_half_passes_pct != null ? (awayStats.sc_own_half_passes_pm != null ? `${awayStats.sc_own_half_passes_pm} (${awayStats.sc_own_half_passes_pct}%)` : `${awayStats.sc_own_half_passes_pct}%`) : null },
                  { label: 'Umpan area lawan',
                    hv: homeStats?.sc_opp_half_passes_pct != null ? (homeStats.sc_opp_half_passes_pm != null ? `${homeStats.sc_opp_half_passes_pm} (${homeStats.sc_opp_half_passes_pct}%)` : `${homeStats.sc_opp_half_passes_pct}%`) : null,
                    av: awayStats?.sc_opp_half_passes_pct != null ? (awayStats.sc_opp_half_passes_pm != null ? `${awayStats.sc_opp_half_passes_pm} (${awayStats.sc_opp_half_passes_pct}%)` : `${awayStats.sc_opp_half_passes_pct}%`) : null },
                  { label: 'Umpan panjang',
                    hv: homeStats?.sc_long_balls_pct != null ? (homeStats.sc_long_balls_pm != null ? `${homeStats.sc_long_balls_pm} (${homeStats.sc_long_balls_pct}%)` : `${homeStats.sc_long_balls_pct}%`) : null,
                    av: awayStats?.sc_long_balls_pct != null ? (awayStats.sc_long_balls_pm != null ? `${awayStats.sc_long_balls_pm} (${awayStats.sc_long_balls_pct}%)` : `${awayStats.sc_long_balls_pct}%`) : null },
                  { label: 'Umpan silang',
                    hv: homeStats?.sc_crosses_pct != null ? (homeStats.sc_crosses_pm != null ? `${homeStats.sc_crosses_pm} (${homeStats.sc_crosses_pct}%)` : `${homeStats.sc_crosses_pct}%`) : null,
                    av: awayStats?.sc_crosses_pct != null ? (awayStats.sc_crosses_pm != null ? `${awayStats.sc_crosses_pm} (${awayStats.sc_crosses_pct}%)` : `${awayStats.sc_crosses_pct}%`) : null },
                ].filter(r => r.hv != null || r.av != null)" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv ?? '—' }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av ?? '—' }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Pertahanan -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Pertahanan</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'Tekel/match',              hv: formatStat(homeStats?.tackles_pm),                    av: formatStat(awayStats?.tackles_pm) },
                  { label: 'Intersep/match',           hv: formatStat(homeStats?.interceptions_pm),              av: formatStat(awayStats?.interceptions_pm) },
                  { label: 'Sapuan/match',             hv: formatStat(homeStats?.clearances_pm),                 av: formatStat(awayStats?.clearances_pm) },
                  { label: 'Penyelamatan/match',       hv: formatStat(homeStats?.sc_saves_pm),                   av: formatStat(awayStats?.sc_saves_pm) },
                  { label: 'Recovery bola/match',      hv: formatStat(homeStats?.sc_ball_recovery_pm),           av: formatStat(awayStats?.sc_ball_recovery_pm) },
                  { label: 'Kesalahan→tembakan',       hv: formatStat(homeStats?.sc_errors_leading_to_shot, 0),  av: formatStat(awayStats?.sc_errors_leading_to_shot, 0) },
                  { label: 'Kesalahan→gol',            hv: formatStat(homeStats?.sc_errors_leading_to_goal, 0),  av: formatStat(awayStats?.sc_errors_leading_to_goal, 0) },
                  { label: 'Pelanggaran→penalti',      hv: formatStat(homeStats?.sc_penalties_committed, 0),     av: formatStat(awayStats?.sc_penalties_committed, 0) },
                  { label: 'Kebobolan penalti',        hv: formatStat(homeStats?.sc_penalty_goals_conceded, 0),  av: formatStat(awayStats?.sc_penalty_goals_conceded, 0) },
                  { label: 'Buang keluar garis',       hv: formatStat(homeStats?.sc_clearances_off_line, 0),     av: formatStat(awayStats?.sc_clearances_off_line, 0) },
                  { label: 'Tekel pemain terakhir',    hv: formatStat(homeStats?.sc_last_man_tackles, 0),        av: formatStat(awayStats?.sc_last_man_tackles, 0) },
                ].filter(r => r.hv !== '—' || r.av !== '—')" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av }}</p>
                  </div>
                </template>
              </div>
            </div>

            <!-- Section: Duel & Lainnya -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-2.5 border-b border-border bg-muted/20">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Duel & Lainnya</p>
              </div>
              <div class="divide-y divide-border/60">
                <template v-for="row in [
                  { label: 'Menang duel/match',
                    hv: homeStats?.sc_duels_won_pm != null ? `${homeStats.sc_duels_won_pm} (${homeStats.sc_duels_won_pct ?? '?'}%)` : '—',
                    av: awayStats?.sc_duels_won_pm != null ? `${awayStats.sc_duels_won_pm} (${awayStats.sc_duels_won_pct ?? '?'}%)` : '—' },
                  { label: 'Duel lapangan',
                    hv: homeStats?.sc_ground_duels_won_pm != null ? `${homeStats.sc_ground_duels_won_pm} (${homeStats.sc_ground_duels_won_pct ?? '?'}%)` : '—',
                    av: awayStats?.sc_ground_duels_won_pm != null ? `${awayStats.sc_ground_duels_won_pm} (${awayStats.sc_ground_duels_won_pct ?? '?'}%)` : '—' },
                  { label: 'Duel udara',
                    hv: homeStats?.sc_aerial_duels_won_pm != null ? `${homeStats.sc_aerial_duels_won_pm} (${homeStats.sc_aerial_duels_won_pct ?? '?'}%)` : '—',
                    av: awayStats?.sc_aerial_duels_won_pm != null ? `${awayStats.sc_aerial_duels_won_pm} (${awayStats.sc_aerial_duels_won_pct ?? '?'}%)` : '—' },
                  { label: 'Bola hilang/match',    hv: formatStat(homeStats?.sc_possession_lost_pm),  av: formatStat(awayStats?.sc_possession_lost_pm) },
                  { label: 'Pelanggaran/match',    hv: formatStat(homeStats?.fouls_pm),               av: formatStat(awayStats?.fouls_pm) },
                  { label: 'Kartu kuning/match',   hv: formatStat(homeStats?.avg_yellow_cards),       av: formatStat(awayStats?.avg_yellow_cards) },
                  { label: 'Kartu merah/match',    hv: formatStat(homeStats?.avg_red_cards),          av: formatStat(awayStats?.avg_red_cards) },
                  { label: 'Offside/match',        hv: formatStat(homeStats?.sc_offsides_pm),         av: formatStat(awayStats?.sc_offsides_pm) },
                  { label: 'Lemparan ke dalam',    hv: formatStat(homeStats?.sc_throw_ins_pm, 0),     av: formatStat(awayStats?.sc_throw_ins_pm, 0) },
                  { label: 'Tendangan gawang',     hv: formatStat(homeStats?.sc_goal_kicks_pm, 0),    av: formatStat(awayStats?.sc_goal_kicks_pm, 0) },
                ].filter(r => r.hv !== '—' || r.av !== '—')" :key="row.label">
                  <div class="px-5 py-2.5 grid grid-cols-3 items-center gap-2">
                    <p class="text-right text-sm font-semibold tabular-nums text-foreground">{{ row.hv }}</p>
                    <p class="text-xs text-muted-foreground text-center">{{ row.label }}</p>
                    <p class="text-left text-sm font-semibold tabular-nums text-foreground">{{ row.av }}</p>
                  </div>
                </template>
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
                  Butuh lineup terlebih dahulu agar scraping odds bisa berjalan
                </p>
              </div>
              <button
                data-tour="scrape-odds"
                :disabled="oddsScraping"
                class="flex items-center gap-2 px-5 py-2.5 rounded-xl font-semibold text-sm transition-all"
                :class="oddsScraping ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#53CBF3]/20 text-[#0a5f80] hover:bg-[#53CBF3]/30'"
                @click="scrapeOdds"
              >
                <Loader2 v-if="oddsScraping" class="w-4 h-4 animate-spin" />
                <DollarSign v-else class="w-4 h-4" />
                {{ oddsScraping ? 'Mengambil odds…' : 'Scrape Odds' }}
              </button>
            </div>
          </template>

          <!-- Ada data odds -->
          <template v-else>

            <!-- Meta baris: sumber + timestamp -->
            <div class="flex items-center justify-between gap-4 text-xs text-muted-foreground">
              <span>
                Sumber: Sofascore/bet365
                <span v-if="oddsSummary.bookmaker_count"> · {{ oddsSummary.bookmaker_count }} bookmaker</span>
                <span v-if="oddsSummary.h2h?.vig_pct"> · Vig: {{ oddsSummary.h2h.vig_pct }}%</span>
              </span>
              <span v-if="oddsSummary.fetched_at">
                Update: {{ new Date(oddsSummary.fetched_at).toLocaleString('id-ID') }}
              </span>
            </div>

            <!-- Value bets -->
            <div
              v-if="oddsData!.value_bets?.length"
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
                  Lineup tersedia sekitar 1 jam sebelum kickoff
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
                {{ lineupScraping ? 'Mengambil lineup…' : 'Scrape Lineup (Sofascore)' }}
              </button>
            </div>
          </template>

          <!-- Ada lineup -->
          <template v-else>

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
                    class="flex items-center gap-2 py-1.5 border-b border-border/40 last:border-0"
                  >
                    <!-- Nomor punggung -->
                    <span class="text-[11px] text-muted-foreground/60 w-5 text-right tabular-nums shrink-0">
                      {{ player.number ?? (i + 1) }}
                    </span>
                    <!-- Nama -->
                    <span class="text-sm font-medium flex-1 truncate">{{ player.name }}</span>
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
                    class="flex items-center gap-2 py-1"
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
                    class="flex items-center gap-2 py-1.5 border-b border-border/40 last:border-0"
                  >
                    <span class="text-[11px] text-muted-foreground/60 w-5 text-right tabular-nums shrink-0">
                      {{ player.number ?? (i + 1) }}
                    </span>
                    <span class="text-sm font-medium flex-1 truncate">{{ player.name }}</span>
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
                    class="flex items-center gap-2 py-1"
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

            <!-- Actions row: Scrape Player Stats + Refresh Lineup -->
            <div class="flex items-center justify-between flex-wrap gap-2">
              <p
                v-if="lineup.sofascore_event_id"
                class="text-xs text-muted-foreground"
              >
                Sofascore Event ID: {{ lineup.sofascore_event_id }}
              </p>
              <div class="flex items-center gap-2 ml-auto">
                <!-- Scrape Player Stats (WhoScored) -->
                <button
                  :disabled="playerStatsScraping"
                  :class="[
                    'flex items-center gap-1.5 text-sm px-3 py-1.5 rounded-lg transition-colors disabled:opacity-40',
                    playerStatsDone
                      ? 'text-emerald-600 hover:bg-emerald-50'
                      : 'text-muted-foreground hover:text-foreground hover:bg-muted',
                  ]"
                  @click="scrapePlayerStats"
                >
                  <Loader2 v-if="playerStatsScraping" class="w-3.5 h-3.5 animate-spin" />
                  <CheckCircle2 v-else-if="playerStatsDone" class="w-3.5 h-3.5" />
                  <Users v-else class="w-3.5 h-3.5" />
                  {{ playerStatsScraping ? 'Scraping...' : playerStatsDone ? 'Stats Berhasil' : 'Scrape Player Stats' }}
                </button>
                <button
                  class="flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground px-3 py-1.5 rounded-lg hover:bg-muted transition-colors"
                  :disabled="lineupScraping"
                  @click="scrapeLineup"
                >
                  <RefreshCw :class="['w-3.5 h-3.5', lineupScraping && 'animate-spin']" />
                  Refresh Lineup
                </button>
              </div>
            </div>
          </template>
        </div>

        <!-- ┌─────────────────────────────────────┐
             │  TAB 5: H2H                         │
             └─────────────────────────────────────┘ -->
        <div v-else-if="activeTab === 'h2h'" class="space-y-6">
          <!-- Loading -->
          <template v-if="lineupPending">
            <div class="bg-card rounded-2xl border border-border p-6 space-y-3">
              <Skeleton class="h-16 w-full" />
              <Skeleton v-for="i in 5" :key="i" class="h-12 w-full" />
            </div>
          </template>

          <!-- Tidak ada H2H -->
          <template v-else-if="!lineup?.h2h?.events?.length && !lineup?.h2h?.home_form?.length && !lineup?.h2h?.away_form?.length && !(lineup?.h2h?.home_wins || lineup?.h2h?.draws || lineup?.h2h?.away_wins)">
            <div class="bg-card rounded-2xl border border-border p-12 flex flex-col items-center gap-5 text-center">
              <Clock class="w-10 h-10 text-muted-foreground" />
              <div class="space-y-1">
                <p class="font-semibold">Belum ada data H2H</p>
                <p class="text-sm text-muted-foreground">
                  Scrape lineup terlebih dahulu untuk mendapatkan H2H dari Sofascore
                </p>
              </div>
              <button
                :disabled="lineupScraping"
                class="flex items-center gap-2 px-5 py-2.5 rounded-xl font-semibold text-sm transition-all"
                :class="lineupScraping ? 'bg-muted text-muted-foreground cursor-not-allowed' : 'bg-[#53CBF3]/20 text-[#0a5f80] hover:bg-[#53CBF3]/30'"
                @click="scrapeLineup"
              >
                <Loader2 v-if="lineupScraping" class="w-4 h-4 animate-spin" />
                <Clock v-else class="w-4 h-4" />
                {{ lineupScraping ? 'Mengambil data…' : 'Scrape H2H (via Sofascore)' }}
              </button>
            </div>
          </template>

          <!-- Ada H2H -->
          <template v-else>

            <!-- Record bar -->
            <div class="bg-card rounded-2xl border border-border p-5 space-y-4">
              <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">
                Rekor Pertemuan
                <span class="font-normal ml-1 text-muted-foreground/60">
                  ({{ (lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0) }} pertandingan)
                </span>
              </p>

              <!-- Score cards -->
              <div class="grid grid-cols-3 gap-3 text-center">
                <div>
                  <p class="text-2xl font-bold text-[#5478FF]">{{ lineup!.h2h!.home_wins ?? 0 }}</p>
                  <p class="text-xs text-muted-foreground truncate mt-0.5">{{ match!.home_team }}</p>
                </div>
                <div>
                  <p class="text-2xl font-bold text-muted-foreground">{{ lineup!.h2h!.draws ?? 0 }}</p>
                  <p class="text-xs text-muted-foreground mt-0.5">Seri</p>
                </div>
                <div>
                  <p class="text-2xl font-bold text-[#0a5f80]">{{ lineup!.h2h!.away_wins ?? 0 }}</p>
                  <p class="text-xs text-muted-foreground truncate mt-0.5">{{ match!.away_team }}</p>
                </div>
              </div>

              <!-- Percentage bar -->
              <div
                v-if="(lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0) > 0"
                class="space-y-1"
              >
                <div class="flex h-2 rounded-full overflow-hidden gap-0.5">
                  <div
                    class="bg-[#5478FF] transition-all"
                    :style="{ width: barWidth(lineup!.h2h!.home_wins ?? 0, (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0)) }"
                  />
                  <div
                    class="bg-muted-foreground/30 transition-all"
                    :style="{ width: barWidth(lineup!.h2h!.draws ?? 0, (lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.away_wins ?? 0)) }"
                  />
                  <div
                    class="bg-[#53CBF3] transition-all flex-1"
                  />
                </div>
                <div class="flex justify-between text-[10px] text-muted-foreground">
                  <span>{{ Math.round(((lineup!.h2h!.home_wins ?? 0) / ((lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0))) * 100) }}%</span>
                  <span>{{ Math.round(((lineup!.h2h!.draws ?? 0) / ((lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0))) * 100) }}%</span>
                  <span>{{ Math.round(((lineup!.h2h!.away_wins ?? 0) / ((lineup!.h2h!.home_wins ?? 0) + (lineup!.h2h!.draws ?? 0) + (lineup!.h2h!.away_wins ?? 0))) * 100) }}%</span>
                </div>
              </div>

              <!-- Form strips -->
              <div v-if="lineup!.h2h!.home_form?.length || lineup!.h2h!.away_form?.length" class="space-y-2 pt-1 border-t border-border">
                <div v-if="lineup!.h2h!.home_form?.length" class="flex items-center gap-2">
                  <span class="text-xs text-muted-foreground w-20 shrink-0 truncate">{{ match!.home_team }}</span>
                  <div class="flex gap-1">
                    <span
                      v-for="(ev, i) in lineup!.h2h!.home_form"
                      :key="i"
                      :title="`${ev.home_team} ${ev.home_score ?? '?'}-${ev.away_score ?? '?'} ${ev.away_team}`"
                      :class="[
                        'w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold text-white cursor-default',
                        (() => {
                          const isHome = ev.home_team === match!.home_team
                          const gs = isHome ? ev.home_score : ev.away_score
                          const gc = isHome ? ev.away_score : ev.home_score
                          if (gs == null || gc == null) return 'bg-muted-foreground/40'
                          return gs > gc ? 'bg-emerald-500' : gs < gc ? 'bg-rose-500' : 'bg-muted-foreground/40'
                        })(),
                      ]"
                    >{{ (() => {
                      const isHome = ev.home_team === match!.home_team
                      const gs = isHome ? ev.home_score : ev.away_score
                      const gc = isHome ? ev.away_score : ev.home_score
                      if (gs == null || gc == null) return '?'
                      return gs > gc ? 'W' : gs < gc ? 'L' : 'D'
                    })() }}</span>
                  </div>
                </div>
                <div v-if="lineup!.h2h!.away_form?.length" class="flex items-center gap-2">
                  <span class="text-xs text-muted-foreground w-20 shrink-0 truncate">{{ match!.away_team }}</span>
                  <div class="flex gap-1">
                    <span
                      v-for="(ev, i) in lineup!.h2h!.away_form"
                      :key="i"
                      :title="`${ev.home_team} ${ev.home_score ?? '?'}-${ev.away_score ?? '?'} ${ev.away_team}`"
                      :class="[
                        'w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold text-white cursor-default',
                        (() => {
                          const isHome = ev.home_team === match!.away_team
                          const gs = isHome ? ev.home_score : ev.away_score
                          const gc = isHome ? ev.away_score : ev.home_score
                          if (gs == null || gc == null) return 'bg-muted-foreground/40'
                          return gs > gc ? 'bg-emerald-500' : gs < gc ? 'bg-rose-500' : 'bg-muted-foreground/40'
                        })(),
                      ]"
                    >{{ (() => {
                      const isHome = ev.home_team === match!.away_team
                      const gs = isHome ? ev.home_score : ev.away_score
                      const gc = isHome ? ev.away_score : ev.home_score
                      if (gs == null || gc == null) return '?'
                      return gs > gc ? 'W' : gs < gc ? 'L' : 'D'
                    })() }}</span>
                  </div>
                </div>
              </div>
            </div>

            <!-- Form 5 match terakhir per tim -->
            <template v-if="lineup!.h2h!.home_form?.length || lineup!.h2h!.away_form?.length">
              <div class="grid grid-cols-2 gap-3">

                <!-- Home team form -->
                <div v-if="lineup!.h2h!.home_form?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
                  <div class="px-4 py-2.5 border-b border-border bg-muted/30 flex items-center gap-2">
                    <span class="w-2.5 h-2.5 rounded-full bg-[#5478FF] shrink-0" />
                    <p class="text-xs font-bold text-muted-foreground truncate">{{ match!.home_team }}</p>
                  </div>
                  <div class="divide-y divide-border">
                    <div
                      v-for="(ev, i) in lineup!.h2h!.home_form"
                      :key="i"
                      class="flex items-center gap-2 px-4 py-2"
                    >
                      <!-- W/D/L dot -->
                      <span
                        :class="[
                          'w-4 h-4 rounded-full flex items-center justify-center text-[9px] font-bold text-white shrink-0',
                          (() => {
                            const isHome = ev.home_team === match!.home_team
                            const gs = isHome ? ev.home_score : ev.away_score
                            const gc = isHome ? ev.away_score : ev.home_score
                            if (gs == null || gc == null) return 'bg-muted-foreground/40'
                            return gs > gc ? 'bg-emerald-500' : gs < gc ? 'bg-rose-500' : 'bg-muted-foreground/40'
                          })(),
                        ]"
                      >{{ (() => {
                        const isHome = ev.home_team === match!.home_team
                        const gs = isHome ? ev.home_score : ev.away_score
                        const gc = isHome ? ev.away_score : ev.home_score
                        if (gs == null || gc == null) return '?'
                        return gs > gc ? 'W' : gs < gc ? 'L' : 'D'
                      })() }}</span>
                      <!-- match info -->
                      <div class="flex-1 min-w-0">
                        <p class="text-[10px] text-foreground truncate leading-tight">
                          {{ ev.home_team }} <span class="font-bold">{{ ev.home_score ?? '?' }}-{{ ev.away_score ?? '?' }}</span> {{ ev.away_team }}
                        </p>
                        <p class="text-[9px] text-muted-foreground/60 truncate">{{ ev.competition || '—' }}</p>
                      </div>
                      <!-- tanggal -->
                      <span class="text-[9px] text-muted-foreground/50 shrink-0 tabular-nums">
                        {{ ev.match_date ? new Date(ev.match_date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit' }) : '—' }}
                      </span>
                    </div>
                  </div>
                </div>

                <!-- Away team form -->
                <div v-if="lineup!.h2h!.away_form?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
                  <div class="px-4 py-2.5 border-b border-border bg-muted/30 flex items-center gap-2">
                    <span class="w-2.5 h-2.5 rounded-full bg-[#53CBF3] shrink-0" />
                    <p class="text-xs font-bold text-muted-foreground truncate">{{ match!.away_team }}</p>
                  </div>
                  <div class="divide-y divide-border">
                    <div
                      v-for="(ev, i) in lineup!.h2h!.away_form"
                      :key="i"
                      class="flex items-center gap-2 px-4 py-2"
                    >
                      <!-- W/D/L dot -->
                      <span
                        :class="[
                          'w-4 h-4 rounded-full flex items-center justify-center text-[9px] font-bold text-white shrink-0',
                          (() => {
                            const isHome = ev.home_team === match!.away_team
                            const gs = isHome ? ev.home_score : ev.away_score
                            const gc = isHome ? ev.away_score : ev.home_score
                            if (gs == null || gc == null) return 'bg-muted-foreground/40'
                            return gs > gc ? 'bg-emerald-500' : gs < gc ? 'bg-rose-500' : 'bg-muted-foreground/40'
                          })(),
                        ]"
                      >{{ (() => {
                        const isHome = ev.home_team === match!.away_team
                        const gs = isHome ? ev.home_score : ev.away_score
                        const gc = isHome ? ev.away_score : ev.home_score
                        if (gs == null || gc == null) return '?'
                        return gs > gc ? 'W' : gs < gc ? 'L' : 'D'
                      })() }}</span>
                      <!-- match info -->
                      <div class="flex-1 min-w-0">
                        <p class="text-[10px] text-foreground truncate leading-tight">
                          {{ ev.home_team }} <span class="font-bold">{{ ev.home_score ?? '?' }}-{{ ev.away_score ?? '?' }}</span> {{ ev.away_team }}
                        </p>
                        <p class="text-[9px] text-muted-foreground/60 truncate">{{ ev.competition || '—' }}</p>
                      </div>
                      <!-- tanggal -->
                      <span class="text-[9px] text-muted-foreground/50 shrink-0 tabular-nums">
                        {{ ev.match_date ? new Date(ev.match_date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit' }) : '—' }}
                      </span>
                    </div>
                  </div>
                </div>

              </div>
            </template>

            <!-- Daftar pertemuan -->
            <div v-if="lineup!.h2h!.events?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="px-5 py-3 border-b border-border bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Pertemuan Terakhir</p>
              </div>
              <div class="divide-y divide-border">
                <template v-for="(ev, i) in lineup!.h2h!.events!.slice(0, 10)" :key="i">
                  <!-- Competition header saat berganti -->
                  <div
                    v-if="i === 0 || ev.competition !== lineup!.h2h!.events![i - 1]?.competition"
                    class="px-5 py-1.5 bg-muted/20"
                  >
                    <span class="text-[11px] text-muted-foreground/60 font-medium">{{ ev.competition || '—' }}</span>
                  </div>

                  <!-- Match row: tanggal | teams+score stacked | W/D/L badge -->
                  <div class="flex items-center gap-3 px-5 py-2.5">
                    <!-- Tanggal -->
                    <div class="w-12 shrink-0 text-center">
                      <p class="text-[10px] text-muted-foreground tabular-nums">
                        {{ ev.match_date ? new Date(ev.match_date).toLocaleDateString('id-ID', { day: '2-digit', month: '2-digit', year: '2-digit' }) : '—' }}
                      </p>
                      <p class="text-[10px] text-muted-foreground/50">{{ ev.home_score != null ? 'FT' : (ev.status || '–') }}</p>
                    </div>

                    <!-- Teams + score stacked -->
                    <div class="flex-1 min-w-0 space-y-0.5">
                      <div class="flex items-center justify-between gap-2">
                        <span
                          :class="['text-xs truncate', ev.home_score != null && ev.home_score > (ev.away_score ?? 0) ? 'text-foreground font-semibold' : 'text-muted-foreground']"
                        >{{ ev.home_team }}</span>
                        <span
                          v-if="ev.home_score != null"
                          :class="['text-xs font-bold shrink-0 w-4 text-right tabular-nums', ev.home_score > (ev.away_score ?? 0) ? 'text-foreground' : 'text-muted-foreground']"
                        >{{ ev.home_score }}</span>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span
                          :class="['text-xs truncate', ev.away_score != null && ev.away_score > (ev.home_score ?? 0) ? 'text-foreground font-semibold' : 'text-muted-foreground']"
                        >{{ ev.away_team }}</span>
                        <span
                          v-if="ev.away_score != null"
                          :class="['text-xs font-bold shrink-0 w-4 text-right tabular-nums', ev.away_score > (ev.home_score ?? 0) ? 'text-foreground' : 'text-muted-foreground']"
                        >{{ ev.away_score }}</span>
                      </div>
                    </div>

                    <!-- W/D/L badge (dari perspektif home team pertandingan ini) -->
                    <div class="shrink-0 w-6 flex justify-center">
                      <span
                        v-if="ev.home_score != null"
                        :class="[
                          'w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold text-white',
                          ev.home_score > ev.away_score! ? 'bg-emerald-500' :
                          ev.home_score < ev.away_score! ? 'bg-rose-500' : 'bg-muted-foreground/40',
                        ]"
                      >
                        {{ ev.home_score > ev.away_score! ? 'W' : ev.home_score < ev.away_score! ? 'L' : 'D' }}
                      </span>
                    </div>
                  </div>
                </template>
              </div>
            </div>
          </template>
        </div>

        <!-- ══ TAB: PEMAIN ══════════════════════════════════════════════════ -->
        <div v-else-if="activeTab === 'players'" class="space-y-5">

          <!-- Scrape button + status -->
          <div class="flex items-center justify-between flex-wrap gap-3">
            <div>
              <h2 class="font-semibold text-foreground">Statistik Pemain</h2>
              <p class="text-xs text-muted-foreground mt-0.5">Data musim ini dari WhoScored / Sofascore</p>
            </div>
            <button
              :disabled="playerStatsScraping"
              :class="[
                'flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium transition-colors',
                playerStatsDone
                  ? 'bg-green-500/15 text-green-400 border border-green-500/30'
                  : 'bg-muted text-foreground hover:bg-muted/70 border border-border'
              ]"
              @click="scrapePlayerStats"
            >
              <Loader2 v-if="playerStatsScraping" class="w-4 h-4 animate-spin" />
              <CheckCircle2 v-else-if="playerStatsDone" class="w-4 h-4" />
              <User2 v-else class="w-4 h-4" />
              {{ playerStatsScraping ? 'Scraping...' : playerStatsDone ? 'Data Diperbarui' : 'Scrape Player Stats' }}
            </button>
          </div>

          <!-- No data state -->
          <div
            v-if="!playerStatsData || (!playerStatsData.home?.length && !playerStatsData.away?.length)"
            class="bg-card rounded-2xl border border-border p-12 text-center text-muted-foreground"
          >
            <User2 class="w-10 h-10 mx-auto mb-3 opacity-40" />
            <p>Belum ada data pemain</p>
            <p class="text-xs mt-1">Klik "Scrape Player Stats" untuk mengambil data dari WhoScored</p>
          </div>

          <template v-else>
            <!-- Team tab toggle -->
            <div class="flex gap-1 bg-muted rounded-lg p-1 w-fit">
              <button
                :class="[
                  'px-4 py-1.5 rounded-md text-sm font-medium transition-colors',
                  playerTeamTab === 'home' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'
                ]"
                @click="playerTeamTab = 'home'"
              >
                {{ playerStatsData.home_team }}
              </button>
              <button
                :class="[
                  'px-4 py-1.5 rounded-md text-sm font-medium transition-colors',
                  playerTeamTab === 'away' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'
                ]"
                @click="playerTeamTab = 'away'"
              >
                {{ playerStatsData.away_team }}
              </button>
            </div>

            <!-- Stat type tabs -->
            <div class="flex gap-4 border-b border-border text-sm">
              <button
                v-for="[key, label, icon] in [['summary','Ringkasan', Star], ['attack','Serangan', Swords], ['defense','Bertahan', Shield], ['passing','Umpan', Send]]"
                :key="key"
                :class="[
                  'flex items-center gap-1.5 pb-3 font-medium border-b-2 transition-colors',
                  playerStatTab === key
                    ? 'border-[#5478FF] text-[#5478FF]'
                    : 'border-transparent text-muted-foreground hover:text-foreground'
                ]"
                @click="playerStatTab = key as any"
              >
                <component :is="icon" class="w-3.5 h-3.5" />
                {{ label }}
              </button>
            </div>

            <!-- Players table -->
            <div class="bg-card rounded-2xl border border-border overflow-hidden">
              <div class="overflow-x-auto">
                <table class="w-full text-sm">
                  <thead>
                    <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/30">
                      <th class="text-left px-5 py-3 min-w-[160px]">Pemain</th>
                      <th class="text-center px-3 py-3 w-12">Pos</th>
                      <th class="text-center px-3 py-3 w-14">App</th>

                      <!-- Summary columns -->
                      <template v-if="playerStatTab === 'summary'">
                        <th class="text-center px-3 py-3 w-12">Gol</th>
                        <th class="text-center px-3 py-3 w-12">Assist</th>
                        <th class="text-center px-3 py-3 w-14">xG</th>
                        <th class="text-center px-3 py-3 w-14">Rating</th>
                        <th class="text-center px-3 py-3 w-12">KK</th>
                        <th class="text-center px-3 py-3 w-12">KM</th>
                      </template>

                      <!-- Attack columns -->
                      <template v-else-if="playerStatTab === 'attack'">
                        <th class="text-center px-3 py-3 w-12">Gol</th>
                        <th class="text-center px-3 py-3 w-14">Shot/G</th>
                        <th class="text-center px-3 py-3 w-14">KeyPass</th>
                        <th class="text-center px-3 py-3 w-14">Dribble</th>
                        <th class="text-center px-3 py-3 w-14">xG/G</th>
                        <th class="text-center px-3 py-3 w-16">xG Total</th>
                      </template>

                      <!-- Defense columns -->
                      <template v-else-if="playerStatTab === 'defense'">
                        <th class="text-center px-3 py-3 w-14">Tackle/G</th>
                        <th class="text-center px-3 py-3 w-14">Intercept</th>
                        <th class="text-center px-3 py-3 w-14">Clearance</th>
                        <th class="text-center px-3 py-3 w-14">Aerial</th>
                        <th class="text-center px-3 py-3 w-12">Foul</th>
                      </template>

                      <!-- Passing columns -->
                      <template v-else-if="playerStatTab === 'passing'">
                        <th class="text-center px-3 py-3 w-12">Assist</th>
                        <th class="text-center px-3 py-3 w-14">Pass/G</th>
                        <th class="text-center px-3 py-3 w-16">Akurasi</th>
                        <th class="text-center px-3 py-3 w-14">KeyPass</th>
                        <th class="text-center px-3 py-3 w-14">LongBall</th>
                      </template>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-border">
                    <tr
                      v-for="p in (playerTeamTab === 'home' ? playerStatsData.home : playerStatsData.away)"
                      :key="p.player_id"
                      class="hover:bg-muted/20 transition-colors"
                    >
                      <!-- Name + age -->
                      <td class="px-5 py-2.5">
                        <div class="font-medium text-foreground truncate max-w-[160px]" :title="p.player_name">
                          {{ p.player_name }}
                        </div>
                        <div v-if="p.age" class="text-[11px] text-muted-foreground">{{ p.age }}y</div>
                      </td>

                      <!-- Position -->
                      <td class="px-3 py-2.5 text-center">
                        <span
                          v-if="p.position"
                          :class="[
                            'px-1.5 py-0.5 rounded text-[10px] font-bold',
                            p.position?.startsWith('G') ? 'bg-amber-500/20 text-amber-400' :
                            p.position?.startsWith('D') ? 'bg-[#5478FF]/15 text-[#5478FF]' :
                            p.position?.startsWith('M') ? 'bg-emerald-500/15 text-emerald-400' :
                            'bg-rose-500/15 text-rose-400'
                          ]"
                        >
                          {{ p.position?.split('(')[0].split(',')[0] ?? '—' }}
                        </span>
                      </td>

                      <!-- Apps -->
                      <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.appearances ?? '—' }}</td>

                      <!-- Summary -->
                      <template v-if="playerStatTab === 'summary'">
                        <td class="px-3 py-2.5 text-center tabular-nums font-semibold" :class="(p.goals ?? 0) > 5 ? 'text-green-400' : 'text-foreground'">
                          {{ p.goals != null ? p.goals.toFixed(0) : '—' }}
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums">{{ p.assists != null ? p.assists.toFixed(0) : '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-sky-400">{{ p.xg_total != null ? p.xg_total.toFixed(2) : '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums">
                          <span
                            v-if="p.avg_rating != null"
                            :class="[
                              'font-semibold',
                              p.avg_rating >= 7.5 ? 'text-green-400' :
                              p.avg_rating >= 6.5 ? 'text-foreground' : 'text-muted-foreground'
                            ]"
                          >{{ p.avg_rating.toFixed(2) }}</span>
                          <span v-else class="text-muted-foreground">—</span>
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-amber-400">{{ p.yellow_cards != null ? p.yellow_cards.toFixed(0) : '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-red-400">{{ p.red_cards != null ? p.red_cards.toFixed(0) : '—' }}</td>
                      </template>

                      <!-- Attack -->
                      <template v-else-if="playerStatTab === 'attack'">
                        <td class="px-3 py-2.5 text-center tabular-nums font-semibold text-foreground">{{ p.goals != null ? p.goals.toFixed(0) : '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.shots_pg?.toFixed(1) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.key_passes_pg?.toFixed(1) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.dribbles_pg?.toFixed(1) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-sky-400">{{ p.xg_pg?.toFixed(2) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-sky-400">{{ p.xg_total?.toFixed(2) ?? '—' }}</td>
                      </template>

                      <!-- Defense -->
                      <template v-else-if="playerStatTab === 'defense'">
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.tackles_pg?.toFixed(1) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).interceptions_pg?.toFixed(1) ?? '—' }}
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).clearances_pg?.toFixed(1) ?? '—' }}
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).aerial_won_pg?.toFixed(1) ?? '—' }}
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).fouls_pg?.toFixed(1) ?? '—' }}
                        </td>
                      </template>

                      <!-- Passing -->
                      <template v-else-if="playerStatTab === 'passing'">
                        <td class="px-3 py-2.5 text-center tabular-nums text-foreground">{{ p.assists != null ? p.assists.toFixed(0) : '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).passes_pg?.toFixed(1) ?? '—' }}
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums">
                          <span v-if="p.pass_accuracy != null" :class="p.pass_accuracy >= 80 ? 'text-green-400' : 'text-muted-foreground'">
                            {{ p.pass_accuracy.toFixed(1) }}%
                          </span>
                          <span v-else class="text-muted-foreground">—</span>
                        </td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">{{ p.key_passes_pg?.toFixed(1) ?? '—' }}</td>
                        <td class="px-3 py-2.5 text-center tabular-nums text-muted-foreground">
                          {{ (p as any).long_balls_pg?.toFixed(1) ?? '—' }}
                        </td>
                      </template>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </template>
        </div>
        <!-- /tab players -->

      </div>
      <!-- /tab content -->
    </template>
  </div>
</template>
