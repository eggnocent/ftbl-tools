<script setup lang="ts">
import { ShoppingCart, ArrowRight, TrendingUp } from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'
import { getCompetitionTier } from '~/composables/useLeagues'

interface Prediction {
  type: string
  prediction: string
  line?: number | null
  confidence?: number
  is_value_bet?: boolean
}

interface Match {
  id: number
  home_team: string
  away_team: string
  match_date: string
  league: string
  status: string
  home_score?: number | null
  away_score?: number | null
  predictions?: Prediction[]
  best_bet?: { market: string; selection: string; line?: number | null; confidence: number; odds?: number | null } | null
}

const props = defineProps<{ match: Match }>()
const cartStore = useCartStore()
const inCart = computed(() => cartStore.isInCart(props.match.id))

function toggleCart() {
  cartStore.toggle({
    id: props.match.id,
    home_team: props.match.home_team,
    away_team: props.match.away_team,
    league: props.match.league,
    match_date: props.match.match_date,
    status: props.match.status,
  })
}

function formatDate(iso: string) {
  if (!iso) return 'TBA'
  const d = new Date(iso)
  return d.toLocaleDateString('id-ID', {
    weekday: 'short', day: 'numeric', month: 'short',
    hour: '2-digit', minute: '2-digit',
  })
}

const isLive   = computed(() => props.match.status === 'in_progress')
const isDone   = computed(() => props.match.status === 'finished')
const hasScore = computed(() => props.match.home_score != null && props.match.away_score != null)

const hasValueBet    = computed(() => props.match.predictions?.some(p => p.is_value_bet) ?? false)
const hasPredictions = computed(() => (props.match.predictions?.length ?? 0) > 0)

// Card accent class based on state
const cardAccentClass = computed(() => {
  if (isLive.value)       return 'border-l-[3px] border-l-[#FFDE42] shadow-[0_0_12px_rgba(255,222,66,0.15)]'
  if (hasValueBet.value)  return 'border-l-[3px] border-l-emerald-400'
  if (hasPredictions.value) return 'border-l-[3px] border-l-[#5478FF]/50'
  return 'border-l border-l-white/80'
})

// Best bet label
const bestBetLabel = computed(() => {
  const b = props.match.best_bet
  if (!b) return null
  const LABELS: Record<string, string> = {
    '1x2': '1X2', 'asian_handicap': 'AH', 'over_under': 'O/U',
    'btts': 'BTTS', 'eu_handicap': 'EH',
  }
  const mkt = LABELS[b.market] ?? b.market.toUpperCase()
  const line = b.line != null ? ` ${b.line > 0 ? '+' : ''}${b.line}` : ''
  const pct  = Math.round(b.confidence * 100)
  return { label: `${mkt}${line}`, selection: b.selection, confidence: pct }
})

const MARKET_ORDER = ['1x2', 'asian_handicap', 'over_under', 'btts', 'eu_handicap']
const preds = computed(() => {
  if (!props.match.predictions?.length) return []
  return [...props.match.predictions]
    .sort((a, b) => MARKET_ORDER.indexOf(a.type) - MARKET_ORDER.indexOf(b.type))
})

// Tier badge info
const tierConfig: Record<'A' | 'B' | 'C', { icon: string; color: string; label: string }> = {
  'A': { icon: '🟢', color: '#10b981', label: 'Premium' },
  'B': { icon: '🟡', color: '#f59e0b', label: 'Standard' },
  'C': { icon: '⚪', color: '#6b7280', label: 'Basic' },
}

const tierInfo = computed(() => {
  const tier = getCompetitionTier(props.match.league)
  return {
    tier,
    ...tierConfig[tier],
  }
})
</script>

<template>
  <div
    :class="[
      'bg-card border border-white/80 rounded-2xl p-4 flex flex-col gap-3 shadow-sm',
      'hover:shadow-lg hover:-translate-y-0.5 transition-all duration-150',
      cardAccentClass,
    ]"
  >
    <!-- Row 1: league + tier badge + date | status + cart -->
    <div class="flex items-start justify-between gap-2">
      <div class="min-w-0">
        <div class="flex items-center gap-1.5">
          <span class="inline-block px-2 py-0.5 rounded-md bg-muted text-[10px] font-bold uppercase tracking-wider text-muted-foreground truncate max-w-[100px]">
            {{ match.league }}
          </span>
          <span
            class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[9px] font-bold uppercase tracking-wide shrink-0 whitespace-nowrap"
            :style="{
              backgroundColor: tierInfo.color + '20',
              color: tierInfo.color,
              border: `1px solid ${tierInfo.color}40`,
            }"
            :title="`Tier ${tierInfo.tier} - ${tierInfo.label}`"
          >
            <span>{{ tierInfo.icon }}</span>
            <span>{{ tierInfo.tier }}</span>
          </span>
        </div>
        <p class="text-xs text-muted-foreground mt-1">{{ formatDate(match.match_date) }}</p>
      </div>
      <div class="flex items-center gap-1.5 shrink-0">
        <!-- Cart button -->
        <button
          :class="[
            'w-7 h-7 rounded-full flex items-center justify-center transition-all border text-xs font-bold',
            inCart
              ? 'text-[#111FA2] bg-[#FFDE42]/30 border-[#FFDE42] scale-110'
              : 'text-muted-foreground bg-muted border-border hover:border-[#5478FF] hover:text-[#5478FF]',
          ]"
          @click.prevent="toggleCart"
          :title="inCart ? 'Hapus dari keranjang' : 'Tambah ke keranjang'"
        >
          <ShoppingCart class="w-3 h-3" />
        </button>

        <!-- Status badge -->
        <span
          :class="[
            'px-2 py-0.5 rounded-md text-[10px] font-bold uppercase flex items-center gap-1',
            isLive ? 'bg-[#FFDE42] text-[#111FA2]' :
            isDone ? 'bg-muted text-muted-foreground' :
                     'bg-[#5478FF]/10 text-[#5478FF]',
          ]"
        >
          <!-- Live pulse dot -->
          <span v-if="isLive" class="relative flex h-1.5 w-1.5">
            <span class="animate-ping absolute inline-flex h-full w-full rounded-full bg-[#111FA2] opacity-75" />
            <span class="relative inline-flex rounded-full h-1.5 w-1.5 bg-[#111FA2]" />
          </span>
          {{ isLive ? 'Live' : isDone ? 'Selesai' : 'Upcoming' }}
        </span>
      </div>
    </div>

    <!-- Row 2: teams + score -->
    <div class="flex items-center justify-between gap-2">
      <span class="font-semibold text-sm text-foreground flex-1 leading-tight">{{ match.home_team }}</span>
      <span v-if="hasScore" class="text-lg font-bold text-foreground px-2 shrink-0 tabular-nums">
        {{ match.home_score }} – {{ match.away_score }}
      </span>
      <span v-else class="text-muted-foreground px-2 text-sm shrink-0">vs</span>
      <span class="font-semibold text-sm text-foreground flex-1 text-right leading-tight">{{ match.away_team }}</span>
    </div>

    <!-- Row 3: best bet highlight (if exists) -->
    <div
      v-if="bestBetLabel"
      :class="[
        'flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-xs',
        hasValueBet
          ? 'bg-emerald-50 border border-emerald-200 text-emerald-800'
          : 'bg-[#5478FF]/5 border border-[#5478FF]/15 text-[#111FA2]',
      ]"
    >
      <TrendingUp class="w-3.5 h-3.5 shrink-0" />
      <span class="font-bold">{{ bestBetLabel.label }}</span>
      <span class="text-muted-foreground">→</span>
      <span class="font-semibold flex-1 truncate">{{ bestBetLabel.selection }}</span>
      <span
        :class="[
          'shrink-0 font-bold tabular-nums',
          bestBetLabel.confidence >= 70 ? 'text-emerald-600' :
          bestBetLabel.confidence >= 63 ? 'text-[#5478FF]' : 'text-muted-foreground',
        ]"
      >
        {{ bestBetLabel.confidence }}%
      </span>
      <span
        v-if="hasValueBet"
        class="shrink-0 text-[8px] font-bold uppercase tracking-wide px-1 py-0.5 rounded bg-emerald-500 text-white leading-none"
      >
        VAL
      </span>
    </div>

    <!-- Row 4: predictions -->
    <div v-if="preds.length" class="flex flex-wrap gap-1.5 pb-3 border-b border-border">
      <PredictionBadge
        v-for="pred in preds"
        :key="pred.type"
        :type="pred.type"
        :prediction="pred.prediction"
        :line="pred.line"
        :confidence="pred.confidence"
        :is-value-bet="pred.is_value_bet"
      />
    </div>
    <div v-else class="pb-3 border-b border-border">
      <span class="text-xs text-muted-foreground/50 italic">Belum ada prediksi</span>
    </div>

    <!-- Row 5: actions -->
    <div class="flex items-center gap-2">
      <NuxtLink
        :to="`/matches/${match.id}`"
        class="flex-1 text-center text-xs font-semibold text-muted-foreground hover:text-[#5478FF] py-1.5 rounded-lg hover:bg-[#5478FF]/5 transition-colors flex items-center justify-center gap-1"
        @click.stop
      >
        Lihat Detail
        <ArrowRight class="w-3 h-3" />
      </NuxtLink>
    </div>
  </div>
</template>
