<script setup lang="ts">
import {
  AlertCircle,
  BarChart2,
  CheckCircle2,
  Clock3,
  Layers,
  Loader2,
  RefreshCw,
  Zap,
} from 'lucide-vue-next'

useHead({ title: 'Tier B & C — ftbl-tools' })

const config = useRuntimeConfig()

interface LeagueCoverage {
  league: string
  espn_slug: string | null
  season: string | null
  teams: number
  sc_filled: number
  sc_pct: number
  sc_basic_pct: number
  xg_pct: number
  xg_source: string
  nb_pct: number
  last_scraped: string | null
  match_stats: number
  lineups: number
  tier?: 'B' | 'C'
  status: CoverageStatus
  seasonal_status: CoverageStatus
  xg_status: Exclude<CoverageStatus, 'stale'>
  target_season: string
  provider_season: string | null
  raw_team_rows: number
  logical_team_count: number
  provider_team_count: number
  expected_team_count: number
  fetched_team_count: number
  verified_nonparticipant_count: number
  unresolved_absent_count: number
  unavailable_count: number
  identity_unmapped: number
  identity_conflicts: number
  duplicate_logical_rows: number
  seasonal_field_pct: number
  seasonal_snapshot_at: string | null
  match_context_at: string | null
  issues: CoverageIssue[]
}

type CoverageStatus = 'ready' | 'partial' | 'stale' | 'missing'

interface CoverageIssue {
  code: string
  count: number
  team_names: string[]
}

// Coverage data-driven dari backend (TIER_B_LEAGUES + evaluasi DB) —
// menggantikan list hardcoded lama yang stale (38 entri, ada duplikat & slug salah).
// Tier B & C dilayani mekanisme scrape yang SAMA (dua-duanya Sofascore) —
// bedanya hanya ketersediaan kolom sc_* di season-stats liga bersangkutan.
const { data: coverage, pending, refresh } = useAsyncData<{ leagues: LeagueCoverage[]; total: number }>(
  'tier-bc-coverage',
  async () => {
    const [b, c] = await Promise.all([
      $fetch<{ leagues: LeagueCoverage[] }>('/tiers/B/coverage', { baseURL: config.public.apiBase }),
      $fetch<{ leagues: LeagueCoverage[] }>('/tiers/C/coverage', { baseURL: config.public.apiBase }),
    ])
    const tag = (rows: LeagueCoverage[], t: 'B' | 'C') => rows.map(r => ({ ...r, tier: t }))
    const leagues = [...tag(b.leagues ?? [], 'B'), ...tag(c.leagues ?? [], 'C')]
    return { leagues, total: leagues.length }
  },
  { server: false, default: () => ({ leagues: [], total: 0 }) }
)

type BtnStatus = 'idle' | 'loading' | 'success' | 'error'
const scrapeStatus = ref<Record<string, { status: BtnStatus; message?: string }>>({})
const bulkStatus = ref<{ status: BtnStatus; message?: string }>({ status: 'idle' })

// Endpoint riil: POST /scrape/sofascore/stats/{nama}, /full/{nama}, dan /xg/{nama}
// (path param = NAMA display liga, bukan slug ESPN — endpoint lama
// /scrape/sofascore/team-stats?league=<slug> tidak pernah ada → button lama 404).
async function trigger(league: string, kind: 'stats' | 'full' | 'xg') {
  const key = `${league}:${kind}`
  scrapeStatus.value[key] = { status: 'loading' }
  try {
    const encodedLeague = encodeURIComponent(league)
    const path = kind === 'stats'
      ? `/scrape/sofascore/stats/${encodedLeague}`
      : kind === 'xg'
        ? `/scrape/sofascore/xg/${encodedLeague}`
        : `/scrape/sofascore/full/${encodedLeague}`
    await $fetch(path, { baseURL: config.public.apiBase, method: 'POST' })
    scrapeStatus.value[key] = {
      status: 'success',
      message: kind === 'stats'
        ? 'Scrape team stats dimulai (background)'
        : kind === 'xg'
          ? 'Refresh xG (maks. 15 laga/30 hari) dimulai; challenge akan ditunda'
          : 'Full flow dimulai (background)',
    }
    setTimeout(() => { scrapeStatus.value[key] = { status: 'idle' } }, 4000)
  } catch (error) {
    scrapeStatus.value[key] = {
      status: 'error',
      message: error instanceof Error ? error.message : 'Gagal trigger scrape',
    }
  }
}

async function triggerBulk() {
  bulkStatus.value = { status: 'loading' }
  try {
    const res = await Promise.all([
      $fetch<{ message: string }>('/scrape/sofascore/stats-all/B', {
        baseURL: config.public.apiBase, method: 'POST',
      }),
      $fetch<{ message: string }>('/scrape/sofascore/stats-all/C', {
        baseURL: config.public.apiBase, method: 'POST',
      }),
    ])
    bulkStatus.value = { status: 'success', message: res.map(r => r.message).join(' · ') }
    setTimeout(() => { bulkStatus.value = { status: 'idle' } }, 6000)
  } catch (error) {
    bulkStatus.value = {
      status: 'error',
      message: error instanceof Error ? error.message : 'Gagal trigger bulk scrape',
    }
  }
}

function scColor(pct: number) {
  if (pct >= 90) return 'text-emerald-600 bg-emerald-500/10'
  if (pct > 0) return 'text-amber-600 bg-amber-500/10'
  return 'text-red-600 bg-red-500/10'
}

const statusMeta: Record<CoverageStatus, { label: string; tone: 'success' | 'warning' | 'danger' | 'neutral' }> = {
  ready: { label: 'Ready', tone: 'success' },
  partial: { label: 'Partial', tone: 'warning' },
  stale: { label: 'Stale', tone: 'danger' },
  missing: { label: 'Missing', tone: 'neutral' },
}

const issueLabels: Record<string, string> = {
  PROVIDER_SEASON_MISSING: 'Snapshot musim provider belum ada',
  PROVIDER_SEASON_STALE: 'Snapshot provider berasal dari musim lama',
  PROVIDER_ROSTER_INCOMPLETE: 'Roster provider belum lengkap',
  UNRESOLVED_PROVIDER_ABSENT: '404 provider belum terbukti nonpartisipan',
  PROVIDER_UNAVAILABLE: 'Data provider tidak tersedia',
  IDENTITY_UNMAPPED: 'Identitas tim belum terpetakan',
  IDENTITY_CONFLICT: 'Identitas tim bertentangan',
  DUPLICATE_LOGICAL_TEAM: 'Baris tim logis terduplikasi',
  SNAPSHOT_INELIGIBLE: 'Snapshot belum layak dipakai',
  XG_CURRENT_MISSING: 'xG musim berjalan belum ada',
  XG_CURRENT_PARTIAL: 'xG musim berjalan belum lengkap',
  RICHER_PRIOR_SEASON_AVAILABLE: 'Musim lama memiliki xG lebih lengkap',
}

function fmtDate(s: string | null) {
  if (!s) return 'belum pernah'
  const parsed = new Date(s)
  if (Number.isNaN(parsed.getTime())) return s.slice(0, 16).replace('T', ' ')
  return parsed.toLocaleString('id-ID', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function issueText(issue: CoverageIssue) {
  const label = issueLabels[issue.code] ?? issue.code
  const teams = issue.team_names?.length ? ` · ${issue.team_names.join(', ')}` : ''
  return `${label} (${issue.count})${teams}`
}

function btnState(league: string, kind: 'stats' | 'full' | 'xg'): BtnStatus {
  return scrapeStatus.value[`${league}:${kind}`]?.status ?? 'idle'
}
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader
      eyebrow="Data operations"
      title="Tier B & C — Sofascore"
      :subtitle="`${coverage?.total ?? 0} liga · coverage evaluasi dan scrape tools per liga`"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-2">
          <button
            class="ui-control"
            :disabled="pending"
            @click="refresh()"
          >
            <RefreshCw :class="['w-4 h-4', pending ? 'animate-spin' : '']" />
            <span>Refresh Coverage</span>
          </button>
          <button
            :disabled="bulkStatus.status === 'loading'"
            :class="[
              'flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-semibold transition-all',
              bulkStatus.status === 'success' ? 'bg-emerald-500/20 text-emerald-600'
                : bulkStatus.status === 'error' ? 'bg-red-500/20 text-red-600'
                  : 'bg-warning text-warning-foreground hover:bg-warning/85',
            ]"
            @click="triggerBulk()"
          >
            <Loader2 v-if="bulkStatus.status === 'loading'" class="w-4 h-4 animate-spin" />
            <Layers v-else class="w-4 h-4" />
            <span>Scrape All (B + C)</span>
          </button>
        </div>
      </template>
    </PageHeader>
    <div class="mx-auto max-w-7xl p-4 sm:p-6 lg:p-8">

      <div v-if="bulkStatus.message" class="mb-4 text-sm"
           :class="bulkStatus.status === 'error' ? 'text-red-600' : 'text-emerald-600'">
        {{ bulkStatus.message }}
      </div>

      <!-- Info -->
      <div class="ui-surface mb-6 p-4">
        <div class="flex gap-3">
          <AlertCircle class="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
          <div class="text-sm text-muted-foreground">
            <p class="font-semibold text-foreground mb-1">Tools per liga</p>
            <p>
              <strong>Scrape Stats</strong> = team stats musiman Sofascore (kolom
              <code class="text-xs bg-muted px-1 py-0.5 rounded">sc_*</code>).
              <strong>Full Flow</strong> = team stats + lineups (FotMob fallback) + match stats + H2H
              (lebih lama, ~beberapa menit/liga).
              <strong>Scrape All</strong> = bulk team stats semua liga berurutan; otomatis abort
              bila Sofascore nge-flag IP. <strong>Refresh xG</strong> berjalan terpisah per liga
              (maks. 15 laga dalam 30 hari), sehingga challenge xG tidak mengganggu roster statistik tim.
              Semua jalan di background — cek hasil via Refresh Coverage.
            </p>
            <p class="mt-2">
              Status musim, xG, identitas, dan match context dinilai terpisah. Label
              <strong>Ready</strong> hanya berlaku untuk snapshot pada target season;
              data musim lama tidak menutupi musim berjalan yang kosong.
            </p>
          </div>
        </div>
      </div>

      <!-- Loading -->
      <div v-if="pending" class="flex items-center gap-2 text-muted-foreground py-10 justify-center">
        <Loader2 class="w-5 h-5 animate-spin" /> Memuat coverage...
      </div>

      <!-- Leagues Grid -->
      <div v-else class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        <div
          v-for="lg in coverage?.leagues ?? []"
          :key="lg.league"
          data-testid="tier-b-league-card"
          class="ui-surface-interactive flex flex-col gap-3 p-4"
        >
          <!-- League Info + independent readiness badges -->
          <div>
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <h3 class="truncate font-semibold text-foreground">{{ lg.league }}</h3>
                <p class="text-xs text-muted-foreground">{{ lg.espn_slug ?? '—' }}</p>
              </div>
              <span class="flex shrink-0 items-center gap-1">
                <span class="rounded bg-muted px-1.5 py-0.5 text-[11px] font-bold text-muted-foreground">
                  {{ lg.tier ?? 'B' }}
                </span>
                <StatusBadge :tone="statusMeta[lg.seasonal_status].tone" dot>
                  {{ statusMeta[lg.seasonal_status].label }}
                </StatusBadge>
              </span>
            </div>
          </div>

          <div
            :class="[
              'rounded-xl border px-3 py-2.5 text-xs',
              lg.seasonal_status === 'ready'
                ? 'border-emerald-500/20 bg-emerald-500/5'
                : lg.seasonal_status === 'stale'
                  ? 'border-red-500/25 bg-red-500/5'
                  : 'border-amber-500/25 bg-amber-500/5',
            ]"
          >
            <div class="flex items-center justify-between gap-3">
              <span class="text-muted-foreground">Target season</span>
              <b class="text-foreground">{{ lg.target_season }}</b>
            </div>
            <div class="mt-1 flex items-center justify-between gap-3">
              <span class="text-muted-foreground">Provider season</span>
              <b :class="lg.provider_season !== lg.target_season ? 'text-red-600' : 'text-foreground'">
                {{ lg.provider_season ?? 'belum ada' }}
              </b>
            </div>
          </div>

          <dl class="grid grid-cols-2 gap-x-3 gap-y-2 text-xs">
            <div>
              <dt class="text-muted-foreground">Roster provider</dt>
              <dd class="font-bold tabular-nums text-foreground">
                {{ lg.fetched_team_count }}/{{ lg.expected_team_count }} fetched
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Baris / tim logis</dt>
              <dd class="font-bold tabular-nums text-foreground">
                {{ lg.raw_team_rows }}/{{ lg.logical_team_count }}
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Field musiman</dt>
              <dd class="font-bold tabular-nums text-foreground">{{ lg.seasonal_field_pct }}%</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">NB siap</dt>
              <dd class="font-bold tabular-nums text-foreground">{{ lg.nb_pct }}%</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">xG musim berjalan</dt>
              <dd :class="['font-bold tabular-nums', scColor(lg.xg_pct).split(' ')[0]]">
                {{ statusMeta[lg.xg_status].label }} · {{ lg.xg_pct }}%
              </dd>
            </div>
            <div>
              <dt class="text-muted-foreground">Match stats / lineup</dt>
              <dd class="font-bold tabular-nums text-foreground">
                {{ lg.match_stats }}/{{ lg.lineups }}
              </dd>
            </div>
          </dl>

          <div
            v-if="lg.identity_unmapped || lg.identity_conflicts || lg.duplicate_logical_rows"
            class="rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300"
          >
            Identitas: {{ lg.identity_unmapped }} belum dipetakan ·
            {{ lg.identity_conflicts }} konflik ·
            {{ lg.duplicate_logical_rows }} duplikat
          </div>

          <ul v-if="lg.issues?.length" class="space-y-1 text-xs text-muted-foreground">
            <li
              v-for="issue in lg.issues"
              :key="issue.code"
              class="flex gap-1.5"
              :title="issueText(issue)"
            >
              <AlertCircle class="mt-0.5 size-3.5 shrink-0 text-amber-500" />
              <span class="line-clamp-2">{{ issueText(issue) }}</span>
            </li>
          </ul>

          <div class="space-y-1 text-[11px] text-muted-foreground">
            <p class="flex items-center gap-1.5">
              <Clock3 class="size-3.5" />
              Snapshot musiman: {{ fmtDate(lg.seasonal_snapshot_at) }}
            </p>
            <p class="flex items-center gap-1.5">
              <Clock3 class="size-3.5" />
              Match context: {{ fmtDate(lg.match_context_at) }}
            </p>
          </div>

          <!-- Buttons -->
          <div class="flex gap-2">
            <button
              :disabled="btnState(lg.league, 'stats') === 'loading'"
              :class="[
                'flex-1 flex items-center justify-center gap-1.5 px-2 py-2 rounded-lg text-xs font-semibold transition-all',
                btnState(lg.league, 'stats') === 'success' ? 'bg-emerald-500/20 text-emerald-600'
                  : btnState(lg.league, 'stats') === 'error' ? 'bg-red-500/20 text-red-600'
                    : 'bg-amber-500/10 text-amber-600 hover:bg-amber-500/20',
              ]"
              @click="trigger(lg.league, 'stats')"
            >
              <Loader2 v-if="btnState(lg.league, 'stats') === 'loading'" class="w-3.5 h-3.5 animate-spin" />
              <CheckCircle2 v-else-if="btnState(lg.league, 'stats') === 'success'" class="w-3.5 h-3.5" />
              <BarChart2 v-else class="w-3.5 h-3.5" />
              <span>Scrape Stats</span>
            </button>
            <button
              :disabled="btnState(lg.league, 'full') === 'loading'"
              :class="[
                'flex-1 flex items-center justify-center gap-1.5 px-2 py-2 rounded-lg text-xs font-semibold transition-all',
                btnState(lg.league, 'full') === 'success' ? 'bg-emerald-500/20 text-emerald-600'
                  : btnState(lg.league, 'full') === 'error' ? 'bg-red-500/20 text-red-600'
                    : 'bg-primary/10 text-primary hover:bg-primary/15',
              ]"
              @click="trigger(lg.league, 'full')"
            >
              <Loader2 v-if="btnState(lg.league, 'full') === 'loading'" class="w-3.5 h-3.5 animate-spin" />
              <CheckCircle2 v-else-if="btnState(lg.league, 'full') === 'success'" class="w-3.5 h-3.5" />
              <Zap v-else class="w-3.5 h-3.5" />
              <span>Full Flow</span>
            </button>
            <button
              :disabled="btnState(lg.league, 'xg') === 'loading'"
              :class="[
                'flex-1 flex items-center justify-center gap-1.5 px-2 py-2 rounded-lg text-xs font-semibold transition-all',
                btnState(lg.league, 'xg') === 'success' ? 'bg-emerald-500/20 text-emerald-600'
                  : btnState(lg.league, 'xg') === 'error' ? 'bg-red-500/20 text-red-600'
                    : 'bg-sky-500/10 text-sky-700 hover:bg-sky-500/20',
              ]"
              @click="trigger(lg.league, 'xg')"
            >
              <Loader2 v-if="btnState(lg.league, 'xg') === 'loading'" class="w-3.5 h-3.5 animate-spin" />
              <CheckCircle2 v-else-if="btnState(lg.league, 'xg') === 'success'" class="w-3.5 h-3.5" />
              <RefreshCw v-else class="w-3.5 h-3.5" />
              <span>Refresh xG</span>
            </button>
          </div>

          <!-- Status Message -->
          <div
            v-if="scrapeStatus[`${lg.league}:stats`]?.message || scrapeStatus[`${lg.league}:full`]?.message || scrapeStatus[`${lg.league}:xg`]?.message"
            class="text-xs text-muted-foreground"
          >
            {{ scrapeStatus[`${lg.league}:stats`]?.message ?? scrapeStatus[`${lg.league}:full`]?.message ?? scrapeStatus[`${lg.league}:xg`]?.message }}
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
