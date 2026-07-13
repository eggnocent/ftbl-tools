<script setup lang="ts">
import {
  Trophy,
  RefreshCw,
  Loader2,
  Calendar,
  Globe,
  Database,
  Users,
  BarChart2,
} from 'lucide-vue-next'
import type { Match } from '~/composables/useMatches'

// ─── Countdown ───────────────────────────────────────────────────────────────

const WC_START = new Date('2026-06-11T00:00:00')

function getCountdown() {
  const now  = new Date()
  const diff = WC_START.getTime() - now.getTime()
  if (diff <= 0) return null
  const days    = Math.floor(diff / (1000 * 60 * 60 * 24))
  const hours   = Math.floor((diff % (1000 * 60 * 60 * 24)) / (1000 * 60 * 60))
  const minutes = Math.floor((diff % (1000 * 60 * 60)) / (1000 * 60))
  const seconds = Math.floor((diff % (1000 * 60)) / 1000)
  return { days, hours, minutes, seconds }
}

const countdown = ref(getCountdown())
let countdownTimer: ReturnType<typeof setInterval> | null = null

onMounted(() => {
  countdownTimer = setInterval(() => {
    countdown.value = getCountdown()
  }, 1000)
})

onUnmounted(() => {
  if (countdownTimer) clearInterval(countdownTimer)
})

// ─── Matches ─────────────────────────────────────────────────────────────────

const config     = useRuntimeConfig()
const cartStore  = useCartStore()

const STATUS_OPTIONS = [
  { label: 'Akan Datang', value: 'scheduled' },
  { label: 'Selesai',     value: 'finished' },
  { label: 'Semua',       value: '' },
] as const

const status      = ref<string>('scheduled')
const daysAhead   = ref(120)
const loading     = ref(false)
const matches     = ref<Match[]>([])

async function fetchMatches() {
  loading.value = true
  try {
    matches.value = await $fetch<Match[]>('/matches', {
      baseURL: config.public.apiBase,
      query: {
        league:     'FIFA World Cup',
        status:     status.value || undefined,
        days_ahead: daysAhead.value,
        days_from:  0,
      },
    })
  } catch {
    matches.value = []
  } finally {
    loading.value = false
  }
}

await fetchMatches()
watch(status, fetchMatches)

// ─── Scrape fixtures ──────────────────────────────────────────────────────────

const scraping     = ref(false)
const scrapeMsg    = ref<string | null>(null)
let scrapeTimer: ReturnType<typeof setTimeout> | null = null

async function handleScrapeFixtures() {
  if (scraping.value) return
  scraping.value = true
  scrapeMsg.value = 'Scraping ESPN...'
  try {
    await $fetch('/scrape/nt/fixtures', {
      baseURL: config.public.apiBase,
      method:  'POST',
      query:   { competition: 'FIFA World Cup', days_ahead: 120 },
    })
    scrapeMsg.value = 'Selesai! Refresh dalam 3 detik...'
    scrapeTimer = setTimeout(async () => {
      await fetchMatches()
      scrapeMsg.value = null
      scraping.value  = false
    }, 3000)
  } catch {
    scrapeMsg.value = 'Gagal scrape fixtures'
    scraping.value  = false
    scrapeTimer = setTimeout(() => { scrapeMsg.value = null }, 4000)
  }
}

// ─── Scrape player stats ──────────────────────────────────────────────────────

const scrapingPlayers = ref(false)

async function handleScrapePlayers() {
  if (scrapingPlayers.value) return
  scrapingPlayers.value = true
  scrapeMsg.value = 'Scraping xG/xA pemain (WhoScored)...'
  try {
    const res = await $fetch<{ message: string; teams: number }>('/scrape/players/league', {
      baseURL: config.public.apiBase,
      method:  'POST',
      query:   { league: 'FIFA World Cup' },
    })
    scrapeMsg.value = `${res.message}`
  } catch {
    scrapeMsg.value = 'Gagal scrape player stats'
  } finally {
    scrapingPlayers.value = false
    scrapeTimer = setTimeout(() => { scrapeMsg.value = null }, 6000)
  }
}

// ─── Scrape WhoScored team stats (WC 2026) ────────────────────────────────────

const scrapingWhoScored = ref(false)

async function handleScrapeWhoScored() {
  if (scrapingWhoScored.value) return
  scrapingWhoScored.value = true
  scrapeMsg.value = 'Scraping WhoScored team stats (background)...'
  try {
    const res = await $fetch<{ message: string }>('/scrape/whoscored/wc2026', {
      baseURL: config.public.apiBase,
      method:  'POST',
    })
    scrapeMsg.value = res.message
  } catch {
    scrapeMsg.value = 'Gagal scrape WhoScored stats'
  } finally {
    scrapingWhoScored.value = false
    scrapeTimer = setTimeout(() => { scrapeMsg.value = null }, 6000)
  }
}

// ─── Scrape stats ─────────────────────────────────────────────────────────────

const scrapingStats = ref(false)

async function handleScrapeStats() {
  if (scrapingStats.value) return
  scrapingStats.value = true
  scrapeMsg.value = 'Scraping statistik tim...'
  try {
    await $fetch('/scrape/nt/stats', {
      baseURL: config.public.apiBase,
      method:  'POST',
      query:   { competition: 'FIFA World Cup' },
    })
    scrapeMsg.value = 'Statistik tim berhasil di-queue'
  } catch {
    scrapeMsg.value = 'Gagal scrape statistik'
  } finally {
    scrapingStats.value = false
    scrapeTimer = setTimeout(() => { scrapeMsg.value = null }, 4000)
  }
}

// ─── Group by date ────────────────────────────────────────────────────────────

const DAYS_ID = ['Minggu', 'Senin', 'Selasa', 'Rabu', 'Kamis', 'Jumat', 'Sabtu']
const MONTHS_ID = ['Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Ags', 'Sep', 'Okt', 'Nov', 'Des']

function formatGroupLabel(dateStr: string): string {
  const d   = new Date(dateStr)
  const now = new Date()
  const todayStart    = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const tomorrowStart = new Date(todayStart.getTime() + 86400000)
  const matchDay = new Date(d.getFullYear(), d.getMonth(), d.getDate())
  if (matchDay.getTime() === todayStart.getTime())    return 'Hari ini'
  if (matchDay.getTime() === tomorrowStart.getTime()) return 'Besok'
  return `${DAYS_ID[d.getDay()]}, ${d.getDate()} ${MONTHS_ID[d.getMonth()]} ${d.getFullYear()}`
}

const groupedMatches = computed(() => {
  const groups: { label: string; matches: Match[] }[] = []
  const seen = new Map<string, number>()
  for (const m of matches.value) {
    const day = m.match_date.slice(0, 10)
    if (!seen.has(day)) {
      seen.set(day, groups.length)
      groups.push({ label: formatGroupLabel(m.match_date), matches: [] })
    }
    groups[seen.get(day)!].matches.push(m)
  }
  return groups
})

const router = useRouter()
</script>

<template>
  <div class="min-h-screen bg-background">

    <!-- Header -->
    <div class="bg-gradient-to-br from-[#111FA2] via-[#1a2ecc] to-[#0a5f80] text-white">
      <div class="max-w-5xl mx-auto px-6 py-10">
        <div class="flex items-start justify-between gap-4 flex-wrap">
          <div>
            <div class="flex items-center gap-3 mb-2">
              <Trophy class="w-7 h-7 text-[#FFDE42]" />
              <h1 class="text-2xl font-bold tracking-tight">FIFA World Cup 2026</h1>
            </div>
            <p class="text-white/60 text-sm flex items-center gap-2">
              <Globe class="w-4 h-4" />
              USA · Canada · Mexico &mdash; 11 Juni – 19 Juli 2026
            </p>
          </div>

          <!-- Countdown -->
          <div v-if="countdown" class="flex items-center gap-1 text-center">
            <div v-for="(unit, key) in { Hari: countdown.days, Jam: countdown.hours, Menit: countdown.minutes, Detik: countdown.seconds }" :key="key"
              class="flex flex-col items-center bg-white/10 backdrop-blur rounded-xl px-3 py-2 min-w-[52px]"
            >
              <span class="text-xl font-bold leading-none tabular-nums">{{ String(unit).padStart(2, '0') }}</span>
              <span class="text-[10px] text-white/50 mt-0.5">{{ key }}</span>
            </div>
          </div>
          <div v-else class="text-[#FFDE42] font-bold text-lg flex items-center gap-2">
            <Trophy class="w-5 h-5" /> Turnamen Sedang Berlangsung!
          </div>
        </div>
      </div>
    </div>

    <!-- Content -->
    <div class="max-w-5xl mx-auto px-6 py-6 space-y-4">

      <!-- Toolbar -->
      <div class="flex items-center gap-3 flex-wrap">
        <!-- Status filter -->
        <div class="flex items-center gap-1 bg-muted/50 rounded-xl p-1">
          <button
            v-for="opt in STATUS_OPTIONS"
            :key="opt.value"
            :class="[
              'px-3.5 py-1.5 rounded-lg text-sm font-semibold transition-all',
              status === opt.value
                ? 'bg-[#111FA2] text-white shadow-sm'
                : 'text-muted-foreground hover:text-foreground hover:bg-background/80',
            ]"
            @click="status = opt.value"
          >
            {{ opt.label }}
          </button>
        </div>

        <div class="flex-1" />

        <!-- Scrape message -->
        <Transition enter-active-class="transition-opacity duration-200" enter-from-class="opacity-0" leave-active-class="transition-opacity duration-200" leave-to-class="opacity-0">
          <span v-if="scrapeMsg" class="text-xs text-[#0a5f80] font-medium">{{ scrapeMsg }}</span>
        </Transition>

        <!-- Scrape Player Stats button -->
        <button
          class="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-semibold bg-emerald-600 text-white hover:bg-emerald-700 transition-colors disabled:opacity-50"
          :disabled="scrapingPlayers || scraping || scrapingStats"
          @click="handleScrapePlayers"
        >
          <Users :class="['w-4 h-4', scrapingPlayers ? 'animate-pulse' : '']" />
          Scrape xG/xA
        </button>

        <!-- Scrape Stats button (Sofascore NT) -->
        <button
          class="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-semibold bg-violet-600 text-white hover:bg-violet-700 transition-colors disabled:opacity-50"
          :disabled="scrapingStats || scraping || scrapingPlayers || scrapingWhoScored"
          @click="handleScrapeStats"
        >
          <Database :class="['w-4 h-4', scrapingStats ? 'animate-pulse' : '']" />
          Scrape Stats
        </button>

        <!-- Scrape WhoScored Team Stats button -->
        <button
          class="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-semibold bg-orange-600 text-white hover:bg-orange-700 transition-colors disabled:opacity-50"
          :disabled="scrapingWhoScored || scraping || scrapingStats"
          @click="handleScrapeWhoScored"
        >
          <BarChart2 :class="['w-4 h-4', scrapingWhoScored ? 'animate-pulse' : '']" />
          WhoScored Stats
        </button>

        <!-- Scrape Fixtures button -->
        <button
          class="flex items-center gap-2 px-4 py-2 rounded-xl text-sm font-semibold bg-[#111FA2] text-white hover:bg-[#1a2ecc] transition-colors disabled:opacity-50"
          :disabled="scraping || scrapingStats || scrapingWhoScored"
          @click="handleScrapeFixtures"
        >
          <RefreshCw :class="['w-4 h-4', scraping ? 'animate-spin' : '']" />
          Scrape Fixtures
        </button>
      </div>

      <!-- Loading -->
      <div v-if="loading" class="flex items-center justify-center py-16 gap-3 text-muted-foreground">
        <Loader2 class="w-5 h-5 animate-spin" />
        <span class="text-sm">Memuat fixtures...</span>
      </div>

      <!-- Empty state -->
      <div v-else-if="!matches.length" class="flex flex-col items-center justify-center py-20 gap-4 text-center">
        <Trophy class="w-12 h-12 text-muted-foreground/30" />
        <div>
          <p class="text-sm font-semibold text-muted-foreground">Belum ada fixture World Cup</p>
          <p class="text-xs text-muted-foreground/60 mt-1">Klik "Scrape Fixtures" untuk mengambil jadwal dari ESPN</p>
        </div>
      </div>

      <!-- Match groups -->
      <div v-else class="space-y-6">
        <div v-for="group in groupedMatches" :key="group.label">

          <!-- Date header -->
          <div class="flex items-center gap-3 mb-3">
            <Calendar class="w-4 h-4 text-muted-foreground/40" />
            <span class="text-xs font-bold uppercase tracking-wider text-muted-foreground/60">{{ group.label }}</span>
            <div class="flex-1 h-px bg-border" />
          </div>

          <!-- Matches grid -->
          <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            <MatchCard
              v-for="match in group.matches"
              :key="match.id"
              :match="match"
            />
          </div>
        </div>
      </div>

    </div>
  </div>
</template>
