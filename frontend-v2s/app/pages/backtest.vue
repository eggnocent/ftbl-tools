<script setup lang="ts">
import {
  RefreshCw,
  ChevronDown,
  ChevronRight,
  CheckCircle2,
  XCircle,
  Loader2,
  FlaskConical,
  BarChart3,
  Clock,
} from 'lucide-vue-next'

// ─── Types ───────────────────────────────────────────────────────────────────

interface BacktestCandidate {
  id: number
  home_team: string
  away_team: string
  league: string
  match_date: string
  status: string
  has_prediction: boolean
}

interface MarketSummary {
  total: number
  correct: number
  accuracy: number
}

interface PredictionResult {
  type: string
  prediction: string
  correct: boolean | null
}

interface BacktestMatch {
  id: number
  home_team: string
  away_team: string
  match_date: string
  league: string
  predictions: PredictionResult[]
}

interface BacktestSummary {
  total: number
  correct: number
  accuracy: number
  by_market: Record<string, MarketSummary>
  matches: BacktestMatch[]
}

// ─── Task state per match ────────────────────────────────────────────────────

interface TaskState {
  status: 'idle' | 'pending' | 'processing' | 'done' | 'error'
  task_id?: string
  elapsed: number
  error?: string
}

// ─── Composable setup ────────────────────────────────────────────────────────

const config = useRuntimeConfig()
const flatLeagues = useFlatLeagues()

const activeTab = ref<'candidates' | 'summary'>('candidates')
const selectedLeague = ref<string>('')
const includeDone = ref(false)

// ─── Candidates tab ──────────────────────────────────────────────────────────

const {
  data: candidates,
  pending: candidatesPending,
  refresh: refreshCandidates,
} = useAsyncData<BacktestCandidate[]>(
  'backtest-candidates',
  () =>
    $fetch('/predict/backtest/candidates', {
      baseURL: config.public.apiBase,
      query: {
        league: selectedLeague.value || undefined,
        include_done: includeDone.value,
      },
    }),
  { server: false, default: () => [] }
)

watch([selectedLeague, includeDone], () => refreshCandidates())

// Task states keyed by match id
const taskStates = ref<Record<number, TaskState>>({})
const taskTimers = ref<Record<number, ReturnType<typeof setInterval>>>({})
const taskPollers = ref<Record<number, ReturnType<typeof setInterval>>>({})

function getTask(id: number): TaskState {
  if (!taskStates.value[id]) {
    taskStates.value[id] = { status: 'idle', elapsed: 0 }
  }
  return taskStates.value[id]
}

async function runBacktest(match: BacktestCandidate) {
  const state = getTask(match.id)
  if (state.status === 'pending' || state.status === 'processing') return

  state.status = 'pending'
  state.elapsed = 0
  state.error = undefined

  // Start elapsed timer
  taskTimers.value[match.id] = setInterval(() => {
    taskStates.value[match.id].elapsed++
  }, 1000)

  try {
    const res = await $fetch<{ task_id: string }>(`/predict/${match.id}`, {
      baseURL: config.public.apiBase,
      method: 'POST',
      query: { backtest: true },
    })

    state.task_id = res.task_id
    state.status = 'processing'
    startPolling(match.id, res.task_id)
  } catch {
    state.status = 'error'
    state.error = 'Gagal memulai backtest'
    clearInterval(taskTimers.value[match.id])
  }
}

function startPolling(matchId: number, taskId: string) {
  taskPollers.value[matchId] = setInterval(async () => {
    try {
      const res = await $fetch<{ status: string; error?: string }>(
        `/predict/task/${taskId}`,
        { baseURL: config.public.apiBase }
      )

      if (res.status === 'done') {
        taskStates.value[matchId].status = 'done'
        stopPolling(matchId)
      } else if (res.status === 'error' || res.status === 'failed') {
        taskStates.value[matchId].status = 'error'
        taskStates.value[matchId].error = res.error ?? 'Terjadi kesalahan'
        stopPolling(matchId)
      }
    } catch {
      // lanjut polling
    }
  }, 3000)
}

function stopPolling(matchId: number) {
  if (taskPollers.value[matchId]) {
    clearInterval(taskPollers.value[matchId])
    delete taskPollers.value[matchId]
  }
  if (taskTimers.value[matchId]) {
    clearInterval(taskTimers.value[matchId])
    delete taskTimers.value[matchId]
  }
}

onUnmounted(() => {
  Object.keys(taskPollers.value).forEach(id => stopPolling(Number(id)))
})

// ─── Summary tab ─────────────────────────────────────────────────────────────

const {
  data: summary,
  pending: summaryPending,
  refresh: refreshSummary,
} = useAsyncData<BacktestSummary | null>(
  'backtest-summary',
  () =>
    $fetch('/predict/backtest/summary', {
      baseURL: config.public.apiBase,
      query: { league: selectedLeague.value || undefined },
    }).catch(() => null),
  { server: false, default: () => null }
)

watch(selectedLeague, () => refreshSummary())

// Expanded rows
const expandedRows = ref<Set<number>>(new Set())

function toggleRow(id: number) {
  if (expandedRows.value.has(id)) {
    expandedRows.value.delete(id)
  } else {
    expandedRows.value.add(id)
  }
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function formatDate(dateStr: string) {
  const d = new Date(dateStr)
  const day = ['Min', 'Sen', 'Sel', 'Rab', 'Kam', 'Jum', 'Sab'][d.getDay()]
  const mon = ['Jan', 'Feb', 'Mar', 'Apr', 'Mei', 'Jun', 'Jul', 'Ags', 'Sep', 'Okt', 'Nov', 'Des'][d.getMonth()]
  return `${day}, ${d.getDate()} ${mon}`
}

function formatElapsed(sec: number) {
  if (sec < 60) return `${sec}d`
  return `${Math.floor(sec / 60)}m ${sec % 60}d`
}

const MARKET_LABELS: Record<string, string> = {
  '1x2': '1X2',
  asian_handicap: 'Asian HDP',
  over_under: 'Over/Under',
  btts: 'BTTS',
  eu_handicap: 'EU HDP',
}

function barColor(acc: number) {
  if (acc >= 60) return 'bg-green-500'
  if (acc >= 45) return 'bg-amber-400'
  return 'bg-red-500'
}

function accuracyColor(acc: number) {
  if (acc >= 60) return 'text-green-600'
  if (acc >= 45) return 'text-amber-500'
  return 'text-red-500'
}

// Summary overview cards
const overviewCards = computed(() => {
  if (!summary.value) return []
  const s = summary.value
  return [
    { label: 'Total Backtest', value: s.total, sub: 'pertandingan' },
    { label: 'Benar', value: s.correct, sub: 'prediksi' },
    {
      label: 'Akurasi',
      value: `${s.accuracy.toFixed(1)}%`,
      sub: 'keseluruhan',
      color: accuracyColor(s.accuracy),
    },
  ]
})
</script>

<template>
  <div class="min-h-screen">
    <PageHeader
      title="Backtest"
      subtitle="Jalankan dan evaluasi prediksi pada pertandingan yang sudah selesai"
    />

    <div class="p-8 space-y-6">
      <!-- Filter bar -->
      <div class="flex flex-wrap items-center gap-3">
        <!-- League selector -->
        <select
          v-model="selectedLeague"
          class="h-9 rounded-lg border border-border bg-card text-sm px-3 pr-8 text-foreground focus:outline-none focus:ring-1 focus:ring-ring min-w-[160px]"
        >
          <option value="">Semua Liga</option>
          <option
            v-for="league in flatLeagues"
            :key="league.id"
            :value="league.id"
          >
            {{ league.name }}
          </option>
        </select>

        <!-- Tab switcher -->
        <div class="flex rounded-lg border border-border bg-card p-0.5 gap-0.5">
          <button
            :class="[
              'px-4 h-8 rounded-md text-sm font-medium transition-colors flex items-center gap-1.5',
              activeTab === 'candidates'
                ? 'bg-[hsl(var(--coral))/10] text-[hsl(var(--coral))]'
                : 'text-muted-foreground hover:text-foreground',
            ]"
            @click="activeTab = 'candidates'"
          >
            <FlaskConical class="w-3.5 h-3.5" />
            Kandidat
          </button>
          <button
            :class="[
              'px-4 h-8 rounded-md text-sm font-medium transition-colors flex items-center gap-1.5',
              activeTab === 'summary'
                ? 'bg-[hsl(var(--coral))/10] text-[hsl(var(--coral))]'
                : 'text-muted-foreground hover:text-foreground',
            ]"
            @click="activeTab = 'summary'"
          >
            <BarChart3 class="w-3.5 h-3.5" />
            Ringkasan
          </button>
        </div>

        <!-- Spacer -->
        <div class="flex-1" />

        <!-- Include done toggle (candidates only) -->
        <label
          v-if="activeTab === 'candidates'"
          class="flex items-center gap-2 text-sm text-muted-foreground cursor-pointer select-none"
        >
          <button
            type="button"
            role="switch"
            :aria-checked="includeDone"
            :class="[
              'relative inline-flex h-5 w-9 items-center rounded-full transition-colors',
              includeDone ? 'bg-[hsl(var(--coral))]' : 'bg-muted',
            ]"
            @click="includeDone = !includeDone"
          >
            <span
              :class="[
                'absolute inline-block h-3.5 w-3.5 rounded-full bg-white transition-transform shadow',
                includeDone ? 'translate-x-4' : 'translate-x-0.5',
              ]"
            />
          </button>
          Tampilkan yang sudah dibacktest
        </label>
      </div>

      <!-- ── TAB: KANDIDAT ─────────────────────────────────────────────────── -->
      <div v-if="activeTab === 'candidates'">
        <!-- Loading skeleton -->
        <div v-if="candidatesPending" class="space-y-2">
          <div
            v-for="i in 5"
            :key="i"
            class="bg-card rounded-xl border border-border p-4 animate-pulse"
          >
            <div class="flex items-center gap-3">
              <div class="h-4 w-16 rounded bg-muted" />
              <div class="h-4 flex-1 rounded bg-muted" />
              <div class="h-4 w-24 rounded bg-muted" />
              <div class="h-7 w-24 rounded-lg bg-muted" />
            </div>
          </div>
        </div>

        <!-- Empty state -->
        <div
          v-else-if="!candidates?.length"
          class="bg-card rounded-2xl border border-border p-12 text-center"
        >
          <FlaskConical class="w-10 h-10 text-muted-foreground mx-auto mb-3" />
          <p class="text-muted-foreground text-sm">
            Tidak ada kandidat untuk liga ini
          </p>
        </div>

        <!-- Candidate list -->
        <div v-else class="space-y-2">
          <div
            v-for="match in candidates"
            :key="match.id"
            class="bg-card rounded-xl border border-border px-4 py-3 flex items-center gap-3 hover:border-border/80 transition-colors"
          >
            <!-- League badge -->
            <span
              class="text-xs font-medium bg-muted text-muted-foreground px-2 py-0.5 rounded-full shrink-0 hidden sm:block"
            >
              {{ match.league }}
            </span>

            <!-- Teams -->
            <div class="flex-1 min-w-0">
              <span class="text-sm font-semibold text-foreground">
                {{ match.home_team }}
              </span>
              <span class="text-xs text-muted-foreground mx-1.5">vs</span>
              <span class="text-sm font-semibold text-foreground">
                {{ match.away_team }}
              </span>
            </div>

            <!-- Date -->
            <span class="text-xs text-muted-foreground shrink-0">
              {{ formatDate(match.match_date) }}
            </span>

            <!-- Already done badge -->
            <span
              v-if="match.has_prediction"
              class="text-xs bg-muted text-muted-foreground px-2 py-0.5 rounded-full shrink-0"
            >
              Sudah
            </span>

            <!-- Action button / state -->
            <div class="shrink-0 w-32 flex justify-end">
              <!-- Idle -->
              <button
                v-if="getTask(match.id).status === 'idle'"
                class="h-7 px-3 rounded-lg text-xs font-medium bg-[hsl(var(--coral))/10] text-[hsl(var(--coral))] hover:bg-[hsl(var(--coral))/20] transition-colors flex items-center gap-1.5"
                @click="runBacktest(match)"
              >
                Backtest
                <ChevronRight class="w-3 h-3" />
              </button>

              <!-- Pending / Processing -->
              <div
                v-else-if="
                  getTask(match.id).status === 'pending' ||
                  getTask(match.id).status === 'processing'
                "
                class="flex items-center gap-1.5 text-xs text-muted-foreground"
              >
                <Loader2 class="w-3.5 h-3.5 animate-spin" />
                <span>
                  {{ formatElapsed(getTask(match.id).elapsed) }}
                </span>
              </div>

              <!-- Done -->
              <div
                v-else-if="getTask(match.id).status === 'done'"
                class="flex items-center gap-1 text-xs text-green-600 font-medium"
              >
                <CheckCircle2 class="w-3.5 h-3.5" />
                Selesai
              </div>

              <!-- Error -->
              <div
                v-else-if="getTask(match.id).status === 'error'"
                class="flex items-center gap-1 text-xs text-red-500 font-medium"
                :title="getTask(match.id).error"
              >
                <XCircle class="w-3.5 h-3.5" />
                Gagal
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- ── TAB: RINGKASAN ────────────────────────────────────────────────── -->
      <div v-else-if="activeTab === 'summary'">
        <!-- Loading -->
        <div v-if="summaryPending" class="space-y-6">
          <div class="grid grid-cols-3 gap-4">
            <div
              v-for="i in 3"
              :key="i"
              class="bg-card rounded-2xl border border-border p-5 animate-pulse space-y-2"
            >
              <div class="h-3 w-24 rounded bg-muted" />
              <div class="h-8 w-16 rounded bg-muted" />
            </div>
          </div>
        </div>

        <!-- Empty -->
        <div
          v-else-if="!summary || summary.total === 0"
          class="bg-card rounded-2xl border border-border p-12 text-center"
        >
          <BarChart3 class="w-10 h-10 text-muted-foreground mx-auto mb-3" />
          <p class="text-muted-foreground text-sm">
            Belum ada data backtest — jalankan backtest di tab Kandidat
          </p>
        </div>

        <div v-else class="space-y-6">
          <!-- Overview cards -->
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <div
              v-for="card in overviewCards"
              :key="card.label"
              class="bg-card rounded-2xl border border-border p-5"
            >
              <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-1">
                {{ card.label }}
              </p>
              <p :class="['text-3xl font-bold', card.color ?? 'text-foreground']">
                {{ card.value }}
              </p>
              <p class="text-xs text-muted-foreground mt-0.5">{{ card.sub }}</p>
            </div>
          </div>

          <!-- Market breakdown -->
          <div class="bg-card rounded-2xl border border-border p-5">
            <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground mb-4">
              Per Market
            </p>
            <div class="space-y-3">
              <div
                v-for="(stat, market) in summary.by_market"
                :key="market"
                class="grid grid-cols-[120px_1fr_80px_56px] items-center gap-3"
              >
                <span class="text-sm font-medium text-foreground">
                  {{ MARKET_LABELS[market] ?? market }}
                </span>
                <div class="flex items-center gap-2">
                  <div class="flex-1 h-2 rounded-full bg-muted overflow-hidden">
                    <div
                      :class="['h-full rounded-full transition-all', barColor(stat.accuracy)]"
                      :style="{ width: `${Math.min(stat.accuracy, 100)}%` }"
                    />
                  </div>
                </div>
                <span class="text-xs text-muted-foreground text-right">
                  {{ stat.correct }}/{{ stat.total }}
                </span>
                <span
                  :class="['text-sm font-semibold text-right', accuracyColor(stat.accuracy)]"
                >
                  {{ stat.accuracy.toFixed(0) }}%
                </span>
              </div>
            </div>
          </div>

          <!-- Match-by-match table -->
          <div class="bg-card rounded-2xl border border-border overflow-hidden">
            <div class="px-5 py-4 border-b border-border">
              <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                Per Pertandingan
              </p>
            </div>

            <div class="divide-y divide-border">
              <div
                v-for="m in summary.matches"
                :key="m.id"
              >
                <!-- Row header -->
                <button
                  type="button"
                  class="w-full flex items-center gap-3 px-5 py-3 hover:bg-muted/40 transition-colors text-left"
                  @click="toggleRow(m.id)"
                >
                  <component
                    :is="expandedRows.has(m.id) ? ChevronDown : ChevronRight"
                    class="w-4 h-4 text-muted-foreground shrink-0"
                  />

                  <span class="text-sm font-medium text-foreground flex-1 min-w-0 truncate">
                    {{ m.home_team }} vs {{ m.away_team }}
                  </span>

                  <span class="text-xs text-muted-foreground shrink-0">
                    {{ formatDate(m.match_date) }}
                  </span>

                  <!-- Correctness chips -->
                  <div class="flex items-center gap-1.5 shrink-0">
                    <template v-for="pred in m.predictions" :key="pred.type">
                      <span
                        v-if="pred.correct === true"
                        class="w-5 h-5 rounded-full bg-green-100 text-green-600 flex items-center justify-center text-[10px] font-bold"
                        :title="`${MARKET_LABELS[pred.type] ?? pred.type}: Benar`"
                      >
                        ✓
                      </span>
                      <span
                        v-else-if="pred.correct === false"
                        class="w-5 h-5 rounded-full bg-red-100 text-red-500 flex items-center justify-center text-[10px] font-bold"
                        :title="`${MARKET_LABELS[pred.type] ?? pred.type}: Salah`"
                      >
                        ✗
                      </span>
                      <span
                        v-else
                        class="w-5 h-5 rounded-full bg-muted text-muted-foreground flex items-center justify-center text-[10px]"
                        :title="`${MARKET_LABELS[pred.type] ?? pred.type}: N/A`"
                      >
                        –
                      </span>
                    </template>
                  </div>
                </button>

                <!-- Expanded detail -->
                <div
                  v-if="expandedRows.has(m.id)"
                  class="px-5 pb-4 pt-1 bg-muted/20"
                >
                  <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                    <div
                      v-for="pred in m.predictions"
                      :key="pred.type"
                      class="flex items-center justify-between bg-card rounded-lg border border-border px-3 py-2 text-sm"
                    >
                      <div class="flex items-center gap-2">
                        <span class="text-xs font-semibold text-muted-foreground uppercase">
                          {{ MARKET_LABELS[pred.type] ?? pred.type }}
                        </span>
                        <span class="text-foreground">{{ pred.prediction }}</span>
                      </div>
                      <span
                        v-if="pred.correct === true"
                        class="text-xs font-semibold text-green-600"
                      >
                        Benar
                      </span>
                      <span
                        v-else-if="pred.correct === false"
                        class="text-xs font-semibold text-red-500"
                      >
                        Salah
                      </span>
                      <span v-else class="text-xs text-muted-foreground">N/A</span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
