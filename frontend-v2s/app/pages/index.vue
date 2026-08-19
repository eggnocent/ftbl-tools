<script setup lang="ts">
import {
  RefreshCw,
  Search,
  X,
  ChevronDown,
  ShoppingCart,
  SlidersHorizontal,
  Loader2,
  Database,
  Zap,
  Globe,
  Flag,
  TrendingUp,
  CalendarClock,
  CheckCircle2,
  Flame,
  Activity,
  Trash2,
  ExternalLink,
  CircleDot,
  XCircle,
  Users,
  BarChart2,
  Cloud,
} from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'
import type { MatchParams } from '~/composables/useMatches'
import { useFlatLeagues, useLeaguesByTier } from '~/composables/useLeagues'

// ─── Constants ───────────────────────────────────────────────────────────────

const PAGE_SIZE = 16

const DAY_RANGES = [
  { label: 'Kemarin',  daysAhead: 1, daysFrom: -1 },
  { label: 'Hari ini', daysAhead: 1, daysFrom: 0 },
  { label: 'Besok',    daysAhead: 1, daysFrom: 1 },
  { label: '3 Hari',  daysAhead: 3, daysFrom: 0 },
  { label: '7 Hari',  daysAhead: 7, daysFrom: 0 },
  { label: 'Semua',   daysAhead: 30, daysFrom: 0 },
] as const

const STATUS_OPTIONS = [
  { label: 'Akan Datang', value: 'scheduled' },
  { label: 'Selesai',     value: 'finished' },
  { label: 'Semua',       value: '' },
] as const

const HOUR_OPTIONS = [
  { label: 'Semua Jam', start: null, end: null },
  { label: '00 – 03', start: 0,  end: 3  },
  { label: '03 – 06', start: 3,  end: 6  },
  { label: '06 – 09', start: 6,  end: 9  },
  { label: '09 – 12', start: 9,  end: 12 },
  { label: '12 – 15', start: 12, end: 15 },
  { label: '15 – 18', start: 15, end: 18 },
  { label: '18 – 21', start: 18, end: 21 },
  { label: '21 – 24', start: 21, end: 24 },
] as const

const CONTINENTS = [
  { label: 'Eropa',   value: 'europe'   },
  { label: 'Asia',    value: 'asia'     },
  { label: 'Amerika', value: 'americas' },
  { label: 'Afrika',  value: 'africa'   },
]

const TIER_A_STATS_LEAGUES = [
  { id: 'eng.1', name: 'Premier League' },
  { id: 'eng.2', name: 'Championship' },
  { id: 'eng.3', name: 'League One' },
  { id: 'eng.4', name: 'League Two' },
  { id: 'esp.1', name: 'La Liga' },
  { id: 'ita.1', name: 'Serie A' },
  { id: 'ger.1', name: 'Bundesliga' },
  { id: 'ger.2', name: '2. Bundesliga' },
  { id: 'fra.1', name: 'Ligue 1' },
  { id: 'ned.1', name: 'Eredivisie' },
  { id: 'por.1', name: 'Primeira Liga' },
  { id: 'bel.1', name: 'Pro League' },
  { id: 'tur.1', name: 'Süper Lig' },
  { id: 'rus.1', name: 'Russian Premier League' },
  { id: 'sco.1', name: 'Scottish Premiership' },
  { id: 'bra.1', name: 'Brasileirão Série A' },
  { id: 'usa.1', name: 'MLS' },
] as const

// ─── Route + State ───────────────────────────────────────────────────────────

const route  = useRoute()
const router = useRouter()
const config = useRuntimeConfig()
const cartStore = useCartStore()
const cartOpen   = ref(false)

// tutup cart saat generate selesai
watch(() => cartStore.isGenerating, (v) => { if (!v && cartStore.queue) cartOpen.value = true })

function queueStatusForMatch(matchId: number) {
  return cartStore.queue?.items.find(i => i.match_id === matchId)?.status ?? null
}

function formatMatchDate(d: string) {
  try {
    return new Date(d).toLocaleDateString('id-ID', { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
  } catch { return d }
}

const leagueFromQuery = computed(() => {
  const q = route.query.league
  return typeof q === 'string' ? q : undefined
})

const flatLeagues = useFlatLeagues()
const { refresh: refreshLeagues } = useLeaguesByTier()
const activeLeagueName = computed(() => {
  if (!leagueFromQuery.value) return null
  return flatLeagues.value.find(l => l.id === leagueFromQuery.value)?.name ?? leagueFromQuery.value
})

function clearLeagueFilter() {
  router.push({ query: { ...route.query, league: undefined } })
}

// NT competitions — show Scrape xG/xA button when one of these is active
const NT_SLUGS = new Set([
  'fifa.world', 'fifa.worldq.uefa', 'fifa.worldq.conmebol', 'fifa.worldq.concacaf',
  'fifa.worldq.afc', 'fifa.worldq.caf', 'uefa.nations', 'concacaf.nations.league',
  'fifa.friendly', 'conmebol.america', 'uefa.euro', 'caf.nations', 'afc.asian.cup',
])
const isNTLeague = computed(() => !!leagueFromQuery.value && NT_SLUGS.has(leagueFromQuery.value))

// Filter state
const selectedDayIndex  = ref(4) // default "7 Hari"
const status            = ref<string>('scheduled')
const teamSearch        = ref('')
const searchOpen        = ref(false)
const hourMenuOpen      = ref(false)
const selectedHourIndex = ref(0)
const page              = ref(1)

// Derived filter values
const currentDayRange = computed(() => DAY_RANGES[selectedDayIndex.value])
const currentHour     = computed(() => HOUR_OPTIONS[selectedHourIndex.value])
const hourIsFiltered  = computed(() => selectedHourIndex.value > 0)

// Reset page on filter change
watch(
  [selectedDayIndex, status, teamSearch, selectedHourIndex, leagueFromQuery, activeLeagueName],
  () => { page.value = 1 }
)

// API params — kirim nama liga (bukan ID) ke backend
const params = computed<MatchParams>(() => ({
  league:     activeLeagueName.value ?? undefined,
  status:     status.value || undefined,
  days_ahead: currentDayRange.value.daysAhead,
  days_from:  currentDayRange.value.daysFrom,
  hour_from:  currentHour.value.start ?? undefined,
  hour_to:    currentHour.value.end   ?? undefined,
}))

const { data: allMatches, pending, refresh } = useMatches(params)

// ─── Stats summary ────────────────────────────────────────────────────────────

const summaryStats = computed(() => {
  const list = allMatches.value ?? []
  const liveCount = list.filter(m => m.status === 'in_progress').length
  const withPred  = list.filter(m => (m.predictions?.length ?? 0) > 0).length
  const valueBets = list.filter(m => m.predictions?.some(p => p.is_value_bet)).length
  return { total: list.length, live: liveCount, withPred, valueBets }
})

// ─── Client-side search + pagination ─────────────────────────────────────────

const filteredMatches = computed(() => {
  const list = allMatches.value ?? []
  const q = teamSearch.value.trim().toLowerCase()
  if (!q) return list
  return list.filter(
    m =>
      m.home_team.toLowerCase().includes(q) ||
      m.away_team.toLowerCase().includes(q)
  )
})

const totalPages = computed(() =>
  Math.max(1, Math.ceil(filteredMatches.value.length / PAGE_SIZE))
)

const paginatedMatches = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE
  return filteredMatches.value.slice(start, start + PAGE_SIZE)
})

// Group by date
function formatGroupLabel(dateStr: string): string {
  const date = new Date(dateStr)
  const now   = new Date()
  const todayStart    = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const tomorrowStart = new Date(todayStart.getTime() + 86400000)
  const matchDay = new Date(date.getFullYear(), date.getMonth(), date.getDate())
  if (matchDay.getTime() === todayStart.getTime())    return 'Hari ini'
  if (matchDay.getTime() === tomorrowStart.getTime()) return 'Besok'
  const dayNames   = ['Minggu', 'Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu']
  const monthNames = ['Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Ags', 'Sep', 'Okt', 'Nov', 'Des']
  return `${dayNames[date.getDay()]}, ${date.getDate()} ${monthNames[date.getMonth()]}`
}

const groupedMatches = computed(() => {
  const groups: { label: string; matches: typeof paginatedMatches.value }[] = []
  const seen = new Map<string, number>()
  for (const match of paginatedMatches.value) {
    const day = match.match_date.slice(0, 10)
    if (!seen.has(day)) {
      seen.set(day, groups.length)
      groups.push({ label: formatGroupLabel(match.match_date), matches: [] })
    }
    groups[seen.get(day)!].matches.push(match)
  }
  return groups
})

// ─── Scraping ────────────────────────────────────────────────────────────────

const scraping     = ref(false)
const scrapeMessage = ref<string | null>(null)
let scrapeTimer: ReturnType<typeof setTimeout> | null = null

interface MatchBatchScrapeJob {
  id: number
  status: string
  total_items: number
  processed_items: number
  success_count: number
  failed_count: number
  progress_percent: number
  error_summary?: string | null
}

const matchBatchScrapeJob = ref<MatchBatchScrapeJob | null>(null)
let matchBatchScrapePoll: ReturnType<typeof setTimeout> | null = null
let matchBatchScrapePollGeneration = 0
const matchBatchTerminalStatuses = new Set(['SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED'])
const matchBatchScrapeRunning = computed(() => {
  const current = matchBatchScrapeJob.value
  return !!current && !matchBatchTerminalStatuses.has(current.status)
})
// Tombol batch hanya untuk window SATU HARI (Hari ini / Besok) + status upcoming.
// Filter multi-hari (3/7/Semua) tetap diblokir: itu kontrak asli endpoint-nya —
// satu klik tak boleh menyeret puluhan hari fixture ke dalam scrape yang mahal.
// Filter JAM justru hanya mengecilkan batch, jadi ia diwarisi.
const canScrapeMatchWindow = computed(() =>
  currentDayRange.value.daysAhead === 1 &&
  currentDayRange.value.daysFrom >= 0 &&
  status.value === 'scheduled'
)

// Label window untuk tombol/toast — pakai label filter apa adanya supaya yang
// tertulis di tombol = yang sedang terlihat di daftar.
const scrapeWindowLabel = computed(() => {
  const day = currentDayRange.value.label.toLowerCase()
  return hourIsFiltered.value ? `${day} · ${currentHour.value.label}` : day
})
const runningWindowLabel = ref(scrapeWindowLabel.value)

function stopMatchBatchScrapePolling() {
  if (matchBatchScrapePoll) clearTimeout(matchBatchScrapePoll)
  matchBatchScrapePoll = null
  matchBatchScrapePollGeneration += 1
}

async function pollMatchBatchScrapeJob(jobId: number, generation: number) {
  if (generation !== matchBatchScrapePollGeneration) return
  try {
    const job = await $fetch<MatchBatchScrapeJob>(`/scrape/jobs/${jobId}`, {
      baseURL: config.public.apiBase,
    })
    if (generation !== matchBatchScrapePollGeneration) return
    matchBatchScrapeJob.value = job
    if (matchBatchTerminalStatuses.has(job.status)) {
      stopMatchBatchScrapePolling()
      await refresh()
      const suffix = job.failed_count ? ` · ${job.failed_count} gagal` : ''
      scrapeMessage.value = `Scrape match ${runningWindowLabel.value} ${job.status === 'SUCCESS' ? 'selesai' : 'selesai sebagian'}: ${job.success_count}/${job.total_items}${suffix}`
      scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 6000)
      return
    }
  } catch {
    if (generation !== matchBatchScrapePollGeneration) return
    scrapeMessage.value = `Gagal membaca progress scrape match ${runningWindowLabel.value}`
    stopMatchBatchScrapePolling()
    return
  }
  if (generation !== matchBatchScrapePollGeneration) return
  matchBatchScrapePoll = setTimeout(
    () => void pollMatchBatchScrapeJob(jobId, generation),
    2500,
  )
}

async function handleScrapeMatchWindow() {
  if (!canScrapeMatchWindow.value || matchBatchScrapeRunning.value) return
  stopMatchBatchScrapePolling()
  const generation = matchBatchScrapePollGeneration
  // Bekukan label window yang DIKIRIM: user bisa mengganti filter saat batch
  // masih jalan, dan toast progres harus tetap menyebut window yang di-scrape.
  runningWindowLabel.value = scrapeWindowLabel.value
  try {
    const queued = await $fetch<{ status: string; job_id?: number; total_items: number }>(
      '/scrape/matches/window/all',
      {
        baseURL: config.public.apiBase,
        method: 'POST',
        query: {
          day_offset: currentDayRange.value.daysFrom,
          hour_from:  currentHour.value.start ?? undefined,
          hour_to:    currentHour.value.end   ?? undefined,
        },
      },
    )
    if (queued.status === 'NO_MATCHES') {
      scrapeMessage.value = `Tidak ada match akan datang ${runningWindowLabel.value} untuk di-scrape`
      scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 4000)
      return
    }
    if (!queued.job_id) throw new Error('batch job id missing')
    matchBatchScrapeJob.value = {
      id: queued.job_id,
      status: queued.status,
      total_items: queued.total_items,
      processed_items: 0,
      success_count: 0,
      failed_count: 0,
      progress_percent: 0,
    }
    scrapeMessage.value = `Memulai scrape ${queued.total_items} match ${runningWindowLabel.value}...`
    await pollMatchBatchScrapeJob(queued.job_id, generation)
  } catch {
    scrapeMessage.value = `Gagal memulai scrape match ${runningWindowLabel.value}`
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 4000)
  }
}

async function handleRefreshEspn() {
  if (scraping.value) return
  scraping.value = true
  scrapeMessage.value = 'Scraping ESPN...'
  try {
    await $fetch('/scrape/espn/all', { baseURL: config.public.apiBase, method: 'POST' })
    scrapeMessage.value = 'Scrape ESPN berjalan di background...'
    const poll = async () => {
      try {
        const state = await $fetch<{ status: string; failed?: string[] }>('/scrape/espn/all/status', {
          baseURL: config.public.apiBase,
        })
        if (state.status === 'RUNNING') {
          scrapeTimer = setTimeout(() => void poll(), 5000)
          return
        }
        await Promise.all([refresh(), refreshLeagues()])
        scraping.value = false
        scrapeMessage.value = state.status === 'FAILED'
          ? `Scrape selesai sebagian: ${state.failed?.length ?? 0} liga gagal`
          : 'Scrape ESPN selesai'
        scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 6000)
      } catch {
        scrapeTimer = setTimeout(() => void poll(), 5000)
      }
    }
    scrapeTimer = setTimeout(() => void poll(), 1000)
  } catch {
    scrapeMessage.value = 'Gagal scrape ESPN'
    scraping.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 4000)
  }
}

// ─── Scrape NT stats (team stats for NT competitions) ─────────────────────────

const scrapingNTStats = ref(false)

async function handleScrapeNTStats() {
  if (scrapingNTStats.value || !activeLeagueName.value) return
  scrapingNTStats.value = true
  scrapeMessage.value = `Scraping stats tim (${activeLeagueName.value})...`
  try {
    await $fetch('/scrape/nt/stats', {
      baseURL: config.public.apiBase,
      method: 'POST',
      query: { competition: activeLeagueName.value },
    })
    scrapeMessage.value = `Stats ${activeLeagueName.value} berhasil di-queue`
  } catch {
    scrapeMessage.value = 'Gagal scrape NT stats'
  } finally {
    scrapingNTStats.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 4000)
  }
}

// ─── Scrape xG/xA players (NT leagues) ───────────────────────────────────────

const scrapingPlayers = ref(false)

async function handleScrapePlayers() {
  if (scrapingPlayers.value || !activeLeagueName.value) return
  scrapingPlayers.value = true
  scrapeMessage.value = `Scraping xG/xA pemain (${activeLeagueName.value})...`
  try {
    const res = await $fetch<{ message: string; teams: number }>(
      '/scrape/players/league',
      { baseURL: config.public.apiBase, method: 'POST', query: { league: activeLeagueName.value } }
    )
    scrapeMessage.value = res.message
  } catch {
    scrapeMessage.value = 'Gagal scrape player stats'
  } finally {
    scrapingPlayers.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 6000)
  }
}

// ─── Stats scrape ─────────────────────────────────────────────────────────────

const statsMenuOpen  = ref(false)
const scrapingStats  = ref<string | null>(null)

async function handleScrapeStats(continent: string) {
  statsMenuOpen.value = false
  scrapingStats.value = continent
  const path = continent === 'all'
    ? '/scrape/sofascore/stats/continents/all'
    : `/scrape/sofascore/stats/continent/${continent}`
  try {
    await $fetch(path, { baseURL: config.public.apiBase, method: 'POST' })
    scrapeMessage.value = `Stats ${continent === 'all' ? 'semua benua' : continent} berhasil di-queue`
  } catch {
    scrapeMessage.value = 'Gagal scrape stats'
  } finally {
    scrapingStats.value = null
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 4000)
  }
}

// ─── Scrape NT all (fixtures + Sofascore stats + recompute) ──────────────────

const scrapingNTAll = ref(false)

async function handleScrapeNTAll() {
  if (scrapingNTAll.value) return
  scrapingNTAll.value = true
  statsMenuOpen.value = false
  scrapeMessage.value = 'Scraping NT fixtures + stats...'
  try {
    await $fetch('/scrape/nt/all', { baseURL: config.public.apiBase, method: 'POST' })
    scrapeMessage.value = 'NT scrape berhasil di-queue (fixtures + stats semua kompetisi)'
  } catch {
    scrapeMessage.value = 'Gagal scrape NT'
  } finally {
    scrapingNTAll.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 5000)
  }
}

const scrapingTierAStats = ref(false)
const tierAStatsDone = ref(0)
const tierAStatsFailed = ref(0)
const tierAStatsCurrent = ref<string | null>(null)
const tierAStatsTotal = TIER_A_STATS_LEAGUES.length
const tierAStatsProgressPct = computed(() => Math.min(100, Math.round((tierAStatsDone.value / tierAStatsTotal) * 100)))

async function handleScrapeTierAStats() {
  if (scrapingTierAStats.value) return
  scrapingTierAStats.value = true
  statsMenuOpen.value = false
  tierAStatsDone.value = 0
  tierAStatsFailed.value = 0
  tierAStatsCurrent.value = null
  scrapeMessage.value = `Scraping WhoScored team stats Tier A (0/${tierAStatsTotal})...`

  for (const league of TIER_A_STATS_LEAGUES) {
    tierAStatsCurrent.value = league.name
    scrapeMessage.value = `Scraping Tier A: ${league.name} (${tierAStatsDone.value}/${tierAStatsTotal})...`
    try {
      const res = await $fetch<{ warning?: string | null; persisted?: { saved_teams?: number } | null }>(
        '/scrape/whoscored/team-stats',
        {
          baseURL: config.public.apiBase,
          method: 'POST',
          query: { league: league.id, persist: 'true' },
        },
      )
      if (res.warning) {
        tierAStatsFailed.value += 1
      }
    } catch {
      tierAStatsFailed.value += 1
    } finally {
      tierAStatsDone.value += 1
    }
  }

  tierAStatsCurrent.value = null
  scrapingTierAStats.value = false
  scrapeMessage.value = tierAStatsFailed.value
    ? `Tier A selesai sebagian: ${tierAStatsFailed.value}/${tierAStatsTotal} liga perlu dicek ulang`
    : `Tier A selesai: ${tierAStatsTotal}/${tierAStatsTotal} liga berhasil diproses`
  scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 7000)
  await refreshLeagues()
}

const scrapingTierB = ref(false)
interface TierBScrapeJob {
  id: number
  status: string
  total_items: number
  processed_items: number
  success_count: number
  failed_count: number
  progress_percent: number
  error_summary?: string | null
}

const tierBScrapeJob = ref<TierBScrapeJob | null>(null)
let tierBScrapePoll: ReturnType<typeof setTimeout> | null = null
let tierBScrapePollGeneration = 0
let tierBScrapePollFailures = 0
const tierBTerminalStatuses = new Set(['SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED'])
const tierBProgressPct = computed(() => Math.min(100, Math.max(0, tierBScrapeJob.value?.progress_percent ?? 0)))

function stopTierBScrapePolling() {
  if (tierBScrapePoll) clearTimeout(tierBScrapePoll)
  tierBScrapePoll = null
  tierBScrapePollGeneration += 1
}

async function pollTierBScrapeJob(jobId: number, generation: number) {
  if (generation !== tierBScrapePollGeneration) return
  try {
    const job = await $fetch<TierBScrapeJob>(`/scrape/jobs/${jobId}`, {
      baseURL: config.public.apiBase,
    })
    if (generation !== tierBScrapePollGeneration) return
    tierBScrapePollFailures = 0
    tierBScrapeJob.value = job
    if (tierBTerminalStatuses.has(job.status)) {
      stopTierBScrapePolling()
      scrapingTierB.value = false
      if (job.status === 'SUCCESS') {
        scrapeMessage.value = `Tier B selesai: ${job.processed_items}/${job.total_items} tahap diproses`
      } else if (job.status === 'CANCELLED') {
        scrapeMessage.value = `Tier B dibatalkan pada ${job.processed_items}/${job.total_items} tahap`
      } else if (job.status === 'PARTIAL_SUCCESS') {
        scrapeMessage.value = `Tier B selesai sebagian: ${job.failed_count} tahap gagal`
      } else {
        scrapeMessage.value = `Tier B gagal: ${job.failed_count} tahap gagal`
      }
      await refreshLeagues()
      return
    }
  } catch {
    if (generation !== tierBScrapePollGeneration) return
    tierBScrapePollFailures += 1
    if (tierBScrapePollFailures >= 3) {
      stopTierBScrapePolling()
      scrapingTierB.value = false
      scrapeMessage.value = 'Gagal membaca progress Tier B setelah 3 percobaan'
      return
    }
    scrapeMessage.value = `Koneksi progress Tier B terganggu, mencoba lagi (${tierBScrapePollFailures}/3)`
  }

  if (generation !== tierBScrapePollGeneration || !scrapingTierB.value) return
  tierBScrapePoll = setTimeout(
    () => void pollTierBScrapeJob(jobId, generation),
    2000,
  )
}

async function handleScrapeTierB() {
  if (scrapingTierB.value) return
  stopTierBScrapePolling()
  const generation = tierBScrapePollGeneration
  scrapingTierB.value = true
  scrapeMessage.value = 'Scraping Sofascore team stats semua liga Tier B...'
  try {
    const queued = await $fetch<TierBScrapeJob>('/scrape/sofascore/stats-all/B', {
      baseURL: config.public.apiBase,
      method: 'POST',
    })
    if (generation !== tierBScrapePollGeneration) return
    tierBScrapeJob.value = queued
    tierBScrapePollFailures = 0
    await pollTierBScrapeJob(queued.id, generation)
  } catch {
    if (generation !== tierBScrapePollGeneration) return
    stopTierBScrapePolling()
    scrapeMessage.value = 'Gagal scrape Tier B'
    scrapingTierB.value = false
  }
}

// ─── Hitung xG ────────────────────────────────────────────────────────────────

const xgLoading = ref(false)

async function handleHitungXg() {
  if (xgLoading.value) return
  xgLoading.value = true
  statsMenuOpen.value = false
  try {
    const res = await $fetch<{ updated: number }>(
      '/scrape/sofascore/compute-xg-all',
      { baseURL: config.public.apiBase, method: 'POST' }
    )
    scrapeMessage.value = `xG dihitung: ${res.updated ?? '?'} match diupdate`
  } catch {
    scrapeMessage.value = 'Gagal hitung xG'
  } finally {
    xgLoading.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 5000)
  }
}

// ─── Predict batch ────────────────────────────────────────────────────────────

const predicting = ref(false)

async function handlePredictBatch() {
  if (predicting.value) return
  predicting.value = true
  scrapeMessage.value = 'Memulai batch predict...'
  const range = currentDayRange.value
  try {
    await $fetch('/predict/batch', {
      baseURL: config.public.apiBase,
      method: 'POST',
      query: { days_ahead: range.daysAhead, league: activeLeagueName.value ?? undefined },
    })
    scrapeMessage.value = 'Batch predict selesai di-queue'
  } catch {
    scrapeMessage.value = 'Gagal batch predict'
  } finally {
    predicting.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 5000)
  }
}

// ─── Tour event listeners ──────────────────────────────────────────────────────
function onTourOpenTools() { statsMenuOpen.value = true }
function onTourCloseTools() { statsMenuOpen.value = false }

onMounted(() => {
  window.addEventListener('tour:open-tools', onTourOpenTools)
  window.addEventListener('tour:close-tools', onTourCloseTools)
})

onUnmounted(() => {
  if (scrapeTimer)         clearTimeout(scrapeTimer)
  stopTierBScrapePolling()
  stopMatchBatchScrapePolling()
  window.removeEventListener('tour:open-tools', onTourOpenTools)
  window.removeEventListener('tour:close-tools', onTourCloseTools)
})

// ─── UI helpers ───────────────────────────────────────────────────────────────

function toggleSearch() {
  searchOpen.value = !searchOpen.value
  if (!searchOpen.value) teamSearch.value = ''
}

function statusActiveClass(val: string) {
  if (val === 'scheduled') return 'bg-[#5478FF] text-white border-[#5478FF] font-semibold'
  if (val === 'finished')  return 'bg-[#111FA2] text-white border-[#111FA2] font-semibold'
  return 'bg-[#53CBF3] text-[#0a3d52] border-[#53CBF3] font-semibold'
}

// Active filter count (for indicator dot on Tools button)
const activeFilterCount = computed(() => {
  let n = 0
  if (hourIsFiltered.value) n++
  return n
})
</script>

<template>
  <div class="min-h-screen flex flex-col">

    <!-- ── Sticky Toolbar ─────────────────────────────────────────────────── -->
    <div class="sticky top-0 z-30 bg-card/95 backdrop-blur border-b border-border">

      <!-- Top row: title + actions -->
      <div class="px-6 pt-5 pb-3 flex items-center gap-3">
        <!-- Title -->
        <div class="flex-1 min-w-0">
          <h1 class="text-xl font-bold text-foreground leading-none">Dashboard</h1>
          <p class="text-xs text-muted-foreground mt-0.5">
            {{ activeLeagueName ?? 'Pertandingan mendatang & hasil terkini' }}
          </p>
        </div>

        <!-- Cart dropdown -->
        <div v-if="cartStore.count > 0 || cartStore.queue" class="relative">
          <!-- Toggle button -->
          <button
            :class="[
              'relative flex items-center gap-2 h-9 px-4 rounded-xl text-sm font-bold transition-all shadow-sm',
              cartOpen
                ? 'bg-[#FFDE42]/80 text-[#111FA2]'
                : 'bg-[#FFDE42] text-[#111FA2] hover:bg-[#f5d100]',
            ]"
            @click="cartOpen = !cartOpen"
          >
            <Loader2 v-if="cartStore.isGenerating" class="w-4 h-4 animate-spin" />
            <ShoppingCart v-else class="w-4 h-4" />
            <span>
              {{ cartStore.isGenerating
                ? `${cartStore.progress.done}/${cartStore.progress.total}`
                : `Predict (${cartStore.count})`
              }}
            </span>
            <ChevronDown :class="['w-3.5 h-3.5 transition-transform', cartOpen ? 'rotate-180' : '']" />
          </button>

          <!-- Panel -->
          <Transition
            enter-active-class="transition-all duration-150 origin-top-right"
            enter-from-class="opacity-0 scale-95"
            enter-to-class="opacity-100 scale-100"
            leave-active-class="transition-all duration-100 origin-top-right"
            leave-from-class="opacity-100 scale-100"
            leave-to-class="opacity-0 scale-95"
          >
            <div
              v-if="cartOpen"
              class="absolute right-0 top-full mt-2 w-80 bg-card border border-border rounded-2xl shadow-xl z-50 overflow-hidden"
            >
              <!-- Header -->
              <div class="px-4 py-3 border-b border-border flex items-center justify-between bg-muted/30">
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">
                  Queue Predict ({{ cartStore.count }})
                </p>
                <button
                  v-if="!cartStore.isGenerating"
                  class="text-xs text-muted-foreground hover:text-rose-500 transition-colors"
                  @click="cartStore.clear(); cartOpen = false"
                >
                  Kosongkan
                </button>
              </div>

              <!-- Match list -->
              <div class="max-h-72 overflow-y-auto divide-y divide-border">
                <div
                  v-for="item in cartStore.items"
                  :key="item.id"
                  class="flex items-center gap-2 px-4 py-2.5"
                >
                  <!-- Status icon saat generating -->
                  <div class="shrink-0 w-4">
                    <Loader2
                      v-if="queueStatusForMatch(item.id) === 'processing'"
                      class="w-4 h-4 text-[#5478FF] animate-spin"
                    />
                    <CheckCircle2
                      v-else-if="queueStatusForMatch(item.id) === 'done'"
                      class="w-4 h-4 text-emerald-500"
                    />
                    <XCircle
                      v-else-if="queueStatusForMatch(item.id) === 'error'"
                      class="w-4 h-4 text-rose-400"
                    />
                    <CircleDot
                      v-else-if="cartStore.isGenerating"
                      class="w-4 h-4 text-muted-foreground/40"
                    />
                  </div>

                  <!-- Match info -->
                  <div class="flex-1 min-w-0">
                    <p class="text-xs font-semibold text-foreground truncate leading-tight">
                      {{ item.home_team }} vs {{ item.away_team }}
                    </p>
                    <p class="text-[10px] text-muted-foreground/70 truncate">
                      {{ item.league }} · {{ formatMatchDate(item.match_date) }}
                    </p>
                    <p
                      v-if="cartStore.queue?.items.find(q => q.match_id === item.id)?.analysis_only"
                      class="text-[10px] font-medium text-amber-600"
                    >
                      Analisis saja — bukan prediksi prematch
                    </p>
                  </div>

                  <!-- Actions -->
                  <div class="flex items-center gap-1 shrink-0">
                    <NuxtLink
                      :to="`/matches/${item.id}`"
                      class="p-1 rounded-lg text-muted-foreground hover:text-[#5478FF] hover:bg-[#5478FF]/10 transition-colors"
                      title="Detail match"
                    >
                      <ExternalLink class="w-3.5 h-3.5" />
                    </NuxtLink>
                    <button
                      v-if="!cartStore.isGenerating"
                      class="p-1 rounded-lg text-muted-foreground hover:text-rose-500 hover:bg-rose-50 transition-colors"
                      title="Hapus dari queue"
                      @click="cartStore.remove(item.id)"
                    >
                      <Trash2 class="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>
              </div>

              <!-- Footer: Generate button -->
              <div class="px-4 py-3 border-t border-border bg-muted/20">
                <button
                  class="w-full flex items-center justify-center gap-2 h-9 rounded-xl text-sm font-bold bg-[#111FA2] text-white hover:bg-[#0d1880] transition-colors disabled:opacity-50"
                  :disabled="cartStore.isGenerating"
                  @click="cartStore.generate()"
                >
                  <Loader2 v-if="cartStore.isGenerating" class="w-4 h-4 animate-spin" />
                  <Zap v-else class="w-4 h-4" />
                  {{ cartStore.isGenerating
                    ? `Generating ${cartStore.progress.done}/${cartStore.progress.total}…`
                    : `Generate ${cartStore.count} Prediksi`
                  }}
                </button>
              </div>
            </div>
          </Transition>
        </div>

        <!-- Search -->
        <div class="flex items-center">
          <Transition
            enter-active-class="transition-all duration-200"
            enter-from-class="opacity-0 w-0"
            enter-to-class="opacity-100 w-44"
            leave-active-class="transition-all duration-200"
            leave-from-class="opacity-100 w-44"
            leave-to-class="opacity-0 w-0"
          >
            <input
              v-if="searchOpen"
              v-model="teamSearch"
              type="text"
              placeholder="Cari tim..."
              class="h-9 rounded-l-xl border border-r-0 border-border bg-background text-sm px-3 text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-[#53CBF3] w-44"
              autofocus
            />
          </Transition>
          <button
            :class="[
              'h-9 px-3 border border-border transition-colors',
              searchOpen
                ? 'rounded-r-xl bg-[#53CBF3]/20 text-[#0a5f80] border-[#53CBF3]'
                : 'rounded-xl bg-card text-muted-foreground hover:bg-muted hover:text-foreground',
            ]"
            @click="toggleSearch"
          >
            <X v-if="searchOpen" class="w-4 h-4" />
            <Search v-else class="w-4 h-4" />
          </button>
        </div>

        <!-- Tools dropdown -->
        <div class="relative">
          <button
            data-tour="tools-btn"
            :class="[
              'relative flex items-center gap-1.5 h-9 px-4 rounded-xl text-sm font-medium border transition-all',
              statsMenuOpen
                ? 'bg-muted text-foreground border-border'
                : 'border-border text-muted-foreground hover:text-foreground hover:bg-muted',
            ]"
            @click="statsMenuOpen = !statsMenuOpen"
          >
            <SlidersHorizontal class="w-4 h-4" />
            <span class="hidden sm:inline">Tools</span>
            <ChevronDown :class="['w-3.5 h-3.5 transition-transform', statsMenuOpen ? 'rotate-180' : '']" />
            <!-- Active filter indicator -->
            <span
              v-if="activeFilterCount > 0"
              class="absolute -top-1 -right-1 w-4 h-4 rounded-full bg-[#5478FF] text-white text-[9px] font-bold flex items-center justify-center"
            >
              {{ activeFilterCount }}
            </span>
          </button>

          <Transition
            enter-active-class="transition-all duration-150 origin-top-right"
            enter-from-class="opacity-0 scale-95"
            enter-to-class="opacity-100 scale-100"
            leave-active-class="transition-all duration-100 origin-top-right"
            leave-from-class="opacity-100 scale-100"
            leave-to-class="opacity-0 scale-95"
          >
            <div
              v-if="statsMenuOpen"
              class="absolute right-0 top-full mt-2 w-56 bg-card border border-border rounded-2xl shadow-xl z-50 overflow-hidden"
            >
              <!-- Data -->
              <div class="px-3 pt-3 pb-1">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground/60 px-1 mb-1">Data</p>
                <button
                  data-tour="tool-refresh-espn"
                  class="w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-sm text-muted-foreground hover:bg-red-50 hover:text-red-700 transition-colors disabled:opacity-40"
                  :disabled="scraping"
                  @click="statsMenuOpen = false; handleRefreshEspn()"
                >
                  <RefreshCw :class="['w-4 h-4 text-[#5478FF]', scraping ? 'animate-spin' : '']" />
                  <span>Refresh ESPN</span>
                  <span v-if="scraping" class="ml-auto text-xs text-red-400">...</span>
                </button>
                <!-- Hitung xG -->
                <button
                  data-tour="tool-hitung-xg"
                  class="w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-sm text-muted-foreground hover:bg-orange-50 hover:text-orange-700 transition-colors disabled:opacity-40"
                  :disabled="xgLoading"
                  @click="handleHitungXg"
                >
                  <Activity :class="['w-4 h-4 text-orange-400', xgLoading ? 'animate-pulse' : '']" />
                  <span>Hitung xG</span>
                  <Loader2 v-if="xgLoading" class="w-3.5 h-3.5 animate-spin ml-auto" />
                </button>
              </div>

              <div class="mx-3 border-t border-border my-1" />

              <!-- Stats per continent -->
              <div class="px-3 pb-1">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground/60 px-1 mb-1 pt-1">Stats</p>
                <button
                  v-for="c in CONTINENTS"
                  :key="c.value"
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm text-muted-foreground hover:bg-violet-50 hover:text-violet-800 transition-colors disabled:opacity-40"
                  :disabled="!!scrapingStats"
                  @click="handleScrapeStats(c.value)"
                >
                  <Database :class="['w-3.5 h-3.5 text-violet-400', scrapingStats === c.value ? 'animate-pulse' : '']" />
                  {{ c.label }}
                </button>
                <button
                  data-tour="tool-stats-all"
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold text-violet-800 hover:bg-violet-50 transition-colors disabled:opacity-40"
                  :disabled="!!scrapingStats"
                  @click="handleScrapeStats('all')"
                >
                  <Globe :class="['w-3.5 h-3.5 text-violet-400', scrapingStats === 'all' ? 'animate-pulse' : '']" />
                  Semua Benua
                </button>
                <button
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold text-amber-800 hover:bg-amber-50 transition-colors disabled:opacity-40"
                  :disabled="scrapingNTAll"
                  @click="handleScrapeNTAll"
                >
                  <Flag :class="['w-3.5 h-3.5 text-amber-500', scrapingNTAll ? 'animate-pulse' : '']" />
                  National
                </button>
                <button
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold text-emerald-800 hover:bg-emerald-50 transition-colors disabled:opacity-40"
                  :disabled="scrapingTierAStats"
                  @click="handleScrapeTierAStats"
                >
                  <TrendingUp :class="['w-3.5 h-3.5 text-emerald-500', scrapingTierAStats ? 'animate-pulse' : '']" />
                  Tier A (WhoScored)
                  <Loader2 v-if="scrapingTierAStats" class="w-3.5 h-3.5 animate-spin ml-auto" />
                </button>
                <div v-if="scrapingTierAStats || tierAStatsDone > 0" class="px-3 pt-1 pb-2">
                  <div class="mb-1 flex items-center justify-between text-[10px] font-medium text-emerald-700">
                    <span>
                      Tier A {{ tierAStatsProgressPct }}%
                      <template v-if="tierAStatsCurrent"> · {{ tierAStatsCurrent }}</template>
                    </span>
                    <span>{{ tierAStatsDone }}/{{ tierAStatsTotal }}</span>
                  </div>
                  <div
                    class="h-1 overflow-hidden rounded-full bg-emerald-100"
                    role="progressbar"
                    aria-label="Progress scrape Tier A"
                    :aria-valuenow="tierAStatsProgressPct"
                    aria-valuemin="0"
                    aria-valuemax="100"
                  >
                    <div
                      :class="[
                        'h-full rounded-full transition-all duration-300',
                        tierAStatsFailed > 0 && !scrapingTierAStats ? 'bg-amber-500' : 'bg-emerald-500',
                      ]"
                      :style="{ width: `${tierAStatsProgressPct}%` }"
                    />
                  </div>
                </div>
                <button
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold text-sky-800 hover:bg-sky-50 transition-colors disabled:opacity-40"
                  :disabled="scrapingTierB"
                  @click="handleScrapeTierB"
                >
                  <Cloud :class="['w-3.5 h-3.5 text-sky-500', scrapingTierB ? 'animate-pulse' : '']" />
                  Tier B (Sofascore)
                </button>
                <div v-if="tierBScrapeJob" class="px-3 pt-1 pb-2">
                  <div class="mb-1 flex items-center justify-between text-[10px] font-medium text-sky-700">
                    <span>Tier B {{ Math.round(tierBProgressPct) }}%</span>
                    <span>{{ tierBScrapeJob.processed_items }}/{{ tierBScrapeJob.total_items }}</span>
                  </div>
                  <div
                    class="h-1 overflow-hidden rounded-full bg-sky-100"
                    role="progressbar"
                    aria-label="Progress scrape Tier B"
                    :aria-valuenow="tierBProgressPct"
                    aria-valuemin="0"
                    aria-valuemax="100"
                  >
                    <div
                      :class="[
                        'h-full rounded-full transition-all duration-300',
                        tierBScrapeJob.status === 'SUCCESS' ? 'bg-emerald-500'
                          : tierBScrapeJob.status === 'PARTIAL_SUCCESS' ? 'bg-amber-500'
                          : tierBScrapeJob.status === 'FAILED' ? 'bg-rose-500'
                            : 'bg-sky-500',
                      ]"
                      :style="{ width: `${tierBProgressPct}%` }"
                    />
                  </div>
                  <p v-if="tierBScrapeJob.error_summary" class="mt-1 text-[10px] text-rose-600">
                    {{ tierBScrapeJob.error_summary }}
                  </p>
                </div>
              </div>

              <div class="mx-3 border-t border-border my-1" />

              <!-- Predict -->
              <div class="px-3 pb-3">
                <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground/60 px-1 mb-1 pt-1">Predict</p>
                <button
                  class="w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-sm text-muted-foreground hover:bg-amber-50 hover:text-amber-800 transition-colors disabled:opacity-40"
                  :disabled="predicting"
                  @click="statsMenuOpen = false; handlePredictBatch()"
                >
                  <Loader2 :class="['w-4 h-4 text-amber-400', predicting ? 'animate-spin' : '']" />
                  <span>Batch Predict</span>
                </button>
              </div>
            </div>
          </Transition>
        </div>
      </div>

      <!-- Filter row -->
      <div data-tour="filter-bar" class="px-6 pb-3 flex items-center gap-2 flex-wrap">

        <!-- Primary: Day range tabs -->
        <div class="flex items-center gap-0.5 bg-muted/50 rounded-xl p-1">
          <button
            v-for="(range, i) in DAY_RANGES"
            :key="range.label"
            :class="[
              'px-3.5 py-1.5 rounded-lg text-sm font-semibold transition-all whitespace-nowrap',
              selectedDayIndex === i
                ? 'bg-[#111FA2] text-white shadow-sm'
                : 'text-muted-foreground hover:text-foreground hover:bg-background/80',
            ]"
            @click="selectedDayIndex = i"
          >
            {{ range.label }}
          </button>
        </div>

        <div class="w-px h-5 bg-border" />

        <!-- Primary: Status pills -->
        <div class="flex items-center gap-1">
          <button
            v-for="opt in STATUS_OPTIONS"
            :key="opt.value"
            :class="[
              'px-3.5 py-1.5 rounded-lg text-sm font-semibold transition-all border',
              status === opt.value
                ? statusActiveClass(opt.value)
                : 'border-transparent text-muted-foreground hover:text-foreground hover:bg-muted/60',
            ]"
            @click="status = opt.value"
          >
            {{ opt.label }}
          </button>
        </div>

        <!-- Active league badge -->
        <div
          v-if="activeLeagueName"
          class="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-[#5478FF]/10 border border-[#5478FF]/30 text-[#111FA2] text-xs font-semibold"
        >
          <span class="truncate max-w-[130px]">{{ activeLeagueName }}</span>
          <button
            class="p-0.5 rounded hover:bg-[#5478FF]/20 transition-colors shrink-0"
            @click="clearLeagueFilter"
          >
            <X class="w-3 h-3" />
          </button>
        </div>

        <!-- NT competition buttons — only visible when NT league is active -->
        <template v-if="isNTLeague">
          <button
            class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-violet-600 text-white hover:bg-violet-700 transition-colors disabled:opacity-50"
            :disabled="scrapingNTStats"
            @click="handleScrapeNTStats"
          >
            <BarChart2 :class="['w-3.5 h-3.5', scrapingNTStats ? 'animate-pulse' : '']" />
            Scrape Stats
          </button>
          <button
            class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-emerald-600 text-white hover:bg-emerald-700 transition-colors disabled:opacity-50"
            :disabled="scrapingPlayers"
            @click="handleScrapePlayers"
          >
            <Users :class="['w-3.5 h-3.5', scrapingPlayers ? 'animate-pulse' : '']" />
            Scrape Players
          </button>
        </template>

        <div class="flex-1" />

        <button
          v-if="canScrapeMatchWindow"
          class="flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-sm font-semibold bg-emerald-600 text-white hover:bg-emerald-700 transition-all disabled:opacity-50"
          :disabled="matchBatchScrapeRunning"
          :title="`Scrape semua match akan datang ${scrapeWindowLabel} (semua liga — filter liga & pencarian tidak diwarisi)`"
          @click="handleScrapeMatchWindow"
        >
          <Loader2 v-if="matchBatchScrapeRunning" class="w-3.5 h-3.5 animate-spin" />
          <Database v-else class="w-3.5 h-3.5" />
          <span v-if="matchBatchScrapeRunning">
            Scrape {{ matchBatchScrapeJob?.processed_items }}/{{ matchBatchScrapeJob?.total_items }}
          </span>
          <span v-else>Scrape match data {{ scrapeWindowLabel }}</span>
        </button>

        <!-- Secondary: Hour filter -->
        <div class="relative">
          <button
            :class="[
              'flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-sm font-semibold border transition-all',
              hourIsFiltered
                ? 'bg-[#FFDE42]/20 border-[#FFDE42]/50 text-[#111FA2]'
                : hourMenuOpen
                  ? 'bg-muted/60 border-border text-foreground'
                  : 'border-transparent text-muted-foreground hover:text-foreground hover:bg-muted/60',
            ]"
            @click="hourMenuOpen = !hourMenuOpen"
          >
            <CalendarClock class="w-3.5 h-3.5" />
            <span>{{ hourIsFiltered ? currentHour.label : 'Jam' }}</span>
            <ChevronDown :class="['w-3 h-3 transition-transform', hourMenuOpen ? 'rotate-180' : '']" />
          </button>

          <Transition
            enter-active-class="transition-all duration-150 origin-top-right"
            enter-from-class="opacity-0 scale-95"
            enter-to-class="opacity-100 scale-100"
            leave-active-class="transition-all duration-100 origin-top-right"
            leave-from-class="opacity-100 scale-100"
            leave-to-class="opacity-0 scale-95"
          >
            <div
              v-if="hourMenuOpen"
              class="absolute right-0 top-full mt-2 w-36 bg-card border border-border rounded-2xl shadow-xl z-50 py-1.5 overflow-hidden"
            >
              <button
                v-for="(opt, i) in HOUR_OPTIONS"
                :key="i"
                :class="[
                  'w-full text-left px-4 py-2 text-sm transition-colors',
                  selectedHourIndex === i
                    ? 'bg-[#FFDE42]/20 text-[#111FA2] font-semibold'
                    : 'text-muted-foreground hover:bg-muted/60 hover:text-foreground',
                ]"
                @click="selectedHourIndex = i; hourMenuOpen = false"
              >
                {{ opt.label }}
              </button>
            </div>
          </Transition>
        </div>
      </div>

      <!-- Status toast -->
      <Transition
        enter-active-class="transition-all duration-200"
        enter-from-class="opacity-0 max-h-0"
        enter-to-class="opacity-100 max-h-10"
        leave-active-class="transition-all duration-200"
        leave-from-class="opacity-100 max-h-10"
        leave-to-class="opacity-0 max-h-0"
      >
        <div v-if="scrapeMessage" class="overflow-hidden border-t border-[#5478FF]/20 bg-[#5478FF]/5 px-6 py-2">
          <p class="text-xs font-medium text-[#111FA2]">{{ scrapeMessage }}</p>
        </div>
      </Transition>
    </div>

    <!-- ── Content ─────────────────────────────────────────────────────────── -->
    <div class="flex-1 p-6">

      <!-- Summary strip -->
      <div v-if="!pending && summaryStats.total > 0" class="flex items-center gap-3 mb-5 flex-wrap">
        <div class="flex items-center gap-2 px-3 py-2 rounded-xl bg-card border border-border text-xs font-medium text-muted-foreground">
          <TrendingUp class="w-3.5 h-3.5 text-[#5478FF]" />
          <span class="tabular-nums font-bold text-foreground">{{ summaryStats.total }}</span>
          pertandingan
        </div>

        <div
          v-if="summaryStats.live > 0"
          class="flex items-center gap-2 px-3 py-2 rounded-xl bg-[#FFDE42]/15 border border-[#FFDE42]/40 text-xs font-medium text-[#111FA2]"
        >
          <span class="relative flex h-2 w-2">
            <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-[#111FA2] opacity-60" />
            <span class="relative inline-flex rounded-full h-2 w-2 bg-[#111FA2]" />
          </span>
          <span class="font-bold tabular-nums">{{ summaryStats.live }}</span> Live
        </div>

        <div class="flex items-center gap-2 px-3 py-2 rounded-xl bg-card border border-border text-xs font-medium text-muted-foreground">
          <CheckCircle2 class="w-3.5 h-3.5 text-[#53CBF3]" />
          <span class="tabular-nums font-bold text-foreground">{{ summaryStats.withPred }}</span>
          ada prediksi
        </div>

        <div
          v-if="summaryStats.valueBets > 0"
          class="flex items-center gap-2 px-3 py-2 rounded-xl bg-emerald-50 border border-emerald-200 text-xs font-medium text-emerald-800"
        >
          <Flame class="w-3.5 h-3.5 text-emerald-500" />
          <span class="tabular-nums font-bold">{{ summaryStats.valueBets }}</span>
          value bet
        </div>

        <!-- Team search result indicator -->
        <div
          v-if="teamSearch && filteredMatches.length !== summaryStats.total"
          class="flex items-center gap-2 px-3 py-2 rounded-xl bg-[#53CBF3]/10 border border-[#53CBF3]/30 text-xs font-medium text-[#0a5f80]"
        >
          <Search class="w-3.5 h-3.5" />
          <span class="tabular-nums font-bold">{{ filteredMatches.length }}</span>
          hasil "<span class="italic">{{ teamSearch }}</span>"
        </div>
      </div>

      <!-- Loading skeleton — 8 cards (2 rows of 4) -->
      <div v-if="pending" class="space-y-6">
        <!-- Skeleton date header -->
        <div>
          <div class="flex items-center gap-3 mb-3">
            <div class="h-3.5 w-20 rounded-full bg-muted animate-pulse" />
            <div class="h-2.5 w-24 rounded-full bg-muted/60 animate-pulse" />
            <div class="flex-1 h-px bg-border" />
          </div>
          <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
            <div
              v-for="i in 8"
              :key="i"
              class="bg-card rounded-2xl border border-border border-l-[3px] border-l-muted p-4 space-y-3 animate-pulse"
            >
              <div class="flex items-center justify-between">
                <div class="space-y-1.5">
                  <div class="h-2.5 w-24 rounded-full bg-muted" />
                  <div class="h-2 w-16 rounded-full bg-muted/60" />
                </div>
                <div class="h-5 w-16 rounded-md bg-muted" />
              </div>
              <div class="flex items-center justify-between gap-2 py-0.5">
                <div class="h-3.5 w-20 rounded-full bg-muted" />
                <div class="h-4 w-8 rounded bg-muted" />
                <div class="h-3.5 w-20 rounded-full bg-muted" />
              </div>
              <div class="h-7 w-full rounded-lg bg-muted/60" />
              <div class="border-t border-border pt-3 flex gap-1.5">
                <div class="h-5 w-12 rounded-lg bg-muted" />
                <div class="h-5 w-10 rounded-lg bg-muted" />
                <div class="h-5 w-14 rounded-lg bg-muted" />
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Empty state -->
      <div
        v-else-if="filteredMatches.length === 0"
        class="flex flex-col items-center justify-center py-32 gap-5"
      >
        <div class="w-20 h-20 rounded-3xl bg-[#FFDE42]/20 border border-[#FFDE42]/40 flex items-center justify-center">
          <span class="text-3xl">⚽</span>
        </div>
        <div class="text-center">
          <p class="font-semibold text-foreground">Tidak ada pertandingan</p>
          <p class="text-sm text-muted-foreground mt-1">Coba ubah filter atau refresh data ESPN</p>
        </div>
        <button
          class="flex items-center gap-2 h-10 px-5 rounded-xl text-sm font-semibold bg-[#111FA2] text-white hover:bg-[#0d1880] transition-all shadow-sm disabled:opacity-50"
          :disabled="scraping"
          @click="handleRefreshEspn"
        >
          <RefreshCw :class="['w-4 h-4', scraping ? 'animate-spin' : '']" />
          Refresh ESPN
        </button>
      </div>

      <!-- Match grid grouped by date -->
      <div v-else class="space-y-6">
        <div v-for="group in groupedMatches" :key="group.label">
          <div class="flex items-center gap-3 mb-3">
            <span class="text-sm font-bold text-foreground">{{ group.label }}</span>
            <span class="text-xs text-muted-foreground/60 font-medium">{{ group.matches.length }} pertandingan</span>
            <div class="flex-1 h-px bg-border" />
          </div>
          <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
            <div
              v-for="(match, mIdx) in group.matches"
              :key="match.id"
              :data-tour="mIdx === 0 && group === groupedMatches[0] ? 'match-card' : undefined"
            >
              <MatchCard :match="match" />
            </div>
          </div>
        </div>
      </div>

      <!-- Pagination -->
      <div v-if="!pending && filteredMatches.length > PAGE_SIZE" class="mt-10 flex justify-center">
        <AppPagination
          :page="page"
          :total-pages="totalPages"
          @update:page="page = $event"
        />
      </div>
    </div>
  </div>
</template>
