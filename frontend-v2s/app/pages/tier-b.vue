<script setup lang="ts">
import { AlertCircle, Loader2, CheckCircle2, BarChart2, Cloud, Layers, RefreshCw, Zap } from 'lucide-vue-next'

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

// Endpoint riil: POST /scrape/sofascore/stats/{nama} & /scrape/sofascore/full/{nama}
// (path param = NAMA display liga, bukan slug ESPN — endpoint lama
// /scrape/sofascore/team-stats?league=<slug> tidak pernah ada → button lama 404).
async function trigger(league: string, kind: 'stats' | 'full') {
  const key = `${league}:${kind}`
  scrapeStatus.value[key] = { status: 'loading' }
  try {
    const path = kind === 'stats'
      ? `/scrape/sofascore/stats/${encodeURIComponent(league)}`
      : `/scrape/sofascore/full/${encodeURIComponent(league)}`
    await $fetch(path, { baseURL: config.public.apiBase, method: 'POST' })
    scrapeStatus.value[key] = {
      status: 'success',
      message: kind === 'stats' ? 'Scrape team stats dimulai (background)' : 'Full flow dimulai (background)',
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

function fmtDate(s: string | null) {
  if (!s) return 'belum pernah'
  return s.slice(0, 16).replace('T', ' ')
}

function btnState(league: string, kind: 'stats' | 'full'): BtnStatus {
  return scrapeStatus.value[`${league}:${kind}`]?.status ?? 'idle'
}
</script>

<template>
  <div class="min-h-screen bg-background p-6">
    <div class="max-w-6xl mx-auto">
      <!-- Header -->
      <div class="mb-6 flex items-start justify-between gap-4 flex-wrap">
        <div>
          <div class="flex items-center gap-3 mb-2">
            <Cloud class="w-8 h-8 text-amber-500" />
            <h1 class="text-3xl font-bold text-foreground">Tier B &amp; C — Sofascore</h1>
          </div>
          <p class="text-muted-foreground">
            {{ coverage?.total ?? 0 }} liga · coverage evaluasi + scrape tools per liga
          </p>
        </div>
        <div class="flex items-center gap-2">
          <button
            class="flex items-center gap-2 px-3 py-2 rounded-lg text-sm font-semibold border border-border hover:bg-muted/60 transition-colors"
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
                  : 'bg-amber-500 text-white hover:bg-amber-600',
            ]"
            @click="triggerBulk()"
          >
            <Loader2 v-if="bulkStatus.status === 'loading'" class="w-4 h-4 animate-spin" />
            <Layers v-else class="w-4 h-4" />
            <span>Scrape All (B + C)</span>
          </button>
        </div>
      </div>

      <div v-if="bulkStatus.message" class="mb-4 text-sm"
           :class="bulkStatus.status === 'error' ? 'text-red-600' : 'text-emerald-600'">
        {{ bulkStatus.message }}
      </div>

      <!-- Info -->
      <div class="bg-card border border-border rounded-lg p-4 mb-6">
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
              bila Sofascore nge-flag IP. Semua jalan di background — cek hasil via Refresh Coverage.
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
          class="bg-card border border-border rounded-lg p-4 flex flex-col gap-3"
        >
          <!-- League Info + coverage badges -->
          <div>
            <div class="flex items-center justify-between gap-2">
              <h3 class="font-semibold text-foreground truncate">{{ lg.league }}</h3>
              <span class="shrink-0 flex items-center gap-1">
                <span class="text-[11px] font-bold px-1.5 py-0.5 rounded bg-muted text-muted-foreground">
                  {{ lg.tier ?? 'B' }}
                </span>
                <span :class="['text-[11px] font-bold px-1.5 py-0.5 rounded', scColor(lg.xg_pct)]">
                  xG {{ lg.xg_pct }}%
                </span>
              </span>
            </div>
            <p class="text-xs text-muted-foreground">
              {{ lg.espn_slug ?? '—' }} · {{ lg.season ?? 'no season' }}
            </p>
          </div>

          <div class="grid grid-cols-2 gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <span>Tim: <b class="text-foreground">{{ lg.teams }}</b></span>
            <span>NB siap: <b class="text-foreground">{{ lg.nb_pct }}%</b></span>
            <span>sc lanjutan: <b class="text-foreground">{{ lg.sc_pct }}%</b></span>
            <span>sc dasar: <b class="text-foreground">{{ lg.sc_basic_pct }}%</b></span>
            <span class="col-span-2">xG: <b class="text-foreground">{{ lg.xg_pct }}%</b>
              <span class="text-muted-foreground/70">({{ lg.xg_source }})</span></span>
            <span>Match stats: <b class="text-foreground">{{ lg.match_stats }}</b></span>
            <span>Lineups: <b class="text-foreground">{{ lg.lineups }}</b></span>
            <span class="col-span-2">Terakhir scrape: <b class="text-foreground">{{ fmtDate(lg.last_scraped) }}</b></span>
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
                    : 'bg-[#5478FF]/10 text-[#5478FF] hover:bg-[#5478FF]/20',
              ]"
              @click="trigger(lg.league, 'full')"
            >
              <Loader2 v-if="btnState(lg.league, 'full') === 'loading'" class="w-3.5 h-3.5 animate-spin" />
              <CheckCircle2 v-else-if="btnState(lg.league, 'full') === 'success'" class="w-3.5 h-3.5" />
              <Zap v-else class="w-3.5 h-3.5" />
              <span>Full Flow</span>
            </button>
          </div>

          <!-- Status Message -->
          <div
            v-if="scrapeStatus[`${lg.league}:stats`]?.message || scrapeStatus[`${lg.league}:full`]?.message"
            class="text-xs text-muted-foreground"
          >
            {{ scrapeStatus[`${lg.league}:stats`]?.message ?? scrapeStatus[`${lg.league}:full`]?.message }}
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
