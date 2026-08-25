<script setup lang="ts">
import {
  Chart as ChartJS,
  CategoryScale,
  LinearScale,
  BarElement,
  Title,
  Tooltip,
  Legend,
  ArcElement,
  PointElement,
  LineElement,
  Filler,
} from 'chart.js'
import { Bar, Doughnut, Line } from 'vue-chartjs'
import { CheckCircle2, XCircle, TrendingUp, TrendingDown, Activity, Target, Award, Minus } from 'lucide-vue-next'

ChartJS.register(
  CategoryScale, LinearScale, BarElement, Title, Tooltip, Legend,
  ArcElement, PointElement, LineElement, Filler,
)

const config = useRuntimeConfig()

// ─── Types ────────────────────────────────────────────────────────────────────
interface MarketStats { total: number; correct: number; accuracy: number | null }
interface AccuracyStats {
  overall: MarketStats
  per_type: Record<string, MarketStats>
  per_league: Record<string, MarketStats>
  recent: Array<{
    match: string; league: string; prediction_type: string
    prediction_value: string; was_correct: boolean
    checked_at: string; actual_score: string | null; confidence: number | null
  }>
}
interface CalibrationBucket {
  range: string; total: number; correct: number
  actual: number | null; expected: number; gap: number | null
}
interface PerMarketCalib {
  total: number; correct: number
  actual_accuracy: number | null
  avg_confidence: number | null
  calibration_gap: number | null
}
interface CalibrationData {
  buckets: CalibrationBucket[]
  per_market: Record<string, PerMarketCalib>
  total_evaluated: number
}
interface TrendWeek { week: string; total: number; correct: number; accuracy: number | null }
interface TrendData { weeks: TrendWeek[] }

// ─── Fetch ────────────────────────────────────────────────────────────────────
const stats = ref<AccuracyStats | null>(null)
const calibration = ref<CalibrationData | null>(null)
const trend = ref<TrendData | null>(null)
const loading = ref(true)
const statsError = ref(false)

async function fetchAll() {
  loading.value = true
  statsError.value = false
  await Promise.allSettled([
    $fetch<AccuracyStats>('/accuracy/stats', { baseURL: config.public.apiBase })
      .then(d => { stats.value = d }).catch(() => { statsError.value = true }),
    $fetch<CalibrationData>('/accuracy/calibration', { baseURL: config.public.apiBase })
      .then(d => { calibration.value = d }).catch(() => {}),
    $fetch<TrendData>('/accuracy/trend', { baseURL: config.public.apiBase })
      .then(d => { trend.value = d }).catch(() => {}),
  ])
  loading.value = false
}

await fetchAll()

// ─── Helpers ──────────────────────────────────────────────────────────────────
function pct(n: number | null | undefined): string {
  if (n == null) return '—'
  return (n > 1 ? n : n * 100).toFixed(1) + '%'
}

function accColor(n: number | null): string {
  if (n == null) return 'text-muted-foreground'
  const v = n > 1 ? n / 100 : n
  if (v >= 0.6) return 'text-green-400'
  if (v >= 0.45) return 'text-amber-400'
  return 'text-red-400'
}

function formatDate(d: string): string {
  try { return new Date(d).toLocaleDateString('id-ID', { day: 'numeric', month: 'short' }) }
  catch { return d }
}

function marketLabel(k: string): string {
  const MAP: Record<string, string> = {
    '1x2': '1X2', asian_handicap: 'Asian HDP', over_under: 'Over/Under',
    btts: 'BTTS', eu_handicap: 'EU HDP',
  }
  return MAP[k] ?? k
}

// ─── SVG Arc helpers ──────────────────────────────────────────────────────────
function arcDash(acc: number): string {
  const circ = 251.3
  const n = acc > 1 ? acc / 100 : acc
  return `${circ * Math.min(1, Math.max(0, n))} ${circ}`
}

// ─── Computed: summary cards ──────────────────────────────────────────────────
const isEmpty = computed(
  () => !loading.value && (!stats.value || stats.value.overall.total === 0),
)

const bestMarket = computed(() => {
  if (!stats.value) return null
  const entries = Object.entries(stats.value.per_type)
    .filter(([, d]) => d.total >= 10 && d.accuracy != null)
    .sort((a, b) => (b[1].accuracy ?? 0) - (a[1].accuracy ?? 0))
  return entries[0] ? { key: entries[0][0], ...entries[0][1] } : null
})

const worstMarket = computed(() => {
  if (!stats.value) return null
  const entries = Object.entries(stats.value.per_type)
    .filter(([, d]) => d.total >= 10 && d.accuracy != null)
    .sort((a, b) => (a[1].accuracy ?? 1) - (b[1].accuracy ?? 1))
  return entries[0] ? { key: entries[0][0], ...entries[0][1] } : null
})

const sortedMarkets = computed(() =>
  !stats.value?.per_type ? [] :
  Object.entries(stats.value.per_type).sort((a, b) => (b[1].accuracy ?? 0) - (a[1].accuracy ?? 0))
)

const sortedLeagues = computed(() =>
  !stats.value?.per_league ? [] :
  Object.entries(stats.value.per_league)
    .filter(([, d]) => d.total >= 5)
    .sort((a, b) => (b[1].accuracy ?? 0) - (a[1].accuracy ?? 0))
    .slice(0, 15)
)

const recentPredictions = computed(() => stats.value?.recent?.slice(0, 15) ?? [])

// ─── Chart: Donut (correct vs incorrect) ─────────────────────────────────────
const donutData = computed(() => {
  const s = stats.value?.overall
  if (!s) return null
  const incorrect = s.total - s.correct
  return {
    labels: ['Benar', 'Salah'],
    datasets: [{
      data: [s.correct, incorrect],
      backgroundColor: ['#22c55e', '#ef4444'],
      borderColor: ['#16a34a', '#dc2626'],
      borderWidth: 2,
      hoverOffset: 6,
    }],
  }
})

const donutOptions = {
  responsive: true,
  maintainAspectRatio: false,
  cutout: '72%',
  plugins: {
    legend: { display: false },
    tooltip: {
      callbacks: {
        label: (ctx: any) => ` ${ctx.label}: ${ctx.raw.toLocaleString('id-ID')}`,
      },
    },
  },
}

// ─── Chart: Market horizontal bar ─────────────────────────────────────────────
const marketBarData = computed(() => {
  if (!sortedMarkets.value.length) return null
  const labels = sortedMarkets.value.map(([k]) => marketLabel(k))
  const accuracies = sortedMarkets.value.map(([, d]) =>
    d.accuracy != null ? (d.accuracy > 1 ? d.accuracy : d.accuracy * 100) : 0
  )
  const colors = accuracies.map(a =>
    a >= 60 ? '#22c55e' : a >= 45 ? '#f59e0b' : '#ef4444'
  )
  return {
    labels,
    datasets: [{
      label: 'Akurasi (%)',
      data: accuracies,
      backgroundColor: colors,
      borderRadius: 6,
      borderSkipped: false,
    }],
  }
})

const marketBarOptions = {
  indexAxis: 'y' as const,
  responsive: true,
  maintainAspectRatio: false,
  plugins: {
    legend: { display: false },
    tooltip: {
      callbacks: { label: (ctx: any) => ` ${ctx.raw.toFixed(1)}%` },
    },
  },
  scales: {
    x: {
      min: 0,
      max: 100,
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af', callback: (v: any) => `${v}%` },
      border: { color: 'transparent' },
    },
    y: {
      grid: { display: false },
      ticks: { color: '#e5e7eb', font: { size: 13 } },
      border: { color: 'transparent' },
    },
  },
}

// ─── Chart: Weekly trend line ─────────────────────────────────────────────────
const trendChartData = computed(() => {
  const weeks = trend.value?.weeks
  if (!weeks?.length) return null
  return {
    labels: weeks.map(w => w.week.replace(/^\d{4}-W/, 'W')),
    datasets: [
      {
        label: 'Akurasi (%)',
        data: weeks.map(w => w.accuracy),
        borderColor: '#5478FF',
        backgroundColor: 'rgba(84,120,255,0.12)',
        borderWidth: 2.5,
        pointBackgroundColor: weeks.map(w =>
          (w.accuracy ?? 0) >= 60 ? '#22c55e' :
          (w.accuracy ?? 0) >= 45 ? '#f59e0b' : '#ef4444'
        ),
        pointRadius: 5,
        pointHoverRadius: 7,
        fill: true,
        tension: 0.35,
        spanGaps: true,
      },
      {
        label: 'Target (60%)',
        data: weeks.map(() => 60),
        borderColor: 'rgba(34,197,94,0.4)',
        borderWidth: 1.5,
        borderDash: [6, 4],
        pointRadius: 0,
        fill: false,
        tension: 0,
      },
    ],
  }
})

const trendOptions = {
  responsive: true,
  maintainAspectRatio: false,
  interaction: { mode: 'index' as const, intersect: false },
  plugins: {
    legend: {
      labels: { color: '#9ca3af', boxWidth: 12, font: { size: 12 } },
    },
    tooltip: {
      callbacks: {
        label: (ctx: any) => ` ${ctx.dataset.label}: ${ctx.raw != null ? ctx.raw.toFixed(1) + '%' : '—'}`,
      },
    },
  },
  scales: {
    x: {
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af', maxRotation: 45 },
      border: { color: 'transparent' },
    },
    y: {
      min: 30,
      max: 100,
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af', callback: (v: any) => `${v}%` },
      border: { color: 'transparent' },
    },
  },
}

// ─── Chart: Calibration Reliability Diagram ───────────────────────────────────
const calibChartData = computed(() => {
  const buckets = calibration.value?.buckets
  if (!buckets?.length) return null
  const labels = buckets.map(b => b.range)
  return {
    labels,
    datasets: [
      {
        label: 'Akurasi Aktual',
        data: buckets.map(b => b.actual != null ? b.actual * 100 : null),
        borderColor: '#53CBF3',
        backgroundColor: 'rgba(83,203,243,0.15)',
        borderWidth: 2.5,
        pointBackgroundColor: '#53CBF3',
        pointRadius: 6,
        fill: false,
        tension: 0.1,
        spanGaps: true,
      },
      {
        label: 'Kalibrasi Sempurna',
        data: buckets.map(b => b.expected * 100),
        borderColor: 'rgba(255,255,255,0.3)',
        borderWidth: 1.5,
        borderDash: [5, 5],
        pointRadius: 0,
        fill: false,
        tension: 0,
      },
    ],
  }
})

const calibOptions = {
  responsive: true,
  maintainAspectRatio: false,
  interaction: { mode: 'index' as const, intersect: false },
  plugins: {
    legend: {
      labels: { color: '#9ca3af', boxWidth: 12, font: { size: 12 } },
    },
    tooltip: {
      callbacks: {
        label: (ctx: any) => ` ${ctx.dataset.label}: ${ctx.raw != null ? ctx.raw.toFixed(1) + '%' : '—'}`,
      },
    },
  },
  scales: {
    x: {
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af' },
      border: { color: 'transparent' },
    },
    y: {
      min: 30,
      max: 100,
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af', callback: (v: any) => `${v}%` },
      border: { color: 'transparent' },
    },
  },
}

// ─── Chart: League horizontal bar ────────────────────────────────────────────
const leagueBarData = computed(() => {
  if (!sortedLeagues.value.length) return null
  const top = sortedLeagues.value.slice(0, 12)
  return {
    labels: top.map(([k]) => k),
    datasets: [{
      label: 'Akurasi (%)',
      data: top.map(([, d]) => d.accuracy != null ? (d.accuracy > 1 ? d.accuracy : d.accuracy * 100) : 0),
      backgroundColor: top.map(([, d]) => {
        const a = d.accuracy ?? 0
        const n = a > 1 ? a / 100 : a
        return n >= 0.6 ? '#22c55e' : n >= 0.45 ? '#f59e0b' : '#ef4444'
      }),
      borderRadius: 6,
      borderSkipped: false,
    }],
  }
})

const leagueBarOptions = {
  indexAxis: 'y' as const,
  responsive: true,
  maintainAspectRatio: false,
  plugins: {
    legend: { display: false },
    tooltip: {
      callbacks: {
        label: (ctx: any) => {
          const entry = sortedLeagues.value[ctx.dataIndex]
          return entry ? ` ${ctx.raw.toFixed(1)}% (${entry[1].correct}/${entry[1].total})` : ` ${ctx.raw.toFixed(1)}%`
        },
      },
    },
  },
  scales: {
    x: {
      min: 0,
      max: 100,
      grid: { color: 'rgba(255,255,255,0.06)' },
      ticks: { color: '#9ca3af', callback: (v: any) => `${v}%` },
      border: { color: 'transparent' },
    },
    y: {
      grid: { display: false },
      ticks: { color: '#e5e7eb', font: { size: 11 } },
      border: { color: 'transparent' },
    },
  },
}
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader eyebrow="Analysis" title="Akurasi Prediksi" subtitle="Evaluasi performa dan kalibrasi model prediksi" />

    <div class="space-y-6 p-4 sm:p-6 lg:p-8">

      <!-- Empty / loading state -->
      <div v-if="isEmpty" class="bg-card rounded-2xl border border-border p-16 text-center text-muted-foreground">
        <Activity class="w-10 h-10 mx-auto mb-3 opacity-40" />
        <p>Belum ada data akurasi — run beberapa prediksi dulu</p>
      </div>

      <template v-else-if="stats">

        <!-- ── Row 1: Hero cards ── -->
        <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">

          <!-- Overall accuracy donut -->
          <div class="col-span-2 lg:col-span-1 bg-card rounded-2xl border border-border p-5 flex flex-col items-center justify-center gap-3">
            <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Akurasi Keseluruhan</p>
            <ClientOnly>
              <div class="relative w-[120px] h-[120px]">
                <Doughnut v-if="donutData" :data="donutData" :options="donutOptions" />
                <div class="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
                  <span :class="['text-2xl font-bold tabular-nums', accColor(stats.overall.accuracy)]">
                    {{ pct(stats.overall.accuracy) }}
                  </span>
                </div>
              </div>
            </ClientOnly>
            <div class="flex gap-4 text-xs text-muted-foreground">
              <span class="flex items-center gap-1"><span class="w-2 h-2 rounded-full bg-green-500 inline-block" />{{ stats.overall.correct }} benar</span>
              <span class="flex items-center gap-1"><span class="w-2 h-2 rounded-full bg-red-500 inline-block" />{{ stats.overall.total - stats.overall.correct }} salah</span>
            </div>
          </div>

          <!-- Total predictions -->
          <div class="bg-card rounded-2xl border border-border p-5 flex flex-col justify-between">
            <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Total Prediksi</p>
            <div>
              <p class="text-4xl font-bold tabular-nums text-foreground mt-3">
                {{ stats.overall.total.toLocaleString('id-ID') }}
              </p>
              <p class="text-sm text-muted-foreground mt-1">dievaluasi</p>
            </div>
            <div class="text-xs text-muted-foreground mt-3 space-y-1">
              <div class="flex items-center gap-1.5">
                <CheckCircle2 class="w-3.5 h-3.5 text-green-400" />
                {{ stats.overall.correct }} prediksi tepat
              </div>
              <div class="flex items-center gap-1.5">
                <TrendingUp class="w-3.5 h-3.5 text-sky-400" />
                {{ Object.keys(stats.per_type).length }} tipe market
              </div>
            </div>
          </div>

          <!-- Best market -->
          <div v-if="bestMarket" class="bg-card rounded-2xl border border-border p-5 flex flex-col justify-between">
            <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Market Terbaik</p>
            <div>
              <p class="text-xl font-bold text-green-400 mt-3">{{ marketLabel(bestMarket.key) }}</p>
              <p class="text-3xl font-bold tabular-nums text-foreground">{{ pct(bestMarket.accuracy) }}</p>
            </div>
            <div class="flex items-center gap-1.5 text-xs text-muted-foreground mt-3">
              <Award class="w-3.5 h-3.5 text-green-400" />
              {{ bestMarket.correct }}/{{ bestMarket.total }} benar
            </div>
          </div>

          <!-- Worst market -->
          <div v-if="worstMarket" class="bg-card rounded-2xl border border-border p-5 flex flex-col justify-between">
            <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Perlu Improvement</p>
            <div>
              <p class="text-xl font-bold text-amber-400 mt-3">{{ marketLabel(worstMarket.key) }}</p>
              <p class="text-3xl font-bold tabular-nums text-foreground">{{ pct(worstMarket.accuracy) }}</p>
            </div>
            <div class="flex items-center gap-1.5 text-xs text-muted-foreground mt-3">
              <TrendingDown class="w-3.5 h-3.5 text-amber-400" />
              {{ worstMarket.correct }}/{{ worstMarket.total }} benar
            </div>
          </div>
        </div>

        <!-- ── Row 2: Trend line + Calibration ── -->
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <!-- Weekly trend -->
          <div class="bg-card rounded-2xl border border-border p-5">
            <h2 class="font-semibold text-foreground mb-1">Tren Akurasi Mingguan</h2>
            <p class="text-xs text-muted-foreground mb-4">Performa model dari waktu ke waktu</p>
            <ClientOnly>
              <div v-if="trendChartData" class="h-[220px]">
                <Line :data="trendChartData" :options="trendOptions" />
              </div>
              <div v-else class="h-[220px] flex items-center justify-center text-muted-foreground text-sm">
                Belum ada data tren
              </div>
            </ClientOnly>
          </div>

          <!-- Calibration reliability diagram -->
          <div class="bg-card rounded-2xl border border-border p-5">
            <h2 class="font-semibold text-foreground mb-1">Diagram Kalibrasi</h2>
            <p class="text-xs text-muted-foreground mb-4">Akurasi aktual vs yang diharapkan dari confidence model</p>
            <ClientOnly>
              <div v-if="calibChartData" class="h-[220px]">
                <Line :data="calibChartData" :options="calibOptions" />
              </div>
              <div v-else class="h-[220px] flex items-center justify-center text-muted-foreground text-sm">
                Belum ada data kalibrasi
              </div>
            </ClientOnly>
          </div>
        </div>

        <!-- ── Row 3: Per market bar + Calibration table ── -->
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <!-- Market accuracy bar chart -->
          <div class="bg-card rounded-2xl border border-border p-5">
            <h2 class="font-semibold text-foreground mb-1">Akurasi Per Market</h2>
            <p class="text-xs text-muted-foreground mb-4">Perbandingan akurasi antar tipe prediksi</p>
            <ClientOnly>
              <div class="h-[220px]">
                <Bar v-if="marketBarData" :data="marketBarData" :options="marketBarOptions" />
              </div>
            </ClientOnly>
          </div>

          <!-- Per-market calibration table -->
          <div class="bg-card rounded-2xl border border-border overflow-hidden">
            <div class="px-5 py-4 border-b border-border">
              <h2 class="font-semibold text-foreground">Kalibrasi Per Market</h2>
              <p class="text-xs text-muted-foreground mt-0.5">
                Gap <span class="text-green-400">negatif</span> = overconfident ·
                Gap <span class="text-amber-400">positif</span> = underconfident
              </p>
            </div>
            <table v-if="calibration?.per_market" class="w-full text-sm">
              <thead>
                <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/30">
                  <th class="text-left px-5 py-3">Market</th>
                  <th class="text-center px-3 py-3">N</th>
                  <th class="text-center px-3 py-3">Conf</th>
                  <th class="text-center px-3 py-3">Aktual</th>
                  <th class="text-center px-3 py-3">Gap</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="[k, m] in Object.entries(calibration.per_market).filter(([,d]) => d.total > 0)"
                  :key="k"
                  class="hover:bg-muted/20 transition-colors"
                >
                  <td class="px-5 py-3 font-medium text-foreground">{{ marketLabel(k) }}</td>
                  <td class="px-3 py-3 text-center tabular-nums text-muted-foreground">{{ m.total }}</td>
                  <td class="px-3 py-3 text-center tabular-nums text-muted-foreground">
                    {{ m.avg_confidence != null ? pct(m.avg_confidence) : '—' }}
                  </td>
                  <td class="px-3 py-3 text-center tabular-nums font-semibold" :class="accColor(m.actual_accuracy)">
                    {{ m.actual_accuracy != null ? pct(m.actual_accuracy) : '—' }}
                  </td>
                  <td
                    class="px-3 py-3 text-center tabular-nums font-semibold"
                    :class="m.calibration_gap == null ? '' : m.calibration_gap < -0.02 ? 'text-green-400' : m.calibration_gap > 0.02 ? 'text-amber-400' : 'text-muted-foreground'"
                  >
                    <span v-if="m.calibration_gap != null">
                      {{ m.calibration_gap > 0 ? '+' : '' }}{{ (m.calibration_gap * 100).toFixed(1) }}pp
                    </span>
                    <span v-else>—</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- ── Row 4: Confidence bucket table + League bar ── -->
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">

          <!-- Confidence buckets -->
          <div v-if="calibration?.buckets?.length" class="bg-card rounded-2xl border border-border overflow-hidden">
            <div class="px-5 py-4 border-b border-border">
              <h2 class="font-semibold text-foreground">Distribusi Confidence</h2>
              <p class="text-xs text-muted-foreground mt-0.5">Sebaran prediksi di tiap bucket kepercayaan</p>
            </div>
            <table class="w-full text-sm">
              <thead>
                <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/30">
                  <th class="text-left px-5 py-3">Range</th>
                  <th class="text-center px-3 py-3">N</th>
                  <th class="text-center px-3 py-3">Diharapkan</th>
                  <th class="text-center px-3 py-3">Aktual</th>
                  <th class="px-4 py-3 w-32">Bar</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="b in calibration.buckets"
                  :key="b.range"
                  class="hover:bg-muted/20 transition-colors"
                >
                  <td class="px-5 py-3 font-medium text-foreground tabular-nums">{{ b.range }}</td>
                  <td class="px-3 py-3 text-center tabular-nums text-muted-foreground">{{ b.total }}</td>
                  <td class="px-3 py-3 text-center tabular-nums text-muted-foreground">{{ (b.expected * 100).toFixed(0) }}%</td>
                  <td class="px-3 py-3 text-center tabular-nums font-semibold" :class="accColor(b.actual)">
                    {{ b.actual != null ? (b.actual * 100).toFixed(1) + '%' : '—' }}
                  </td>
                  <td class="px-4 py-3">
                    <div class="relative h-2 w-full bg-muted rounded-full overflow-hidden">
                      <div
                        class="absolute top-0 bottom-0 w-0.5 bg-white/30 z-10"
                        :style="{ left: `${b.expected * 100}%` }"
                      />
                      <div
                        class="h-full rounded-full bg-sky-400 transition-all"
                        :style="{ width: `${b.actual != null ? b.actual * 100 : 0}%` }"
                      />
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- League bar chart -->
          <div v-if="sortedLeagues.length" class="bg-card rounded-2xl border border-border p-5">
            <h2 class="font-semibold text-foreground mb-1">Akurasi Per Liga</h2>
            <p class="text-xs text-muted-foreground mb-4">Hanya liga dengan ≥5 prediksi</p>
            <ClientOnly>
              <div :style="{ height: `${Math.max(200, sortedLeagues.slice(0, 12).length * 32)}px` }">
                <Bar v-if="leagueBarData" :data="leagueBarData" :options="leagueBarOptions" />
              </div>
            </ClientOnly>
          </div>
        </div>

        <!-- ── Recent predictions ── -->
        <div class="bg-card rounded-2xl border border-border overflow-hidden">
          <div class="px-5 py-4 border-b border-border flex items-center justify-between">
            <div>
              <h2 class="font-semibold text-foreground">Prediksi Terbaru</h2>
              <p class="text-xs text-muted-foreground mt-0.5">15 prediksi terakhir yang sudah dievaluasi</p>
            </div>
          </div>

          <div v-if="recentPredictions.length" class="overflow-x-auto">
            <table class="w-full text-sm">
              <thead>
                <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/30">
                  <th class="text-left px-5 py-3">Tanggal</th>
                  <th class="text-left px-4 py-3">Pertandingan</th>
                  <th class="text-left px-4 py-3 hidden md:table-cell">Liga</th>
                  <th class="text-center px-4 py-3 hidden lg:table-cell">Market</th>
                  <th class="text-center px-4 py-3">Prediksi</th>
                  <th class="text-center px-4 py-3 hidden lg:table-cell">Conf</th>
                  <th class="text-center px-4 py-3 hidden md:table-cell">Skor</th>
                  <th class="text-center px-4 py-3">Hasil</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="(item, idx) in recentPredictions"
                  :key="idx"
                  class="hover:bg-muted/20 transition-colors"
                >
                  <td class="px-5 py-3 text-xs text-muted-foreground tabular-nums whitespace-nowrap">
                    {{ formatDate(item.checked_at) }}
                  </td>
                  <td class="px-4 py-3 font-medium text-foreground max-w-[200px] truncate" :title="item.match">
                    {{ item.match }}
                  </td>
                  <td class="px-4 py-3 text-xs text-muted-foreground truncate max-w-[120px] hidden md:table-cell">
                    {{ item.league }}
                  </td>
                  <td class="px-4 py-3 text-center text-xs text-muted-foreground hidden lg:table-cell">
                    {{ marketLabel(item.prediction_type) }}
                  </td>
                  <td class="px-4 py-3 text-center">
                    <span class="px-2 py-0.5 rounded bg-muted text-xs font-medium text-foreground">
                      {{ item.prediction_value }}
                    </span>
                  </td>
                  <td class="px-4 py-3 text-center tabular-nums text-xs text-muted-foreground hidden lg:table-cell">
                    {{ item.confidence != null ? pct(item.confidence) : '—' }}
                  </td>
                  <td class="px-4 py-3 text-center tabular-nums text-xs font-medium hidden md:table-cell">
                    {{ item.actual_score ?? '—' }}
                  </td>
                  <td class="px-4 py-3 text-center">
                    <CheckCircle2 v-if="item.was_correct" class="w-5 h-5 text-green-400 mx-auto" />
                    <XCircle v-else class="w-5 h-5 text-red-400 mx-auto" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div v-else class="p-8 text-center text-muted-foreground text-sm">
            Belum ada prediksi terbaru
          </div>
        </div>

      </template>
    </div>
  </div>
</template>
