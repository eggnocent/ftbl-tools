<script setup lang="ts">
import { AlertCircle, Loader2, CheckCircle2, BarChart2, Cloud } from 'lucide-vue-next'

useHead({ title: 'Tier B — ftbl-tools' })

const config = useRuntimeConfig()

// Tier B leagues (Sofascore-based) - 38 liga
const tierBLeagues = [
  // Europe
  { name: 'Allsvenskan', id: 'swe.1', region: 'Sweden' },
  { name: 'Austrian Bundesliga', id: 'aut.1', region: 'Austria' },
  { name: 'Belgian First Division A', id: 'bel.1', region: 'Belgium' },
  { name: 'Danish Superliga', id: 'den.1', region: 'Denmark' },
  { name: 'Eerste Divisie', id: 'ned.2', region: 'Netherlands' },
  { name: 'Eliteserien', id: 'nor.1', region: 'Norway' },
  { name: 'Ekstraklasa', id: 'pol.1', region: 'Poland' },
  { name: 'Fortuna Liga', id: 'cze.1', region: 'Czech Republic' },
  { name: 'Greek Super League', id: 'gre.1', region: 'Greece' },
  { name: 'HNL', id: 'cro.1', region: 'Croatia' },
  { name: 'Hungarian NB I', id: 'hun.1', region: 'Hungary' },
  { name: 'La Liga 2', id: 'esp.2', region: 'Spain' },
  { name: 'Ligue 2', id: 'fra.2', region: 'France' },
  { name: 'Romanian Superliga', id: 'rou.1', region: 'Romania' },
  { name: 'Serie B', id: 'ita.2', region: 'Italy' },
  { name: '2. Bundesliga', id: 'ger.2', region: 'Germany' },
  { name: 'Scottish Championship', id: 'sco.2', region: 'Scotland' },
  { name: 'Super League', id: 'gre.1', region: 'Greece' },
  { name: 'SuperLiga', id: 'srb.1', region: 'Serbia' },
  { name: 'Swiss Super League', id: 'sui.1', region: 'Switzerland' },

  // Asia
  { name: 'A-League Men', id: 'aus.1', region: 'Australia' },
  { name: 'Chinese Super League', id: 'chn.1', region: 'China' },
  { name: 'J1 League', id: 'jpn.1', region: 'Japan' },
  { name: 'K League 1', id: 'kor.1', region: 'South Korea' },
  { name: 'Thai League 1', id: 'tha.1', region: 'Thailand' },
  { name: 'Saudi Pro League', id: 'sau.1', region: 'Saudi Arabia' },
  { name: 'Indian Super League', id: 'ind.1', region: 'India' },
  { name: 'Malaysian Super League', id: 'mys.1', region: 'Malaysia' },

  // Americas
  { name: 'Liga BetPlay', id: 'col.1', region: 'Colombia' },
  { name: 'Liga Profesional', id: 'arg.1', region: 'Argentina' },
  { name: 'Brasileirão Série B', id: 'bra.2', region: 'Brazil' },
  { name: 'Chilean Primera División', id: 'chi.1', region: 'Chile' },
  { name: 'Liga 1 Peru', id: 'per.1', region: 'Peru' },
  { name: 'Uruguayan Primera', id: 'uru.1', region: 'Uruguay' },
  { name: 'Venezuelan Primera División', id: 'ven.1', region: 'Venezuela' },
  { name: 'LigaPro Ecuador', id: 'ecu.1', region: 'Ecuador' },

  // International
  { name: 'UEFA Europa League', id: 'uefa.europa', region: 'Europe' },
  { name: 'UEFA Conference League', id: 'uefa.europa.conf', region: 'Europe' },
]

// State per league
const scrapeStatus = ref<Record<string, { status: 'idle' | 'loading' | 'success' | 'error', message?: string }>>({})

async function handleScrapeSofascoreStats(leagueId: string, leagueName: string) {
  if (!scrapeStatus.value[leagueId]) {
    scrapeStatus.value[leagueId] = { status: 'idle' }
  }

  scrapeStatus.value[leagueId] = { status: 'loading' }

  try {
    const response = await $fetch<{ data?: unknown; error?: string }>(
      '/scrape/sofascore/team-stats',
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
          <Cloud class="w-8 h-8 text-amber-500" />
          <h1 class="text-3xl font-bold text-foreground">Tier B - Standard</h1>
        </div>
        <p class="text-muted-foreground">Sofascore team statistics (possession, shots, xG) per liga</p>
      </div>

      <!-- Description -->
      <div class="bg-card border border-border rounded-lg p-4 mb-6">
        <div class="flex gap-3">
          <AlertCircle class="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
          <div class="text-sm text-muted-foreground">
            <p class="font-semibold text-foreground mb-1">Tier B - Sofascore Coverage</p>
            <p>
              Scrape team statistics dari Sofascore untuk season saat ini: possession, shots, big
              chances, dan xG/xGA (jika tersedia). Data akan disimpan ke kolom
              <code class="text-xs bg-muted px-1 py-0.5 rounded">sc_*</code> di database.
            </p>
          </div>
        </div>
      </div>

      <!-- Leagues Grid -->
      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <div
          v-for="league in tierBLeagues"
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
                    : 'bg-amber-500/10 text-amber-600 hover:bg-amber-500/20',
            ]"
            @click="handleScrapeSofascoreStats(league.id, league.name)"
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
          <strong>Catatan:</strong> Setiap scrape memerlukan ~30-60 detik per liga tergantung
          ukuran. Data possession, shots, dan xG (jika tersedia) akan disimpan. Scrape ketika season
          sudah dimulai dan data tersedia di Sofascore.
        </p>
      </div>
    </div>
  </div>
</template>
