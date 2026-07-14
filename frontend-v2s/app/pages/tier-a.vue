<script setup lang="ts">
import { AlertCircle, Loader2, CheckCircle2, BarChart2, TrendingUp } from 'lucide-vue-next'

useHead({ title: 'Tier A — ftbl-tools' })

const config = useRuntimeConfig()

// Tier A leagues dengan mapping ke ESPN league ID
const tierALeagues = [
  { name: 'Premier League', id: 'eng.1', region: 'England' },
  { name: 'La Liga', id: 'esp.1', region: 'Spain' },
  { name: 'Serie A', id: 'ita.1', region: 'Italy' },
  { name: 'Bundesliga', id: 'ger.1', region: 'Germany' },
  { name: 'Ligue 1', id: 'fra.1', region: 'France' },
  { name: 'Eredivisie', id: 'ned.1', region: 'Netherlands' },
  { name: 'Primeira Liga', id: 'por.1', region: 'Portugal' },
  { name: 'Pro League', id: 'bel.1', region: 'Belgium' },
  { name: 'Süper Lig', id: 'tur.1', region: 'Turkey' },
  { name: 'Russian Premier League', id: 'rus.1', region: 'Russia' },
  { name: 'Scottish Premiership', id: 'sco.1', region: 'Scotland' },
  { name: 'Brasileirão Série A', id: 'bra.1', region: 'Brazil' },
  { name: 'MLS', id: 'usa.1', region: 'USA' },
]

// State per league
const scrapeStatus = ref<Record<string, { status: 'idle' | 'loading' | 'success' | 'error', message?: string }>>({})

async function handleScrapeTeamStats(leagueId: string, leagueName: string) {
  if (!scrapeStatus.value[leagueId]) {
    scrapeStatus.value[leagueId] = { status: 'idle' }
  }

  scrapeStatus.value[leagueId] = { status: 'loading' }

  try {
    const response = await $fetch<{ data?: unknown; error?: string }>(
      '/scrape/whoscored/team-stats',
      {
        baseURL: config.public.apiBase,
        method: 'POST',
        query: { league: leagueId, persist: 'true' },
      }
    )

    if (response.error) {
      scrapeStatus.value[leagueId] = {
        status: 'error',
        message: response.error,
      }
    } else {
      scrapeStatus.value[leagueId] = {
        status: 'success',
        message: `${leagueName} team stats berhasil di-scrape`,
      }
      // Reset status setelah 3 detik
      setTimeout(() => {
        scrapeStatus.value[leagueId] = { status: 'idle' }
      }, 3000)
    }
  } catch (error) {
    scrapeStatus.value[leagueId] = {
      status: 'error',
      message: error instanceof Error ? error.message : 'Scrape gagal',
    }
  }
}

function getStatusColor(status: string) {
  switch (status) {
    case 'loading':
      return 'text-blue-500'
    case 'success':
      return 'text-emerald-500'
    case 'error':
      return 'text-red-500'
    default:
      return 'text-muted-foreground'
  }
}
</script>

<template>
  <div class="min-h-screen bg-background p-6">
    <div class="max-w-6xl mx-auto">
      <!-- Header -->
      <div class="mb-8">
        <div class="flex items-center gap-3 mb-2">
          <TrendingUp class="w-8 h-8 text-emerald-500" />
          <h1 class="text-3xl font-bold text-foreground">Tier A - Premium</h1>
        </div>
        <p class="text-muted-foreground">WhoScored team statistics (xG/xGA) per liga</p>
      </div>

      <!-- Description -->
      <div class="bg-card border border-border rounded-lg p-4 mb-6">
        <div class="flex gap-3">
          <AlertCircle class="w-5 h-5 text-blue-500 shrink-0 mt-0.5" />
          <div class="text-sm text-muted-foreground">
            <p class="font-semibold text-foreground mb-1">Tier A - WhoScored Coverage</p>
            <p>
              Scrape xG/xGA team statistics dari WhoScored untuk season saat ini. Data akan disimpan
              ke kolom <code class="text-xs bg-muted px-1 py-0.5 rounded">ws_xg_per_match</code> dan
              <code class="text-xs bg-muted px-1 py-0.5 rounded">ws_xga_per_match</code> di database.
            </p>
          </div>
        </div>
      </div>

      <!-- Leagues Grid -->
      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <div
          v-for="league in tierALeagues"
          :key="league.id"
          class="bg-card border border-border rounded-lg p-4 flex flex-col gap-3"
        >
          <!-- League Info -->
          <div>
            <h3 class="font-semibold text-foreground">{{ league.name }}</h3>
            <p class="text-xs text-muted-foreground">{{ league.region }} • {{ league.id }}</p>
          </div>

          <!-- Scrape Button -->
          <button
            :disabled="scrapeStatus[league.id]?.status === 'loading'"
            :class="[
              'flex items-center justify-center gap-2 px-3 py-2 rounded-lg text-sm font-semibold transition-all',
              scrapeStatus[league.id]?.status === 'loading'
                ? 'bg-blue-500/20 text-blue-500 cursor-not-allowed'
                : scrapeStatus[league.id]?.status === 'success'
                  ? 'bg-emerald-500/20 text-emerald-500'
                  : scrapeStatus[league.id]?.status === 'error'
                    ? 'bg-red-500/20 text-red-500'
                    : 'bg-[#5478FF]/10 text-[#5478FF] hover:bg-[#5478FF]/20',
            ]"
            @click="handleScrapeTeamStats(league.id, league.name)"
          >
            <Loader2
              v-if="scrapeStatus[league.id]?.status === 'loading'"
              class="w-4 h-4 animate-spin"
            />
            <CheckCircle2
              v-else-if="scrapeStatus[league.id]?.status === 'success'"
              class="w-4 h-4"
            />
            <BarChart2 v-else class="w-4 h-4" />
            <span>
              {{
                scrapeStatus[league.id]?.status === 'loading'
                  ? 'Scraping...'
                  : scrapeStatus[league.id]?.status === 'success'
                    ? 'Success'
                    : scrapeStatus[league.id]?.status === 'error'
                      ? 'Error'
                      : 'Scrape Stats'
              }}
            </span>
          </button>

          <!-- Status Message -->
          <div v-if="scrapeStatus[league.id]?.message" class="text-xs text-muted-foreground">
            {{ scrapeStatus[league.id]?.message }}
          </div>
        </div>
      </div>

      <!-- Notes -->
      <div class="mt-8 bg-muted/30 border border-border rounded-lg p-4">
        <p class="text-xs text-muted-foreground">
          <strong>Catatan:</strong> Setiap scrape memerlukan ~60-90 detik per liga. Data xG/xGA akan
          digunakan untuk menghitung lambda dalam ensemble model. Scrape ketika season sudah dimulai
          dan data tersedia di WhoScored.
        </p>
      </div>
    </div>
  </div>
</template>
