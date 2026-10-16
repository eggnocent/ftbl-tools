<script setup lang="ts">
import {
  ArrowLeft,
  CalendarDays,
  ChevronLeft,
  ChevronRight,
  List,
  Trophy,
} from 'lucide-vue-next'
import { useLeagues } from '~/composables/useLeagues'

interface StandingRow {
  league: string
  season?: string | null
  position: number
  team_name: string
  group_name?: string | null
  matches_played: number
  wins: number
  draws: number
  losses: number
  goals_for: number
  goals_against: number
  goal_difference: number
  points: number
}

interface LeagueMatch {
  id: number
  home_team: string
  away_team: string
  match_date: string | null
  status: string
  home_score: number | null
  away_score: number | null
}

interface LeagueMatchesResponse {
  league: { id: string; name: string }
  season: string | null
  available_seasons: string[]
  status: string
  page: number
  page_size: number
  total: number
  matches: LeagueMatch[]
}

const config = useRuntimeConfig()
const route = useRoute()
const leagueId = computed(() => String(route.params.leagueId || ''))
const activeTab = ref<'standings' | 'matches'>('standings')
const selectedSeason = ref<string | null>(null)
const selectedStatus = ref<'finished' | 'scheduled' | 'all'>('finished')
const page = ref(1)

const { data: continents, pending: leaguesPending } = await useLeagues()
const leagueName = computed(() =>
  (continents.value ?? [])
    .flatMap(continent => continent.countries)
    .flatMap(country => country.competitions)
    .find(competition => competition.id === leagueId.value)?.name ?? '',
)

const matchesData = ref<LeagueMatchesResponse | null>(null)
const matchesPending = ref(false)
const matchesError = ref<string | null>(null)
const standings = ref<StandingRow[]>([])
const standingsPending = ref(false)

const pageCount = computed(() => {
  if (!matchesData.value) return 1
  return Math.max(1, Math.ceil(matchesData.value.total / matchesData.value.page_size))
})

const title = computed(() => matchesData.value?.league.name || leagueName.value || 'Liga')
const seasons = computed(() => matchesData.value?.available_seasons ?? [])

async function fetchMatches() {
  if (!leagueId.value) return
  matchesPending.value = true
  matchesError.value = null
  try {
    const data = await $fetch<LeagueMatchesResponse>(`/leagues/${leagueId.value}/matches`, {
      baseURL: config.public.apiBase,
      query: {
        ...(selectedSeason.value ? { season: selectedSeason.value } : {}),
        status: selectedStatus.value,
        page: page.value,
        page_size: 30,
      },
    })
    matchesData.value = data
    if (!selectedSeason.value && data.season) selectedSeason.value = data.season
  } catch (error: unknown) {
    matchesData.value = null
    matchesError.value = (error as { data?: { detail?: string } })?.data?.detail ?? 'Gagal memuat pertandingan liga'
  } finally {
    matchesPending.value = false
  }
}

async function fetchStandings() {
  if (!title.value || !selectedSeason.value) return
  standingsPending.value = true
  try {
    standings.value = await $fetch<StandingRow[]>('/standings', {
      baseURL: config.public.apiBase,
      query: { league: title.value, season: selectedSeason.value },
    })
  } catch {
    standings.value = []
  } finally {
    standingsPending.value = false
  }
}

function changeSeason(season: string) {
  if (season === selectedSeason.value) return
  selectedSeason.value = season
  page.value = 1
}

function changeStatus(status: 'finished' | 'scheduled' | 'all') {
  if (status === selectedStatus.value) return
  selectedStatus.value = status
  page.value = 1
}

function formatDate(value: string | null): string {
  if (!value) return 'Waktu belum tersedia'
  return new Date(value).toLocaleDateString('id-ID', {
    weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
  })
}

function formatTime(value: string | null): string {
  if (!value) return ''
  return new Date(value).toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit' })
}

watch([leagueId, selectedSeason, selectedStatus, page], fetchMatches, { immediate: true })
watch([title, selectedSeason], fetchStandings, { immediate: true })
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader eyebrow="Analysis" :title="title" subtitle="Klasemen, hasil, dan jadwal per musim" />

    <div class="space-y-5 p-4 sm:p-6 lg:p-8">
      <NuxtLink to="/standings" class="inline-flex items-center gap-1.5 text-sm font-medium text-muted-foreground hover:text-foreground">
        <ArrowLeft class="size-4" /> Kembali ke standings
      </NuxtLink>

      <div v-if="leaguesPending || matchesPending && !matchesData" class="space-y-3">
        <Skeleton class="h-10 w-56" />
        <Skeleton class="h-64 w-full rounded-2xl" />
      </div>

      <template v-else>
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="inline-flex rounded-xl bg-muted p-1">
            <button
              :class="['flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold transition-colors', activeTab === 'standings' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground']"
              @click="activeTab = 'standings'"
            >
              <Trophy class="size-4" /> Klasemen
            </button>
            <button
              :class="['flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold transition-colors', activeTab === 'matches' ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground']"
              @click="activeTab = 'matches'"
            >
              <List class="size-4" /> Pertandingan
            </button>
          </div>

          <label class="flex items-center gap-2 text-sm text-muted-foreground">
            <CalendarDays class="size-4" />
            <select
              :value="selectedSeason ?? ''"
              class="rounded-lg border border-border bg-card px-3 py-2 text-sm font-medium text-foreground"
              @change="changeSeason(($event.target as HTMLSelectElement).value)"
            >
              <option v-for="season in seasons" :key="season" :value="season">{{ season }}</option>
            </select>
          </label>
        </div>

        <div v-if="matchesError" class="rounded-2xl border border-red-400/30 bg-red-400/10 p-5 text-sm text-red-500">
          {{ matchesError }}
        </div>

        <section v-else-if="activeTab === 'standings'" class="overflow-hidden rounded-2xl border border-border bg-card">
          <div class="flex items-center justify-between border-b border-border px-5 py-4">
            <h2 class="font-semibold">Klasemen {{ selectedSeason }}</h2>
            <span class="text-xs text-muted-foreground">{{ standings.length }} tim</span>
          </div>
          <div v-if="standingsPending" class="space-y-3 p-5"><Skeleton v-for="index in 10" :key="index" class="h-8 w-full" /></div>
          <div v-else-if="standings.length" class="overflow-x-auto">
            <table class="w-full text-sm">
              <thead class="bg-muted/30 text-xs uppercase tracking-wider text-muted-foreground">
                <tr><th class="px-5 py-3 text-left">#</th><th class="px-3 py-3 text-left">Tim</th><th class="px-2 py-3 text-center">M</th><th class="px-2 py-3 text-center">W</th><th class="px-2 py-3 text-center">D</th><th class="px-2 py-3 text-center">L</th><th class="px-2 py-3 text-center">+/-</th><th class="px-5 py-3 text-center">Poin</th></tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr v-for="row in standings" :key="row.team_name" class="hover:bg-muted/30">
                  <td class="px-5 py-3 text-muted-foreground">{{ row.position }}</td><td class="px-3 py-3 font-medium">{{ row.team_name }}</td><td class="px-2 py-3 text-center">{{ row.matches_played }}</td><td class="px-2 py-3 text-center text-green-600">{{ row.wins }}</td><td class="px-2 py-3 text-center">{{ row.draws }}</td><td class="px-2 py-3 text-center text-red-400">{{ row.losses }}</td><td class="px-2 py-3 text-center">{{ row.goal_difference > 0 ? '+' : '' }}{{ row.goal_difference }}</td><td class="px-5 py-3 text-center font-bold">{{ row.points }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else compact title="Klasemen belum tersedia" description="Belum ada standings untuk musim ini." />
        </section>

        <section v-else class="space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div class="inline-flex rounded-xl bg-muted p-1">
              <button v-for="option in ([['finished', 'Hasil'], ['scheduled', 'Jadwal'], ['all', 'Semua']] as const)" :key="option[0]" :class="['rounded-lg px-3 py-2 text-sm font-semibold transition-colors', selectedStatus === option[0] ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground']" @click="changeStatus(option[0])">{{ option[1] }}</button>
            </div>
            <span class="text-sm text-muted-foreground">{{ matchesData?.total ?? 0 }} pertandingan</span>
          </div>

          <div v-if="matchesPending" class="space-y-3"><Skeleton v-for="index in 8" :key="index" class="h-20 w-full rounded-xl" /></div>
          <div v-else-if="matchesData?.matches.length" class="overflow-hidden rounded-2xl border border-border bg-card divide-y divide-border">
            <NuxtLink v-for="match in matchesData.matches" :key="match.id" :to="`/matches/${match.id}`" class="flex items-center gap-3 px-4 py-3 transition-colors hover:bg-muted/40 sm:px-5">
              <div class="min-w-24 text-xs text-muted-foreground"><div>{{ formatDate(match.match_date) }}</div><div>{{ formatTime(match.match_date) }}</div></div>
              <div class="min-w-0 flex-1 text-right font-medium truncate">{{ match.home_team }}</div>
              <div class="w-16 rounded-lg bg-muted px-2 py-1 text-center font-bold tabular-nums">{{ match.status === 'finished' ? `${match.home_score ?? '–'} – ${match.away_score ?? '–'}` : 'vs' }}</div>
              <div class="min-w-0 flex-1 font-medium truncate">{{ match.away_team }}</div>
            </NuxtLink>
          </div>
          <EmptyState v-else compact title="Belum ada pertandingan" description="Tidak ada data untuk filter ini." />

          <div v-if="pageCount > 1" class="flex items-center justify-center gap-3">
            <button :disabled="page <= 1" class="rounded-lg border border-border p-2 disabled:opacity-40" @click="page--"><ChevronLeft class="size-4" /></button>
            <span class="text-sm text-muted-foreground">Halaman {{ page }} dari {{ pageCount }}</span>
            <button :disabled="page >= pageCount" class="rounded-lg border border-border p-2 disabled:opacity-40" @click="page++"><ChevronRight class="size-4" /></button>
          </div>
        </section>
      </template>
    </div>
  </div>
</template>
