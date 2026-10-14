<script setup lang="ts">
import { ArrowUpRight, RefreshCw, Trophy } from 'lucide-vue-next'
import { useLeagues } from '~/composables/useLeagues'

const config = useRuntimeConfig()

interface StandingRow {
  league: string
  season?: string | null
  position: number
  team_name: string
  group_name?: string | null
  played: number
  wins: number
  draws: number
  losses: number
  goals_for: number
  goals_against: number
  goal_difference: number
  points: number
}

// Group standings by group_name (null → single group)
const groupedStandings = computed(() => {
  if (!standings.value.length) return []
  const hasGroups = standings.value.some(r => r.group_name)
  if (!hasGroups) return [{ name: null, rows: standings.value }]
  const map = new Map<string, StandingRow[]>()
  for (const row of standings.value) {
    const key = row.group_name ?? 'Lainnya'
    if (!map.has(key)) map.set(key, [])
    map.get(key)!.push(row)
  }
  return [...map.entries()].map(([name, rows]) => ({ name, rows }))
})

// ─── Leagues data ─────────────────────────────────────────────────────────────
const { data: continents, pending: leaguesPending } = await useLeagues()

const selectedContinent = ref<string>('')
const selectedCountry   = ref<string>('')
const selectedLeague    = ref<string>('')

// Countries untuk continent yang dipilih
const countries = computed(() => {
  if (!selectedContinent.value) return []
  return continents.value?.find(c => c.continent === selectedContinent.value)?.countries ?? []
})

// Competitions untuk country yang dipilih
const competitions = computed(() => {
  if (!selectedCountry.value) return []
  return countries.value.find(c => c.country === selectedCountry.value)?.competitions ?? []
})

// Auto-select saat data load
watch(continents, (data) => {
  if (!data?.length || selectedContinent.value) return
  selectedContinent.value = data[0]!.continent
  const firstCountry = data[0]!.countries[0]
  if (firstCountry) {
    selectedCountry.value = firstCountry.country
    if (firstCountry.competitions.length) {
      selectedLeague.value = firstCountry.competitions[0]!.id
    }
  }
}, { immediate: true })

// Reset country + league saat continent berubah
watch(selectedContinent, (cont) => {
  const group = continents.value?.find(c => c.continent === cont)
  const firstCountry = group?.countries[0]
  selectedCountry.value = firstCountry?.country ?? ''
  selectedLeague.value  = firstCountry?.competitions[0]?.id ?? ''
})

// Reset league saat country berubah
watch(selectedCountry, (country) => {
  const group = countries.value.find(c => c.country === country)
  selectedLeague.value = group?.competitions[0]?.id ?? ''
})

// ─── Helpers (harus di-define sebelum fetchStandings) ────────────────────────
const selectedLeagueName = computed(
  () => competitions.value.find(c => c.id === selectedLeague.value)?.name ?? '',
)

// ─── Standings data ───────────────────────────────────────────────────────────
const standings       = ref<StandingRow[]>([])
const standingsPending = ref(false)
const standingsError  = ref<string | null>(null)
const selectedSeason = computed(() => standings.value[0]?.season ?? null)

async function fetchStandings() {
  if (!selectedLeague.value || !selectedLeagueName.value) return
  standingsPending.value = true
  standingsError.value   = null
  try {
    const data = await $fetch<StandingRow[]>('/standings', {
      baseURL: config.public.apiBase,
      query:   { league: selectedLeagueName.value },
    })
    standings.value = data ?? []
  } catch (e: unknown) {
    standingsError.value = (e as { data?: { detail?: string } })?.data?.detail ?? 'Gagal memuat klasemen'
    standings.value = []
  } finally {
    standingsPending.value = false
  }
}

watch(selectedLeague, fetchStandings, { immediate: true })

// ─── Refresh satu liga ────────────────────────────────────────────────────────
const refreshing = ref(false)
const countdown  = ref(0)
let countdownTimer: ReturnType<typeof setInterval> | null = null

async function refreshStandings() {
  if (!selectedLeague.value || refreshing.value) return
  refreshing.value = true
  try {
    await $fetch('/scrape/espn/standings', {
      baseURL: config.public.apiBase,
      method:  'POST',
      query:   { league: selectedLeagueName.value },
    })
  } catch (_) { /* ignore */ }
  countdown.value = 60
  countdownTimer = setInterval(() => {
    countdown.value--
    if (countdown.value <= 0) {
      clearInterval(countdownTimer!)
      countdownTimer = null
      refreshing.value = false
      fetchStandings()
    }
  }, 1000)
}

// ─── Scrape semua liga ────────────────────────────────────────────────────────
const scrapingAll    = ref(false)
const scrapeAllMsg   = ref<string | null>(null)

async function scrapeAllStandings() {
  if (scrapingAll.value) return
  scrapingAll.value  = true
  scrapeAllMsg.value = null
  try {
    const res = await $fetch<{ message: string; leagues: string[] }>(
      '/scrape/espn/standings/all',
      { baseURL: config.public.apiBase, method: 'POST' },
    )
    scrapeAllMsg.value = `${res.message} — refresh liga ini setelah selesai`
  } catch (e: unknown) {
    scrapeAllMsg.value = 'Gagal memulai scrape'
  } finally {
    scrapingAll.value = false
  }
}

onUnmounted(() => { if (countdownTimer) clearInterval(countdownTimer) })

function rowBorderClass(pos: number, total: number): string {
  if (pos <= 4)           return 'border-l-2 border-brand-cyan'
  if (pos === 5)          return 'border-l-2 border-amber-400'
  if (pos > total - 3)   return 'border-l-2 border-red-400'
  return 'border-l-2 border-transparent'
}

function gdClass(gd: number): string {
  if (gd > 0) return 'text-green-500'
  if (gd < 0) return 'text-red-400'
  return 'text-muted-foreground'
}
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader eyebrow="Analysis" title="Klasemen" subtitle="Posisi, form, dan performa tim per kompetisi" />

    <div class="space-y-5 p-4 sm:p-6 lg:p-8">

      <!-- Skeleton saat leagues loading -->
      <div v-if="leaguesPending" class="space-y-3">
        <Skeleton class="h-4 w-24" />
        <div class="flex flex-wrap gap-2">
          <Skeleton v-for="i in 5" :key="i" class="h-8 w-24 rounded-full" />
        </div>
      </div>

      <!-- Continent selector -->
      <div v-else-if="continents?.length" class="space-y-5">
        <div class="space-y-2">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Benua</p>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="cont in continents"
              :key="cont.continent"
              :class="[
                'px-3 py-1.5 rounded-full text-sm font-medium transition-colors',
                selectedContinent === cont.continent
                  ? 'bg-primary text-white'
                  : 'bg-muted text-muted-foreground hover:bg-muted/70',
              ]"
              @click="selectedContinent = cont.continent"
            >
              {{ cont.continent }}
            </button>
          </div>
        </div>

        <!-- Country selector -->
        <div v-if="countries.length" class="space-y-2">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Negara</p>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="ctry in countries"
              :key="ctry.country"
              :class="[
                'px-3 py-1.5 rounded-full text-sm font-medium transition-colors',
                selectedCountry === ctry.country
                  ? 'bg-brand-cyan text-white'
                  : 'bg-muted text-muted-foreground hover:bg-muted/70',
              ]"
              @click="selectedCountry = ctry.country"
            >
              {{ ctry.country }}
            </button>
          </div>
        </div>

        <!-- League selector -->
        <div v-if="competitions.length" class="space-y-2">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Liga</p>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="comp in competitions"
              :key="comp.id"
              :class="[
                'px-3 py-1.5 rounded-full text-sm font-medium transition-colors flex items-center gap-1.5',
                selectedLeague === comp.id
                  ? 'bg-brand-blue text-white'
                  : 'bg-muted text-muted-foreground hover:bg-muted/70',
              ]"
              @click="selectedLeague = comp.id"
            >
              <Trophy v-if="comp.is_cup" class="w-3 h-3" />
              {{ comp.name }}
            </button>
          </div>
        </div>
      </div>

      <!-- Standings card -->
      <div class="bg-card rounded-2xl border border-border overflow-hidden">

        <!-- Card header -->
        <div class="flex items-center justify-between gap-3 px-5 py-4 border-b border-border flex-wrap">
          <div class="flex items-center gap-2">
            <h2 class="font-semibold text-foreground">{{ selectedLeagueName || 'Klasemen' }}</h2>
            <span v-if="selectedSeason" class="text-xs px-2 py-0.5 rounded-full bg-muted text-muted-foreground">
              {{ selectedSeason }}
            </span>
          </div>
          <div class="flex items-center gap-2 flex-wrap">
            <NuxtLink
              v-if="selectedLeague"
              :to="`/leagues/${selectedLeague}`"
              class="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium bg-muted text-foreground hover:bg-muted/70 transition-colors"
            >
              Halaman liga
              <ArrowUpRight class="w-4 h-4" />
            </NuxtLink>
            <!-- Scrape semua liga -->
            <button
              :disabled="scrapingAll"
              :class="[
                'flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium transition-colors disabled:opacity-40',
                scrapingAll
                  ? 'bg-muted text-muted-foreground cursor-not-allowed'
                  : 'bg-primary/10 text-primary hover:bg-primary/20',
              ]"
              @click="scrapeAllStandings"
            >
              <RefreshCw :class="['w-4 h-4', scrapingAll && 'animate-spin']" />
              {{ scrapingAll ? 'Memulai…' : 'Scrape Semua Liga' }}
            </button>
            <!-- Refresh satu liga -->
            <button
              :disabled="!selectedLeague || refreshing"
              :class="[
                'flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium transition-colors disabled:opacity-40',
                refreshing
                  ? 'bg-muted text-muted-foreground cursor-not-allowed'
                  : 'bg-brand-cyan/15 text-info-foreground hover:bg-brand-cyan/25',
              ]"
              @click="refreshStandings"
            >
              <RefreshCw :class="['w-4 h-4', refreshing && 'animate-spin']" />
              <span v-if="refreshing && countdown > 0">{{ countdown }}s</span>
              <span v-else>Refresh</span>
            </button>
          </div>
        </div>
        <!-- Pesan scrape all -->
        <div v-if="scrapeAllMsg" class="flex items-center justify-between gap-3 px-5 py-2 text-xs text-info-foreground bg-brand-cyan/10 border-b border-brand-cyan/20">
          <span>{{ scrapeAllMsg }}</span>
          <button
            class="shrink-0 font-semibold underline underline-offset-2 hover:text-primary transition-colors"
            @click="fetchStandings"
          >
            Muat ulang
          </button>
        </div>

        <!-- Error -->
        <div v-if="standingsError" class="p-8 text-center text-sm text-red-400">
          {{ standingsError }}
        </div>

        <!-- No league selected -->
        <div
          v-else-if="!selectedLeague"
          class="p-12 text-center text-muted-foreground text-sm"
        >
          Pilih liga untuk melihat klasemen
        </div>

        <!-- Loading skeleton -->
        <div v-else-if="standingsPending" class="divide-y divide-border">
          <div
            v-for="i in 10"
            :key="i"
            class="flex items-center gap-4 px-5 py-3"
          >
            <Skeleton class="h-4 w-6 shrink-0" />
            <Skeleton class="h-4 w-40" />
            <div class="ml-auto flex items-center gap-6">
              <Skeleton v-for="j in 8" :key="j" class="h-4 w-6" />
            </div>
          </div>
        </div>

        <!-- Table -->
        <div v-else-if="standings.length" class="overflow-x-auto">
          <template v-for="group in groupedStandings" :key="group.name ?? 'main'">
            <!-- Group header (hanya muncul kalau ada beberapa grup) -->
            <div
              v-if="group.name"
              class="px-5 py-2 text-xs font-bold uppercase tracking-wider text-primary bg-brand-blue/5 border-b border-border"
            >
              {{ group.name }}
            </div>
            <table class="w-full text-sm">
              <thead>
                <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/30">
                  <th class="text-left px-5 py-3 w-10">#</th>
                  <th class="text-left px-3 py-3">Tim</th>
                  <th class="text-center px-2 py-3 w-10" title="Dimainkan">M</th>
                  <th class="text-center px-2 py-3 w-10" title="Menang">W</th>
                  <th class="text-center px-2 py-3 w-10" title="Seri">D</th>
                  <th class="text-center px-2 py-3 w-10" title="Kalah">L</th>
                  <th class="text-center px-2 py-3 w-12" title="Gol Masuk">GF</th>
                  <th class="text-center px-2 py-3 w-12" title="Gol Kebobolan">GA</th>
                  <th class="text-center px-2 py-3 w-14" title="Selisih Gol">+/-</th>
                  <th class="text-center px-5 py-3 w-16">Poin</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="row in group.rows"
                  :key="row.team_name"
                  :class="['hover:bg-muted/30 transition-colors', rowBorderClass(row.position, group.rows.length)]"
                >
                  <td class="px-5 py-2.5 text-muted-foreground tabular-nums text-xs">{{ row.position }}</td>
                  <td class="px-3 py-2.5 font-medium text-foreground">{{ row.team_name }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums text-muted-foreground">{{ row.played }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums font-medium text-green-600">{{ row.wins }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums text-muted-foreground">{{ row.draws }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums text-red-400">{{ row.losses }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums text-muted-foreground">{{ row.goals_for }}</td>
                  <td class="px-2 py-2.5 text-center tabular-nums text-muted-foreground">{{ row.goals_against }}</td>
                  <td :class="['px-2 py-2.5 text-center tabular-nums font-medium', gdClass(row.goal_difference)]">
                    {{ row.goal_difference > 0 ? '+' : '' }}{{ row.goal_difference }}
                  </td>
                  <td class="px-5 py-2.5 text-center tabular-nums font-bold text-foreground">{{ row.points }}</td>
                </tr>
              </tbody>
            </table>
          </template>

          <!-- Legend -->
          <div class="flex flex-wrap items-center gap-5 px-5 py-3 border-t border-border text-xs text-muted-foreground">
            <span class="flex items-center gap-1.5">
              <span class="inline-block w-2.5 h-2.5 rounded-sm bg-brand-cyan" />
              Kualifikasi UCL
            </span>
            <span class="flex items-center gap-1.5">
              <span class="inline-block w-2.5 h-2.5 rounded-sm bg-amber-400" />
              Kualifikasi UEL
            </span>
            <span class="flex items-center gap-1.5">
              <span class="inline-block w-2.5 h-2.5 rounded-sm bg-red-400" />
              Zona Degradasi
            </span>
          </div>
        </div>

        <!-- Empty after load -->
        <div
          v-else
          class="p-12 text-center text-muted-foreground text-sm"
        >
          Belum ada data klasemen untuk liga ini.
          <button
            class="mt-3 block mx-auto text-brand-blue hover:underline text-sm"
            @click="refreshStandings"
          >
            Scrape sekarang →
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
