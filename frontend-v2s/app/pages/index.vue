<script setup lang="ts">
import {
  RefreshCw,
  Search,
  X,
  ChevronDown,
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
  Users,
  BarChart2,
  Cloud,
} from 'lucide-vue-next'
import type { MatchParams } from '~/composables/useMatches'
import { useFlatLeagues, useLeaguesByTier } from '~/composables/useLeagues'

// ─── Constants ───────────────────────────────────────────────────────────────

const PAGE_SIZE = 16

const DAY_RANGES = [
  { label: '3 Hari Lalu', daysAhead: 1, daysFrom: -3 },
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

// ─── Route + State ───────────────────────────────────────────────────────────

const route  = useRoute()
const config = useRuntimeConfig()

const leagueFromQuery = computed(() => {
  const q = route.query.league
  return typeof q === 'string' ? q : undefined
})

const flatLeagues = useFlatLeagues()
const { tierGroups, refresh: refreshLeagues } = useLeaguesByTier()
const {
  data: tierACoverage,
  pending: tierACoveragePending,
  error: tierACoverageError,
  refresh: refreshTierACoverage,
} = useTierACoverage()
const tierAStatsLeagues = computed(() => tierACoverage.value?.leagues ?? [])
const {
  job: tierAStatsJob,
  active: scrapingTierAStats,
  queueing: queueingTierAStats,
  error: tierAStatsJobError,
  retryLeagueKeys: tierARetryLeagueKeys,
  queueAll: queueAllTierAStats,
  cancel: cancelTierAStats,
  retryFailed: retryFailedTierAStats,
} = useTierAScrapeJob()
const activeLeagueName = computed(() => {
  if (!leagueFromQuery.value) return null
  return flatLeagues.value.find(l => l.id === leagueFromQuery.value)?.name ?? leagueFromQuery.value
})

// NT competitions — show Scrape xG/xA button when one of these is active
const NT_SLUGS = new Set([
  'fifa.world', 'fifa.worldq.uefa', 'fifa.worldq.conmebol', 'fifa.worldq.concacaf',
  'fifa.worldq.afc', 'fifa.worldq.caf', 'uefa.nations', 'concacaf.nations.league',
  'fifa.friendly', 'conmebol.america', 'uefa.euro', 'caf.nations', 'afc.asian.cup',
])
const isNTLeague = computed(() => !!leagueFromQuery.value && NT_SLUGS.has(leagueFromQuery.value))

// Filter state
const selectedDayIndex  = ref(5) // default "7 Hari"
const status            = ref<string>('scheduled')
const teamSearch        = ref('')
const searchOpen        = ref(false)
const hourMenuOpen      = ref(false)
const selectedHourIndex = ref(0)
const page              = ref(1)

// Derived filter values
const currentDayRange = computed(() => DAY_RANGES[selectedDayIndex.value] ?? DAY_RANGES[5]!)
const currentHour     = computed(() => HOUR_OPTIONS[selectedHourIndex.value] ?? HOUR_OPTIONS[0]!)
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
    groups[seen.get(day)!]!.matches.push(match)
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
    await $fetch('/scrape/espn/all?tiers=A,B', { baseURL: config.public.apiBase, method: 'POST' })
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

const tierAStatsDone = computed(() => tierAStatsJob.value?.processed_items ?? 0)
const tierAStatsFailed = computed(() => tierAStatsJob.value?.failed_count ?? 0)
const tierAStatsFailures = computed(() => (
  tierAStatsJob.value?.result_json?.items
    ?.filter(item => item.status === 'FAILED')
    .map(item => ({
      league: tierAStatsLeagues.value.find(league => league.league_key === item.league_key)?.name ?? item.league_key,
      code: item.code ?? 'FAILED',
      message: item.message ?? 'Scrape gagal',
    })) ?? []
))
const tierAStatsTotal = computed(() => (
  tierAStatsJob.value?.total_items ?? tierAStatsLeagues.value.length
))
const tierAStatsProgressPct = computed(() => tierAStatsJob.value?.progress_percent ?? 0)
const tierAStatsCurrent = computed(() => {
  if (!scrapingTierAStats.value) return null
  const leagueKey = tierAStatsJob.value?.payload_json?.league_keys?.[tierAStatsDone.value]
  return tierAStatsLeagues.value.find(league => league.league_key === leagueKey)?.name ?? leagueKey ?? null
})

async function handleScrapeTierAStats() {
  if (
    scrapingTierAStats.value
    || queueingTierAStats.value
    || tierACoveragePending.value
    || tierACoverageError.value
    || tierAStatsTotal.value === 0
  ) return
  statsMenuOpen.value = false
  scrapeMessage.value = `Membuat background job WhoScored untuk ${tierAStatsLeagues.value.length} liga...`
  try {
    const queued = await queueAllTierAStats()
    scrapeMessage.value = queued?.deduplicated
      ? `Job Tier A #${queued.id} sudah aktif; monitoring dilanjutkan.`
      : `Job Tier A #${queued?.id} berhasil diantrekan.`
  } catch {
    scrapeMessage.value = tierAStatsJobError.value ?? 'Gagal membuat job Tier A'
  }
  scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 5000)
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

// ─── Refresh xG semua liga Tier B/C ─────────────────────────────────────────────

const refreshingXgAll = ref(false)

async function handleRefreshXgAll() {
  if (refreshingXgAll.value) return
  refreshingXgAll.value = true
  statsMenuOpen.value = false

  scrapeMessage.value = 'Refresh xG semua liga Tier B (Sofascore + TSDL) dimulai...'
  try {
    const res = await $fetch<{ message: string; league_count?: number }>(
      '/scrape/xg-all?tiers=B',
      { baseURL: config.public.apiBase, method: 'POST' }
    )
    scrapeMessage.value = res.message
  } catch (err: any) {
    const status = err?.response?.status
    if (status === 409) {
      scrapeMessage.value = 'Refresh xG lain masih berjalan; tunggu selesai'
    } else if (status === 404) {
      scrapeMessage.value = 'Tidak ada liga Tier B/C untuk refresh xG'
    } else {
      scrapeMessage.value = 'Gagal memulai refresh xG semua liga'
    }
  } finally {
    refreshingXgAll.value = false
    scrapeTimer = setTimeout(() => { scrapeMessage.value = null }, 5000)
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
  if (val === 'scheduled') return 'bg-brand-blue text-white border-brand-blue font-semibold'
  if (val === 'finished')  return 'bg-primary text-white border-primary font-semibold'
  return 'bg-brand-cyan text-info-foreground border-brand-cyan font-semibold'
}

// Active filter count (for indicator dot on Tools button)
const activeFilterCount = computed(() => {
  let n = 0
  if (hourIsFiltered.value) n++
  return n
})
</script>

<template>
  <div class="flex min-h-screen w-full min-w-0 max-w-full flex-col overflow-x-hidden">

    <!-- ── Sticky Toolbar ─────────────────────────────────────────────────── -->
    <div class="sticky top-0 z-30 border-b border-border bg-card/95 shadow-[0_1px_0_hsl(var(--border))] backdrop-blur-xl">

      <!-- Top row: title + actions -->
      <div class="flex flex-wrap items-center gap-3 px-4 pb-3 pt-5 sm:px-6">
        <!-- Title -->
        <div class="w-full min-w-0 sm:flex-1">
          <p class="ui-label mb-1 text-primary">Match workspace</p>
          <h1 class="text-2xl font-extrabold leading-none tracking-[-0.04em] text-foreground">Dashboard</h1>
          <p class="mt-1 text-xs text-muted-foreground">
            {{ activeLeagueName ?? 'Pertandingan mendatang & hasil terkini' }}
          </p>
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
              class="h-9 rounded-l-xl border border-r-0 border-border bg-background text-sm px-3 text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-brand-cyan w-44"
              autofocus
            />
          </Transition>
          <button
            :class="[
              'h-9 px-3 border border-border transition-colors',
              searchOpen
                ? 'rounded-r-xl bg-brand-cyan/20 text-info-foreground border-brand-cyan'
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
              class="absolute -top-1 -right-1 w-4 h-4 rounded-full bg-brand-blue text-white text-[9px] font-bold flex items-center justify-center"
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
                  <RefreshCw :class="['w-4 h-4 text-brand-blue', scraping ? 'animate-spin' : '']" />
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
                  :disabled="scrapingTierAStats || queueingTierAStats || tierACoveragePending || !!tierACoverageError || tierAStatsTotal === 0"
                  @click="handleScrapeTierAStats"
                >
                  <TrendingUp :class="['w-3.5 h-3.5 text-emerald-500', scrapingTierAStats || queueingTierAStats || tierACoveragePending ? 'animate-pulse' : '']" />
                  Tier A (WhoScored)
                  <Loader2 v-if="scrapingTierAStats || queueingTierAStats || tierACoveragePending" class="w-3.5 h-3.5 animate-spin ml-auto" />
                </button>
                <p v-if="tierACoverageError" class="px-3 pb-2 text-[10px] font-medium text-red-600">
                  Registry Tier A gagal dimuat; bulk scrape dinonaktifkan.
                </p>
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
                  <ul
                    v-if="tierAStatsFailures.length"
                    class="mt-2 space-y-1 text-[10px] text-rose-700"
                    data-testid="tier-a-scrape-failures"
                  >
                    <li v-for="failure in tierAStatsFailures" :key="`${failure.league}:${failure.code}`">
                      <strong>{{ failure.league }}</strong> · {{ failure.code }} — {{ failure.message }}
                    </li>
                  </ul>
                  <div class="mt-2 flex gap-2">
                    <button
                      v-if="scrapingTierAStats"
                      class="rounded-lg border border-rose-200 px-2 py-1 text-[10px] font-semibold text-rose-700 hover:bg-rose-50"
                      @click="cancelTierAStats"
                    >
                      Batalkan job
                    </button>
                    <button
                      v-else-if="tierARetryLeagueKeys.length"
                      class="rounded-lg border border-amber-200 px-2 py-1 text-[10px] font-semibold text-amber-700 hover:bg-amber-50"
                      @click="retryFailedTierAStats"
                    >
                      Retry {{ tierARetryLeagueKeys.length }} liga
                    </button>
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
                <button
                  class="w-full flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold text-sky-800 hover:bg-sky-50 transition-colors disabled:opacity-40"
                  :disabled="refreshingXgAll || scrapingTierB"
                  @click="handleRefreshXgAll"
                >
                  <RefreshCw :class="['w-3.5 h-3.5 text-sky-500', refreshingXgAll ? 'animate-spin' : '']" />
                  Refresh xG Tier B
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
      <div data-tour="filter-bar" class="flex min-w-0 flex-wrap items-center gap-2 overflow-visible px-4 pb-3 sm:px-6">

        <!-- Primary: Day range tabs -->
        <div class="flex w-full max-w-full items-center gap-0.5 overflow-x-auto rounded-xl bg-muted/60 p-1 sm:w-auto">
          <button
            v-for="(range, i) in DAY_RANGES"
            :key="range.label"
            :class="[
              'whitespace-nowrap rounded-lg px-3 py-1.5 text-xs font-semibold transition-all sm:px-3.5 sm:text-sm',
              selectedDayIndex === i
                ? 'bg-primary text-white shadow-sm'
                : 'text-muted-foreground hover:text-foreground hover:bg-background/80',
            ]"
            @click="selectedDayIndex = i"
          >
            {{ range.label }}
          </button>
        </div>

        <div class="hidden h-5 w-px shrink-0 bg-border sm:block" />

        <!-- Primary: Status pills -->
        <div class="flex w-full shrink-0 items-center gap-1 overflow-x-auto sm:w-auto">
          <button
            v-for="opt in STATUS_OPTIONS"
            :key="opt.value"
            :class="[
              'rounded-lg border px-3 py-1.5 text-xs font-semibold transition-all sm:px-3.5 sm:text-sm',
              status === opt.value
                ? statusActiveClass(opt.value)
                : 'border-transparent text-muted-foreground hover:text-foreground hover:bg-muted/60',
            ]"
            @click="status = opt.value"
          >
            {{ opt.label }}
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

        <LeagueFilter />

        <div class="hidden flex-1 sm:block" />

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
                ? 'bg-brand-yellow/20 border-brand-yellow/50 text-brand-ink'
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
                    ? 'bg-brand-yellow/20 text-brand-ink font-semibold'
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
        <div v-if="scrapeMessage" class="overflow-hidden border-t border-primary/15 bg-primary/5 px-4 py-2.5 sm:px-6">
          <p class="text-xs font-semibold text-primary">{{ scrapeMessage }}</p>
        </div>
      </Transition>
    </div>

    <!-- ── Content ─────────────────────────────────────────────────────────── -->
    <div class="flex-1 p-4 sm:p-6">

      <!-- Summary strip -->
      <div v-if="!pending && summaryStats.total > 0" class="mb-5 flex flex-wrap items-center gap-2 rounded-2xl border border-border bg-card p-2 shadow-surface">
        <div class="flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium text-muted-foreground">
          <TrendingUp class="w-3.5 h-3.5 text-brand-blue" />
          <span class="tabular-nums font-bold text-foreground">{{ summaryStats.total }}</span>
          pertandingan
        </div>

        <div
          v-if="summaryStats.live > 0"
          class="flex items-center gap-2 rounded-xl border border-brand-yellow/40 bg-brand-yellow/15 px-3 py-2 text-xs font-medium text-brand-ink"
        >
          <span class="relative flex h-2 w-2">
            <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-primary opacity-60" />
            <span class="relative inline-flex rounded-full h-2 w-2 bg-primary" />
          </span>
          <span class="font-bold tabular-nums">{{ summaryStats.live }}</span> Live
        </div>

        <div class="flex items-center gap-2 rounded-xl px-3 py-2 text-xs font-medium text-muted-foreground">
          <CheckCircle2 class="w-3.5 h-3.5 text-brand-cyan" />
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
          class="flex items-center gap-2 px-3 py-2 rounded-xl bg-brand-cyan/10 border border-brand-cyan/30 text-xs font-medium text-info-foreground"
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
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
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
      <EmptyState
        v-else-if="filteredMatches.length === 0"
        title="Tidak ada pertandingan"
        description="Coba ubah rentang waktu, status, atau liga. Anda juga dapat menyegarkan fixture dari ESPN."
      >
        <template #icon><Activity class="size-7" /></template>
        <template #action>
          <button
            class="flex h-10 items-center gap-2 rounded-xl bg-primary px-5 text-sm font-bold text-white shadow-sm transition-colors hover:bg-brand-ink disabled:opacity-50"
            :disabled="scraping"
            @click="handleRefreshEspn"
          >
            <RefreshCw :class="['size-4', scraping ? 'animate-spin' : '']" />
            Refresh ESPN
          </button>
        </template>
      </EmptyState>

      <!-- Match grid grouped by date -->
      <div v-else class="space-y-6">
        <div v-for="group in groupedMatches" :key="group.label">
          <div class="flex items-center gap-3 mb-3">
            <span class="text-sm font-bold text-foreground">{{ group.label }}</span>
            <span class="text-xs text-muted-foreground/60 font-medium">{{ group.matches.length }} pertandingan</span>
            <div class="flex-1 h-px bg-border" />
          </div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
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
