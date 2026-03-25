<script setup lang="ts">
import { TrendingUp, CheckCircle2, XCircle, Flame, Filter, ExternalLink } from 'lucide-vue-next'

const config = useRuntimeConfig()
const router = useRouter()

// ─── Types ────────────────────────────────────────────────────────────────────
interface ValueBet {
  match_id: number
  home_team: string
  away_team: string
  league: string
  match_date: string | null
  status: 'scheduled' | 'finished' | string
  home_score: number | null
  away_score: number | null
  type: string
  value: string
  confidence: number | null
  implied_prob: number | null
  edge_pct: number | null
  model_prob: number | null
}

// ─── Filters ──────────────────────────────────────────────────────────────────
const statusFilter = ref<'all' | 'scheduled' | 'finished'>('all')
const minEdge = ref(7)

// ─── Fetch ────────────────────────────────────────────────────────────────────
const items = ref<ValueBet[]>([])
const total = ref(0)
const loading = ref(false)

async function fetchValueBets() {
  loading.value = true
  try {
    const data = await $fetch<{ total: number; items: ValueBet[] }>('/value-bets', {
      baseURL: config.public.apiBase,
      query: {
        status: statusFilter.value,
        min_edge: minEdge.value / 100,
        limit: 200,
      },
    })
    items.value = data.items ?? []
    total.value = data.total ?? 0
  } catch {
    items.value = []
  } finally {
    loading.value = false
  }
}

await fetchValueBets()

watch([statusFilter, minEdge], fetchValueBets)

// ─── Helpers ──────────────────────────────────────────────────────────────────
const TYPE_LABELS: Record<string, string> = {
  '1x2': '1X2',
  asian_handicap: 'AH',
  over_under: 'O/U',
  btts: 'BTTS',
  eu_handicap: 'EU HDP',
}

function typeLabel(t: string) { return TYPE_LABELS[t] ?? t }

function formatDate(d: string | null): string {
  if (!d) return '—'
  try {
    return new Date(d).toLocaleDateString('id-ID', {
      day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
    })
  } catch { return d }
}

function edgeBadgeClass(edge: number | null): string {
  if (edge == null) return 'bg-muted text-muted-foreground'
  if (edge >= 20) return 'bg-green-500/20 text-green-400 border border-green-500/30'
  if (edge >= 10) return 'bg-amber-500/20 text-amber-400 border border-amber-500/30'
  return 'bg-sky-500/20 text-sky-400 border border-sky-500/30'
}

function edgeFlameCount(edge: number | null): number {
  if (edge == null) return 0
  if (edge >= 25) return 3
  if (edge >= 15) return 2
  if (edge >= 7) return 1
  return 0
}

function resultClass(item: ValueBet): string {
  if (item.status !== 'finished' || item.home_score == null) return ''
  // Simplified result check based on value
  return ''
}

// Stats summary
const scheduled = computed(() => items.value.filter(i => i.status === 'scheduled'))
const finished = computed(() => items.value.filter(i => i.status === 'finished'))
const avgEdge = computed(() => {
  const valid = items.value.filter(i => i.edge_pct != null)
  if (!valid.length) return null
  return (valid.reduce((s, i) => s + (i.edge_pct ?? 0), 0) / valid.length).toFixed(1)
})
const topLeagues = computed(() => {
  const map = new Map<string, number>()
  for (const i of items.value) map.set(i.league, (map.get(i.league) ?? 0) + 1)
  return [...map.entries()].sort((a, b) => b[1] - a[1]).slice(0, 5)
})

// Group by league for display
const grouped = computed(() => {
  const map = new Map<string, ValueBet[]>()
  for (const item of items.value) {
    if (!map.has(item.league)) map.set(item.league, [])
    map.get(item.league)!.push(item)
  }
  // Sort leagues by count desc
  return [...map.entries()]
    .sort((a, b) => b[1].length - a[1].length)
    .map(([league, bets]) => ({ league, bets }))
})
</script>

<template>
  <div class="min-h-screen bg-background">
    <PageHeader title="Value Bets" subtitle="Prediksi dengan edge positif vs implied probability" />

    <div class="p-6 space-y-6">

      <!-- ── Summary cards ── -->
      <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
        <div class="bg-card rounded-2xl border border-border p-5">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Total Value Bets</p>
          <p class="text-4xl font-bold text-foreground mt-3 tabular-nums">{{ total.toLocaleString('id-ID') }}</p>
          <p class="text-xs text-muted-foreground mt-2">edge ≥ {{ minEdge }}%</p>
        </div>
        <div class="bg-card rounded-2xl border border-border p-5">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Upcoming</p>
          <p class="text-4xl font-bold text-green-400 mt-3 tabular-nums">{{ scheduled.length }}</p>
          <p class="text-xs text-muted-foreground mt-2">belum dimainkan</p>
        </div>
        <div class="bg-card rounded-2xl border border-border p-5">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Sudah Selesai</p>
          <p class="text-4xl font-bold text-foreground mt-3 tabular-nums">{{ finished.length }}</p>
          <p class="text-xs text-muted-foreground mt-2">historical</p>
        </div>
        <div class="bg-card rounded-2xl border border-border p-5">
          <p class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Rata-rata Edge</p>
          <p class="text-4xl font-bold text-amber-400 mt-3 tabular-nums">{{ avgEdge ?? '—' }}%</p>
          <p class="text-xs text-muted-foreground mt-2">dari semua value bet</p>
        </div>
      </div>

      <!-- ── Filters ── -->
      <div class="bg-card rounded-2xl border border-border p-4 flex flex-wrap items-center gap-4">
        <Filter class="w-4 h-4 text-muted-foreground shrink-0" />

        <!-- Status filter -->
        <div class="flex items-center gap-1 rounded-lg bg-muted p-1">
          <button
            v-for="opt in [['all','Semua'],['scheduled','Upcoming'],['finished','Selesai']]"
            :key="opt[0]"
            :class="[
              'px-3 py-1.5 rounded-md text-sm font-medium transition-colors',
              statusFilter === opt[0]
                ? 'bg-card text-foreground shadow-sm'
                : 'text-muted-foreground hover:text-foreground'
            ]"
            @click="statusFilter = opt[0] as any"
          >
            {{ opt[1] }}
          </button>
        </div>

        <!-- Min edge slider -->
        <div class="flex items-center gap-3">
          <label class="text-sm text-muted-foreground whitespace-nowrap">Min edge:</label>
          <input
            v-model.number="minEdge"
            type="range" min="0" max="30" step="1"
            class="w-28 accent-[#5478FF]"
          />
          <span class="text-sm font-semibold tabular-nums w-10">{{ minEdge }}%</span>
        </div>

        <div class="ml-auto text-sm text-muted-foreground">
          <span v-if="loading">Memuat...</span>
          <span v-else>{{ items.length }} bets ditampilkan</span>
        </div>
      </div>

      <!-- ── No data ── -->
      <div v-if="!loading && !items.length" class="bg-card rounded-2xl border border-border p-16 text-center text-muted-foreground">
        <TrendingUp class="w-10 h-10 mx-auto mb-3 opacity-40" />
        <p>Tidak ada value bet dengan kriteria ini</p>
        <p class="text-xs mt-2">Coba kurangi min edge atau ubah filter status</p>
      </div>

      <!-- ── Grouped by league ── -->
      <div v-else class="space-y-4">
        <div
          v-for="group in grouped"
          :key="group.league"
          class="bg-card rounded-2xl border border-border overflow-hidden"
        >
          <!-- League header -->
          <div class="px-5 py-3 border-b border-border bg-muted/20 flex items-center justify-between">
            <div class="flex items-center gap-2">
              <h3 class="font-semibold text-foreground">{{ group.league }}</h3>
              <span class="text-xs bg-muted text-muted-foreground px-2 py-0.5 rounded-full tabular-nums">
                {{ group.bets.length }}
              </span>
            </div>
          </div>

          <!-- Bets table -->
          <div class="overflow-x-auto">
            <table class="w-full text-sm">
              <thead>
                <tr class="text-xs font-semibold uppercase tracking-wider text-muted-foreground bg-muted/10">
                  <th class="text-left px-5 py-2.5">Pertandingan</th>
                  <th class="text-left px-4 py-2.5 hidden lg:table-cell">Tanggal</th>
                  <th class="text-center px-4 py-2.5">Market</th>
                  <th class="text-center px-4 py-2.5">Pilihan</th>
                  <th class="text-center px-4 py-2.5">Model</th>
                  <th class="text-center px-4 py-2.5">Implied</th>
                  <th class="text-center px-4 py-2.5">Edge</th>
                  <th class="text-center px-4 py-2.5 hidden md:table-cell">Status</th>
                  <th class="text-center px-4 py-2.5 hidden md:table-cell">Skor</th>
                  <th class="px-3 py-2.5 w-10" />
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <tr
                  v-for="bet in group.bets"
                  :key="`${bet.match_id}-${bet.type}`"
                  class="hover:bg-muted/20 transition-colors cursor-pointer"
                  @click="router.push(`/matches/${bet.match_id}`)"
                >
                  <!-- Match -->
                  <td class="px-5 py-3">
                    <div class="font-medium text-foreground truncate max-w-[200px]" :title="`${bet.home_team} vs ${bet.away_team}`">
                      {{ bet.home_team }} <span class="text-muted-foreground font-normal">vs</span> {{ bet.away_team }}
                    </div>
                  </td>

                  <!-- Date -->
                  <td class="px-4 py-3 text-xs text-muted-foreground tabular-nums whitespace-nowrap hidden lg:table-cell">
                    {{ formatDate(bet.match_date) }}
                  </td>

                  <!-- Market type -->
                  <td class="px-4 py-3 text-center">
                    <span class="px-2 py-0.5 rounded bg-muted text-xs font-medium text-foreground">
                      {{ typeLabel(bet.type) }}
                    </span>
                  </td>

                  <!-- Value/selection -->
                  <td class="px-4 py-3 text-center font-semibold text-foreground text-sm">
                    {{ bet.value }}
                  </td>

                  <!-- Model prob -->
                  <td class="px-4 py-3 text-center tabular-nums text-sm font-semibold text-foreground">
                    {{ bet.model_prob != null ? `${bet.model_prob.toFixed(0)}%` : '—' }}
                  </td>

                  <!-- Implied prob -->
                  <td class="px-4 py-3 text-center tabular-nums text-sm text-muted-foreground">
                    {{ bet.implied_prob != null ? `${(bet.implied_prob * 100).toFixed(0)}%` : '—' }}
                  </td>

                  <!-- Edge badge -->
                  <td class="px-4 py-3 text-center">
                    <div class="flex items-center justify-center gap-1">
                      <span :class="['px-2 py-0.5 rounded text-xs font-bold tabular-nums', edgeBadgeClass(bet.edge_pct)]">
                        +{{ bet.edge_pct != null ? bet.edge_pct.toFixed(1) : '?' }}%
                      </span>
                      <span v-if="edgeFlameCount(bet.edge_pct) > 0" class="text-xs">
                        {{ '🔥'.repeat(edgeFlameCount(bet.edge_pct)) }}
                      </span>
                    </div>
                  </td>

                  <!-- Status -->
                  <td class="px-4 py-3 text-center hidden md:table-cell">
                    <span
                      :class="[
                        'px-2 py-0.5 rounded text-xs font-medium',
                        bet.status === 'scheduled' ? 'bg-sky-500/15 text-sky-400' : 'bg-muted text-muted-foreground'
                      ]"
                    >
                      {{ bet.status === 'scheduled' ? 'Upcoming' : 'Selesai' }}
                    </span>
                  </td>

                  <!-- Score -->
                  <td class="px-4 py-3 text-center text-sm font-mono tabular-nums hidden md:table-cell">
                    <span v-if="bet.home_score != null" class="font-semibold text-foreground">
                      {{ bet.home_score }}–{{ bet.away_score }}
                    </span>
                    <span v-else class="text-muted-foreground">—</span>
                  </td>

                  <!-- Link -->
                  <td class="px-3 py-3 text-center">
                    <ExternalLink class="w-3.5 h-3.5 text-muted-foreground" />
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

    </div>
  </div>
</template>
