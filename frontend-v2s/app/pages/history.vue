<script setup lang="ts">
import { ChevronDown, ChevronRight, ExternalLink, PlayCircle, Loader2 } from 'lucide-vue-next'

const config = useRuntimeConfig()
const router = useRouter()

// --- Types ---
interface BestBet {
  market: string
  selection: string
  line?: number | null
  confidence: number | null
  net_expected_value?: number | null
  independent_contract?: boolean
}

interface MatchItem {
  id: number
  home_team: string
  away_team: string
  league: string
  match_date: string
  status: string
  best_bet?: BestBet | null
}

interface DateGroup {
  date: string
  count: number
  matches: MatchItem[]
}

// --- State ---
const days = ref(7)
const dayOptions = [7, 14, 30]
const groups = ref<DateGroup[]>([])
const historyPending = ref(false)
const openGroups = ref<Set<string>>(new Set())

// --- Fetch history ---
async function fetchHistory() {
  historyPending.value = true
  try {
    const data = await $fetch<DateGroup[]>('/predictions/history', {
      baseURL: config.public.apiBase,
      query: { days: days.value },
    })
    groups.value = data ?? []

    // Open first group by default
    openGroups.value = new Set()
    if (data?.length) openGroups.value.add(data[0]!.date)
  } catch (_) {
    groups.value = []
  } finally {
    historyPending.value = false
  }
}

watch(days, fetchHistory, { immediate: true })

function toggleGroup(date: string) {
  if (openGroups.value.has(date)) {
    openGroups.value.delete(date)
  } else {
    openGroups.value.add(date)
  }
}

// --- Batch predict today ---
const queueRunning = ref(false)
const queueProgress = ref(0)
const queueTotal = ref(0)
let pollTimer: ReturnType<typeof setInterval> | null = null

async function enqueueToday() {
  if (queueRunning.value) return

  // Gather today's match IDs
  const today = new Date().toISOString().slice(0, 10)
  const todayGroup = groups.value.find(g => g.date === today)
  const matchIds = todayGroup?.matches.map(m => m.id) ?? []

  if (!matchIds.length) return

  try {
    await $fetch('/queue/enqueue', {
      baseURL: config.public.apiBase,
      method: 'POST',
      body: { match_ids: matchIds },
    })
    queueTotal.value = matchIds.length
    queueProgress.value = 0
    queueRunning.value = true
    startPolling()
  } catch (_) {}
}

function startPolling() {
  pollTimer = setInterval(async () => {
    try {
      const status = await $fetch<{ completed: number; total: number; running: boolean }>(
        '/queue/status',
        { baseURL: config.public.apiBase },
      )
      queueProgress.value = status.completed
      queueTotal.value = status.total
      if (!status.running) {
        stopPolling()
        await fetchHistory()
      }
    } catch (_) {
      stopPolling()
    }
  }, 3000)
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  queueRunning.value = false
}

onUnmounted(stopPolling)

// --- Helpers ---
function formatDate(dateStr: string): string {
  try {
    const d = new Date(dateStr)
    return d.toLocaleDateString('id-ID', {
      weekday: 'long',
      day: 'numeric',
      month: 'long',
      year: 'numeric',
    })
  } catch {
    return dateStr
  }
}

function formatTime(dateStr: string): string {
  try {
    const d = new Date(dateStr)
    return d.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit' })
  } catch {
    return ''
  }
}

function marketLabel(bet: BestBet): string {
  const market = bet.market.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase())
  const line = bet.line != null && !bet.independent_contract ? ` ${bet.line > 0 ? '+' : ''}${bet.line}` : ''
  return `${market}: ${bet.selection}${line}`
}

function confidencePct(conf: number | null): number {
  if (conf == null) return 0
  return conf > 1 ? Math.round(conf) : Math.round(conf * 100)
}

function confBarClass(conf: number | null): string {
  const pct = confidencePct(conf)
  if (pct >= 70) return 'bg-green-400'
  if (pct >= 55) return 'bg-amber-400'
  return 'bg-red-400'
}

function confTextClass(conf: number | null): string {
  const pct = confidencePct(conf)
  if (pct >= 70) return 'text-green-500'
  if (pct >= 55) return 'text-amber-500'
  return 'text-red-400'
}

function isToday(dateStr: string): boolean {
  const today = new Date().toISOString().slice(0, 10)
  return dateStr === today
}

const totalToday = computed(() => {
  const today = new Date().toISOString().slice(0, 10)
  return groups.value.find(g => g.date === today)?.matches.length ?? 0
})

const progressPct = computed(() =>
  queueTotal.value ? Math.round((queueProgress.value / queueTotal.value) * 100) : 0,
)
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader eyebrow="Analysis" title="Riwayat Prediksi" subtitle="Audit seluruh prediksi yang telah dijalankan" />

    <div class="space-y-6 p-4 sm:p-6 lg:p-8">
      <!-- Toolbar -->
      <div class="flex flex-wrap items-center justify-between gap-4">
        <!-- Day filter pills -->
        <div class="flex items-center gap-2">
          <span class="text-xs font-semibold uppercase tracking-wider text-muted-foreground mr-1">
            Periode
          </span>
          <button
            v-for="d in dayOptions"
            :key="d"
            :class="[
              'px-3 py-1.5 rounded-full text-sm font-medium transition-colors',
              days === d
                ? 'bg-primary text-white'
                : 'bg-muted text-muted-foreground hover:bg-muted/80',
            ]"
            @click="days = d"
          >
            {{ d }} Hari
          </button>
        </div>

        <!-- Generate today button -->
        <button
          :disabled="queueRunning || !totalToday"
          :class="[
            'flex items-center gap-2 px-4 py-2 rounded-lg text-sm font-medium transition-colors',
            queueRunning || !totalToday
              ? 'bg-muted text-muted-foreground cursor-not-allowed'
              : 'bg-primary/10 text-primary hover:bg-primary/15',
          ]"
          @click="enqueueToday"
        >
          <Loader2 v-if="queueRunning" class="w-4 h-4 animate-spin" />
          <PlayCircle v-else class="w-4 h-4" />
          Generate Hari Ini
          <span v-if="totalToday" class="opacity-70">({{ totalToday }} match)</span>
        </button>
      </div>

      <!-- Queue progress bar -->
      <div v-if="queueRunning" class="bg-card rounded-2xl border border-border p-4 space-y-2">
        <div class="flex items-center justify-between text-sm">
          <span class="text-muted-foreground">Menjalankan prediksi...</span>
          <span class="font-medium tabular-nums">
            {{ queueProgress }}/{{ queueTotal }}
          </span>
        </div>
        <div class="h-2 bg-muted rounded-full overflow-hidden">
          <div
            class="h-full rounded-full bg-primary transition-all duration-500"
            :style="{ width: progressPct + '%' }"
          />
        </div>
      </div>

      <!-- Loading skeleton -->
      <div v-if="historyPending" class="space-y-4">
        <div v-for="i in 3" :key="i" class="bg-card rounded-2xl border border-border p-5 space-y-3">
          <Skeleton class="h-5 w-48" />
          <div v-for="j in 3" :key="j" class="flex items-center gap-4">
            <Skeleton class="h-4 w-24" />
            <Skeleton class="h-4 flex-1" />
            <Skeleton class="h-6 w-32 rounded-full" />
          </div>
        </div>
      </div>

      <!-- Empty state -->
      <div
        v-else-if="!groups.length"
        class="bg-card rounded-2xl border border-border p-12 text-center text-muted-foreground"
      >
        Belum ada prediksi dalam {{ days }} hari terakhir
      </div>

      <!-- Groups -->
      <div v-else class="space-y-4">
        <div
          v-for="group in groups"
          :key="group.date"
          class="bg-card rounded-2xl border border-border overflow-hidden"
        >
          <!-- Group header -->
          <button
            class="w-full flex items-center justify-between px-5 py-4 hover:bg-muted/20 transition-colors text-left"
            @click="toggleGroup(group.date)"
          >
            <div class="flex items-center gap-3">
              <span
                v-if="isToday(group.date)"
                class="rounded-full bg-primary/10 px-2 py-0.5 text-xs font-semibold text-primary"
              >
                Hari Ini
              </span>
              <span class="font-semibold text-foreground">
                {{ formatDate(group.date) }}
              </span>
              <span class="text-sm text-muted-foreground">
                {{ group.count }} prediksi
              </span>
            </div>
            <ChevronDown
              :class="[
                'w-4 h-4 text-muted-foreground transition-transform duration-200',
                openGroups.has(group.date) ? 'rotate-0' : '-rotate-90',
              ]"
            />
          </button>

          <!-- Match rows -->
          <div v-if="openGroups.has(group.date)" class="divide-y divide-border border-t border-border">
            <div
              v-for="match in group.matches"
              :key="match.id"
              class="flex items-center gap-4 px-5 py-3 hover:bg-muted/20 transition-colors group"
            >
              <!-- League -->
              <span class="text-xs text-muted-foreground w-28 shrink-0 truncate" :title="match.league">
                {{ match.league }}
              </span>

              <!-- Teams + time -->
              <div class="flex-1 min-w-0">
                <span class="font-medium text-foreground">
                  {{ match.home_team }}
                </span>
                <span class="mx-2 text-muted-foreground">vs</span>
                <span class="font-medium text-foreground">
                  {{ match.away_team }}
                </span>
                <span class="ml-2 text-xs text-muted-foreground tabular-nums">
                  {{ formatTime(match.match_date) }}
                </span>
              </div>

              <!-- Best bet chip -->
              <div v-if="match.best_bet" class="flex items-center gap-2 shrink-0">
                <span
                  class="px-2.5 py-1 rounded-full text-xs font-medium bg-muted text-foreground"
                >
                  {{ marketLabel(match.best_bet) }}
                </span>
                <!-- Mini confidence bar -->
                <span v-if="match.best_bet.net_expected_value != null" class="text-xs font-semibold text-primary tabular-nums" title="EV setelah buffer biaya">
                  EV {{ match.best_bet.net_expected_value >= 0 ? '+' : '' }}{{ (match.best_bet.net_expected_value * 100).toFixed(1) }}%
                </span>
                <div v-else-if="match.best_bet.confidence != null" class="flex items-center gap-1.5">
                  <div class="w-16 h-1.5 bg-muted rounded-full overflow-hidden">
                    <div
                      :class="['h-full rounded-full transition-all', confBarClass(match.best_bet.confidence)]"
                      :style="{ width: confidencePct(match.best_bet.confidence) + '%' }"
                    />
                  </div>
                  <span :class="['text-xs font-semibold tabular-nums w-8', confTextClass(match.best_bet.confidence)]">
                    {{ confidencePct(match.best_bet.confidence) }}%
                  </span>
                </div>
              </div>

              <span
                v-else
                class="text-xs text-muted-foreground shrink-0 italic"
              >
                Belum ada prediksi
              </span>

              <!-- Link to detail -->
              <button
                class="shrink-0 p-1 rounded-md text-muted-foreground hover:text-foreground hover:bg-muted transition-colors opacity-0 group-hover:opacity-100"
                :title="`Lihat detail ${match.home_team} vs ${match.away_team}`"
                @click="navigateTo(`/matches/${match.id}`, { open: { target: '_blank' } })"
              >
                <ExternalLink class="w-4 h-4" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
