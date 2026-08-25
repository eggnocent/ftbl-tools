<script setup lang="ts">
import {
  AlertCircle,
  BarChart2,
  CheckCircle2,
  Clock3,
  Loader2,
  RefreshCw,
  RotateCcw,
  X,
} from 'lucide-vue-next'
import type { TierACoverageStatus } from '~/composables/useTierACoverage'

useHead({ title: 'Tier A — ftbl-tools' })

const { data: coverage, pending, error, refresh: refreshCoverage } = useTierACoverage()
const tierALeagues = computed(() => coverage.value?.leagues ?? [])
const {
  job: scrapeJob,
  active: scrapeActive,
  queueing: scrapeQueueing,
  error: scrapeJobError,
  retryLeagueKeys,
  queue: queueScrape,
  queueAll,
  cancel: cancelScrape,
  retryFailed,
  resultForLeague,
  leagueIsQueued,
} = useTierAScrapeJob()

function handleRefreshCoverage() {
  return refreshCoverage()
}

type StatusTone = 'success' | 'warning' | 'danger' | 'neutral'
const coverageStatus: Record<TierACoverageStatus, { label: string; tone: StatusTone }> = {
  ready: { label: 'Ready', tone: 'success' },
  partial: { label: 'Partial', tone: 'warning' },
  stale: { label: 'Stale', tone: 'danger' },
  missing: { label: 'Missing', tone: 'neutral' },
}

function formatLastScraped(value: string | null): string {
  if (!value) return 'Belum pernah'
  return new Date(value).toLocaleString('id-ID', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

async function handleScrapeTeamStats(leagueKey: string) {
  try {
    await queueScrape([leagueKey])
  } catch {
    // The shared composable exposes the structured API error in scrapeJobError.
  }
}

async function handleScrapeAll() {
  try {
    await queueAll()
  } catch {
    // The shared composable exposes the structured API error in scrapeJobError.
  }
}

async function handleRetryFailed() {
  try {
    await retryFailed()
  } catch {
    // The shared composable exposes the structured API error in scrapeJobError.
  }
}

function leagueResultMessage(leagueKey: string): string | null {
  const result = resultForLeague(leagueKey)
  if (!result) return null
  if (result.status === 'SUCCESS') return `${result.saved_teams ?? 0} tim tersimpan`
  if (result.status === 'FAILED') return `${result.code ?? 'FAILED'}: ${result.message ?? 'Scrape gagal'}`
  return `Dilewati: ${result.reason ?? 'provider batch dihentikan'}`
}
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader
      eyebrow="Data operations"
      title="Tier A — Premium"
      subtitle="Registry dan coverage WhoScored team statistics per liga"
    >
      <template #actions>
        <button
          class="ui-button-primary"
          :disabled="pending || !!error || scrapeActive || scrapeQueueing || tierALeagues.length === 0"
          @click="handleScrapeAll"
        >
          <Loader2 v-if="scrapeActive || scrapeQueueing" class="size-4 animate-spin" />
          <BarChart2 v-else class="size-4" />
          Scrape semua
        </button>
        <button
          class="ui-button-secondary"
          :disabled="pending"
          aria-label="Refresh coverage Tier A"
          @click="handleRefreshCoverage"
        >
          <RefreshCw :class="['size-4', pending ? 'animate-spin' : '']" />
          Refresh
        </button>
      </template>
    </PageHeader>

    <div class="p-4 sm:p-6 lg:p-8">
      <div class="ui-surface mb-6 p-4">
        <div class="flex gap-3">
          <AlertCircle class="mt-0.5 size-5 shrink-0 text-blue-500" />
          <div class="text-sm text-muted-foreground">
            <p class="mb-1 font-semibold text-foreground">Tier A · WhoScored coverage</p>
            <p>
              Liga berasal dari registry backend. Status membandingkan snapshot provider terbaru,
              identitas tim, dan kelengkapan xG/xGA pada target season.
            </p>
          </div>
        </div>
      </div>

      <section v-if="scrapeJob" class="ui-surface mb-6 p-4" data-testid="tier-a-scrape-job">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p class="font-semibold text-foreground">
              Job WhoScored #{{ scrapeJob.id }} · {{ scrapeJob.status }}
            </p>
            <p class="mt-1 text-xs text-muted-foreground">
              {{ scrapeJob.processed_items }}/{{ scrapeJob.total_items }} liga ·
              {{ scrapeJob.success_count }} berhasil · {{ scrapeJob.failed_count }} gagal ·
              {{ scrapeJob.skipped_count }} dilewati
            </p>
          </div>
          <div class="flex gap-2">
            <button
              v-if="scrapeActive"
              class="ui-button-secondary"
              @click="cancelScrape"
            >
              <X class="size-4" /> Batalkan
            </button>
            <button
              v-else-if="retryLeagueKeys.length"
              class="ui-button-secondary"
              @click="handleRetryFailed"
            >
              <RotateCcw class="size-4" /> Retry {{ retryLeagueKeys.length }} liga
            </button>
          </div>
        </div>
        <div
          class="mt-3 h-2 overflow-hidden rounded-full bg-muted"
          role="progressbar"
          aria-label="Progress scrape Tier A"
          :aria-valuenow="scrapeJob.progress_percent"
          aria-valuemin="0"
          aria-valuemax="100"
        >
          <div
            :class="[
              'h-full rounded-full transition-all duration-300',
              scrapeJob.status === 'SUCCESS' ? 'bg-emerald-500'
                : scrapeJob.status === 'FAILED' ? 'bg-red-500'
                  : scrapeJob.status === 'PARTIAL_SUCCESS' ? 'bg-amber-500'
                    : 'bg-primary',
            ]"
            :style="{ width: `${scrapeJob.progress_percent}%` }"
          />
        </div>
        <p v-if="scrapeJobError" class="mt-2 text-xs text-red-600">{{ scrapeJobError }}</p>
      </section>

      <div v-if="pending" class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        <div v-for="index in 6" :key="index" class="ui-surface h-64 animate-pulse bg-muted/40" />
      </div>

      <div v-else-if="error" class="ui-surface border-danger/20 p-6 text-center">
        <AlertCircle class="mx-auto mb-3 size-7 text-danger" />
        <h2 class="font-extrabold text-foreground">Coverage Tier A gagal dimuat</h2>
        <p class="mt-1 text-sm text-muted-foreground">
          Scraping dinonaktifkan sampai registry backend tersedia kembali.
        </p>
        <button class="ui-button-secondary mt-4" @click="handleRefreshCoverage">
          <RefreshCw class="size-4" /> Coba lagi
        </button>
      </div>

      <div v-else-if="tierALeagues.length" class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        <article
          v-for="league in tierALeagues"
          :key="league.league_key"
          data-testid="tier-a-league-card"
          class="ui-surface-interactive flex flex-col gap-4 p-4"
        >
          <div class="flex items-start justify-between gap-3">
            <div class="min-w-0">
              <h2 class="truncate font-extrabold text-foreground">{{ league.name }}</h2>
              <p class="mt-1 text-xs text-muted-foreground">
                {{ league.country }} · {{ league.league_key }}
              </p>
            </div>
            <StatusBadge :tone="coverageStatus[league.status].tone" dot>
              {{ coverageStatus[league.status].label }}
            </StatusBadge>
          </div>

          <div>
            <div class="mb-1.5 flex items-center justify-between text-xs font-semibold">
              <span class="text-muted-foreground">Kelengkapan xG/xGA</span>
              <span class="tabular-nums text-foreground">{{ league.coverage_pct }}%</span>
            </div>
            <div class="h-1.5 overflow-hidden rounded-full bg-muted">
              <div
                class="h-full rounded-full bg-primary transition-all"
                :style="{ width: `${Math.min(100, league.coverage_pct)}%` }"
              />
            </div>
          </div>

          <dl class="grid grid-cols-2 gap-x-4 gap-y-3 text-xs">
            <div>
              <dt class="text-muted-foreground">Target season</dt>
              <dd class="mt-0.5 font-bold text-foreground">Target {{ league.target_season }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Snapshot provider</dt>
              <dd class="mt-0.5 font-bold text-foreground">
                Provider {{ league.latest_provider_season ?? '—' }}
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Tim lengkap</dt>
              <dd class="mt-0.5 font-bold tabular-nums text-foreground">
                {{ league.ws_complete_count }}/{{ Math.max(league.provider_team_count, league.logical_team_count) }} tim
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Identitas belum terpetakan</dt>
              <dd class="mt-0.5 font-bold tabular-nums text-foreground">{{ league.identity_unmapped }}</dd>
            </div>
          </dl>

          <div
            v-if="league.identity_conflicts || league.duplicate_logical_rows || league.merged_redirect_missing"
            data-testid="tier-a-identity-blockers"
            class="flex gap-2 rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2.5 text-xs text-amber-700 dark:text-amber-300"
          >
            <AlertCircle class="mt-0.5 size-4 shrink-0" />
            <ul class="space-y-1 font-semibold">
              <li v-if="league.identity_conflicts">
                {{ league.identity_conflicts }} konflik identitas
              </li>
              <li v-if="league.duplicate_logical_rows">
                {{ league.duplicate_logical_rows }} baris duplikat
              </li>
              <li v-if="league.merged_redirect_missing">
                {{ league.merged_redirect_missing }} redirect merge belum ada
              </li>
            </ul>
          </div>

          <div class="flex items-center gap-1.5 text-[11px] text-muted-foreground">
            <Clock3 class="size-3.5" />
            Terakhir scrape: {{ formatLastScraped(league.last_scraped) }}
          </div>

          <button
            :disabled="scrapeActive || scrapeQueueing"
            :class="[
              'mt-auto flex items-center justify-center gap-2 rounded-xl px-3 py-2 text-sm font-semibold transition-all',
              leagueIsQueued(league.league_key)
                ? 'cursor-not-allowed bg-blue-500/20 text-blue-500'
                : resultForLeague(league.league_key)?.status === 'SUCCESS'
                  ? 'bg-emerald-500/20 text-emerald-600'
                  : resultForLeague(league.league_key)?.status === 'FAILED'
                    ? 'bg-red-500/20 text-red-600'
                    : 'bg-primary/10 text-primary hover:bg-primary/15',
            ]"
            @click="handleScrapeTeamStats(league.league_key)"
          >
            <Loader2
              v-if="leagueIsQueued(league.league_key)"
              class="size-4 animate-spin"
            />
            <CheckCircle2
              v-else-if="resultForLeague(league.league_key)?.status === 'SUCCESS'"
              class="size-4"
            />
            <BarChart2 v-else class="size-4" />
            {{ leagueIsQueued(league.league_key) ? 'Dalam antrean...' : scrapeActive ? 'Job lain aktif' : 'Scrape Stats' }}
          </button>

          <p v-if="leagueResultMessage(league.league_key)" class="text-xs text-muted-foreground">
            {{ leagueResultMessage(league.league_key) }}
          </p>
        </article>
      </div>

      <div v-else class="ui-surface p-6 text-center text-sm text-muted-foreground">
        Registry Tier A tidak berisi liga.
      </div>

      <div class="mt-8 rounded-lg border border-border bg-muted/30 p-4">
        <p class="text-xs text-muted-foreground">
          <strong>Catatan:</strong> Setiap scrape memerlukan sekitar 60–90 detik per liga.
          Job berjalan di background secara berurutan dan progress tetap dapat dipantau setelah berpindah halaman.
        </p>
      </div>
    </div>
  </div>
</template>
