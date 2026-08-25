<script setup lang="ts">
import { CheckCircle2, XCircle, MinusCircle, Star } from 'lucide-vue-next'

interface BacktestMarket {
  predicted: string
  confidence?: number | null
  correct: boolean | null
  reasoning?: string | null
}

interface BacktestResult {
  actual_score: string
  actual_1x2: string
  actual_total: number
  actual_btts: boolean
  markets: Record<string, BacktestMarket>
  correct: number
  evaluable: number
  accuracy_pct: number | null
}

interface BestBet {
  market: string
  selection?: string
  line?: number | null
  confidence?: number | null
  odds?: number | null
}

const props = defineProps<{
  result: BacktestResult
  bestBet?: BestBet | null
}>()

const MARKET_ORDER = ['1x2', 'asian_handicap', 'over_under', 'btts', 'eu_handicap']
const TYPE_LABELS: Record<string, string> = {
  '1x2': '1X2',
  asian_handicap: 'Asian Handicap',
  over_under: 'Over/Under',
  btts: 'BTTS',
  eu_handicap: 'EU Handicap',
}

const sortedMarkets = computed(() =>
  MARKET_ORDER
    .filter(k => k in props.result.markets)
    .map(k => ({ key: k, label: TYPE_LABELS[k] ?? k, ...props.result.markets[k] }))
)

function badgeClass(correct: boolean | null) {
  if (correct === true)  return 'bg-emerald-100 text-emerald-700 border border-emerald-200'
  if (correct === false) return 'bg-rose-100 text-rose-700 border border-rose-200'
  return 'bg-muted text-muted-foreground border border-border'
}

function formatConf(v: number | null | undefined) {
  if (v == null) return '—'
  return `${Math.round((v > 1 ? v : v * 100))}%`
}
</script>

<template>
  <div class="bg-card rounded-2xl border border-border overflow-hidden">
    <!-- Header: skor aktual + summary -->
    <div class="px-5 py-4 bg-muted/30 border-b border-border">
      <div class="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
            Hasil Aktual
          </p>
          <p class="text-4xl font-extrabold tabular-nums tracking-tight">
            {{ result.actual_score }}
          </p>
          <div class="flex flex-wrap gap-2 mt-1.5">
            <span class="text-xs text-muted-foreground">
              1X2: <span class="font-semibold text-foreground">{{ result.actual_1x2 }}</span>
            </span>
            <span class="text-xs text-muted-foreground">
              Total: <span class="font-semibold text-foreground">{{ result.actual_total }}</span>
            </span>
            <span class="text-xs text-muted-foreground">
              BTTS: <span class="font-semibold text-foreground">{{ result.actual_btts ? 'Ya' : 'Tidak' }}</span>
            </span>
          </div>
        </div>

        <!-- Score circle -->
        <div class="text-center">
          <p
            :class="[
              'text-3xl font-extrabold',
              result.accuracy_pct != null && result.accuracy_pct >= 60
                ? 'text-emerald-500'
                : result.accuracy_pct != null && result.accuracy_pct >= 40
                  ? 'text-amber-500'
                  : 'text-rose-500',
            ]"
          >
            {{ result.correct }}/{{ result.evaluable }}
          </p>
          <p class="text-xs text-muted-foreground">
            {{ result.accuracy_pct != null ? `${result.accuracy_pct}%` : '—' }} benar
          </p>
        </div>
      </div>
    </div>

    <!-- Per-market rows -->
    <div class="divide-y divide-border">
      <div
        v-for="m in sortedMarkets"
        :key="m.key"
        :class="[
          'flex items-center justify-between gap-3 px-5 py-3',
          bestBet?.market === m.key ? 'bg-amber-50/60 dark:bg-amber-950/20' : '',
        ]"
      >
        <!-- Market label + best bet star -->
        <div class="flex items-center gap-1.5 w-28 shrink-0">
          <span class="text-xs font-semibold text-muted-foreground">{{ m.label }}</span>
          <Star
            v-if="bestBet?.market === m.key"
            class="w-3 h-3 text-amber-500 fill-amber-500 shrink-0"
          />
        </div>

        <!-- Prediction + confidence -->
        <div class="flex-1 min-w-0">
          <span class="text-sm font-medium capitalize text-foreground">{{ m.predicted }}</span>
          <span v-if="m.confidence" class="ml-2 text-xs text-muted-foreground tabular-nums">
            {{ formatConf(m.confidence) }}
          </span>
        </div>

        <!-- Result badge -->
        <span :class="['px-2.5 py-1 rounded-lg text-xs font-bold flex items-center gap-1.5 shrink-0', badgeClass(m.correct ?? null)]">
          <CheckCircle2 v-if="m.correct === true"  class="w-3.5 h-3.5" />
          <XCircle      v-else-if="m.correct === false" class="w-3.5 h-3.5" />
          <MinusCircle  v-else                          class="w-3.5 h-3.5" />
          {{ m.correct === true ? 'Benar' : m.correct === false ? 'Salah' : 'Push' }}
        </span>
      </div>
    </div>
  </div>
</template>
