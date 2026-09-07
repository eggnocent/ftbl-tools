<script setup lang="ts">
import { ArrowUpRight, CalendarDays, Clock3, Plus, ShoppingBag, Sparkles } from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'
import { useFlatLeagues } from '~/composables/useLeagues'
import type { Match } from '~/composables/useMatches'

const props = defineProps<{ match: Match }>()
const cartStore = useCartStore()
const leagues = useFlatLeagues()

const inCart = computed(() => cartStore.isInCart(props.match.id))
const isLive = computed(() => props.match.status === 'in_progress')
const isDone = computed(() => props.match.status === 'finished')
const hasScore = computed(() => props.match.home_score != null && props.match.away_score != null)
const hasValueBet = computed(() => props.match.predictions?.some(prediction => prediction.is_value_bet) ?? false)

const tier = computed(() => leagues.value.find(league => league.name === props.match.league)?.tier)
const tierTone = computed(() => tier.value === 'A' ? 'success' : tier.value === 'B' ? 'warning' : 'neutral')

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

const matchDate = computed(() => {
  if (!props.match.match_date) return { date: 'TBA', time: '—' }
  const value = new Date(props.match.match_date)
  return {
    date: value.toLocaleDateString('id-ID', { weekday: 'short', day: 'numeric', month: 'short' }),
    time: value.toLocaleTimeString('id-ID', { hour: '2-digit', minute: '2-digit' }),
  }
})

const bestBet = computed(() => {
  const value = props.match.best_bet
  if (!value) return null
  const labels: Record<string, string> = {
    '1x2': '1X2',
    asian_handicap: 'Asian handicap',
    over_under: 'Over / Under',
    btts: 'BTTS',
    eu_handicap: 'EU handicap',
  }
  const confidence = value.confidence == null ? null : value.confidence > 1 ? value.confidence : value.confidence * 100
  return {
    market: labels[value.market] ?? value.market.replaceAll('_', ' '),
    selection: `${value.selection}${value.line != null && !value.independent_contract ? ` ${value.line > 0 ? '+' : ''}${value.line}` : ''}`,
    confidence: confidence == null ? null : Math.round(confidence),
    netEv: value.net_expected_value,
  }
})

const marketOrder = ['1x2', 'asian_handicap', 'over_under', 'btts', 'eu_handicap']
const predictions = computed(() => [...(props.match.predictions ?? [])]
  .sort((left, right) => marketOrder.indexOf(left.type) - marketOrder.indexOf(right.type)))
</script>

<template>
  <article
    :class="[
      'ui-surface-interactive relative flex h-full min-h-[258px] flex-col overflow-hidden p-4',
      isLive ? 'ring-1 ring-brand-yellow/60' : '',
    ]"
  >
    <span
      :class="[
        'absolute inset-x-0 top-0 h-0.5',
        isLive ? 'bg-brand-yellow' : hasValueBet ? 'bg-success' : predictions.length ? 'bg-brand-blue' : 'bg-border',
      ]"
    />

    <div class="flex items-start justify-between gap-3">
      <div class="min-w-0">
        <div class="flex min-w-0 items-center gap-1.5">
          <span class="truncate text-[10px] font-extrabold uppercase tracking-[0.08em] text-muted-foreground">
            {{ match.league }}
          </span>
          <StatusBadge v-if="tier" :tone="tierTone" class="!px-1.5 !py-0.5">Tier {{ tier }}</StatusBadge>
        </div>
        <div class="mt-1.5 flex items-center gap-2 text-[11px] font-medium text-muted-foreground">
          <span class="flex items-center gap-1"><CalendarDays class="size-3" />{{ matchDate.date }}</span>
          <span class="flex items-center gap-1"><Clock3 class="size-3" />{{ matchDate.time }}</span>
        </div>
      </div>
      <StatusBadge v-if="isLive" tone="live" dot>Live</StatusBadge>
      <StatusBadge v-else-if="isDone" tone="neutral">Selesai</StatusBadge>
      <StatusBadge v-else tone="brand">Upcoming</StatusBadge>
    </div>

    <div class="my-4 grid grid-cols-[1fr_auto_1fr] items-center gap-3">
      <p class="line-clamp-2 text-sm font-extrabold leading-snug text-foreground" :title="match.home_team">
        {{ match.home_team }}
      </p>
      <div v-if="hasScore" class="rounded-xl bg-muted px-2.5 py-1.5 text-base font-extrabold text-foreground tabular-nums">
        {{ match.home_score }}–{{ match.away_score }}
      </div>
      <span v-else class="ui-label rounded-lg bg-muted px-2 py-1">vs</span>
      <p class="line-clamp-2 text-right text-sm font-extrabold leading-snug text-foreground" :title="match.away_team">
        {{ match.away_team }}
      </p>
    </div>

    <div
      v-if="bestBet"
      :class="[
        'mb-3 rounded-xl border p-3',
        hasValueBet ? 'border-success/20 bg-success/8' : 'border-primary/15 bg-primary/5',
      ]"
    >
      <div class="flex items-center gap-2">
        <span :class="['flex size-7 shrink-0 items-center justify-center rounded-lg', hasValueBet ? 'bg-success/12 text-success' : 'bg-primary/10 text-primary']">
          <Sparkles class="size-3.5" />
        </span>
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-1.5">
            <p class="truncate text-[10px] font-bold uppercase tracking-[0.08em] text-muted-foreground">{{ bestBet.market }}</p>
            <StatusBadge v-if="hasValueBet" tone="success" class="!px-1.5 !py-0.5">Value</StatusBadge>
          </div>
          <p class="mt-0.5 truncate text-xs font-extrabold text-foreground">{{ bestBet.selection }}</p>
        </div>
        <span v-if="bestBet.netEv != null" class="text-sm font-extrabold tabular-nums text-primary" title="EV setelah buffer biaya">
          EV {{ bestBet.netEv >= 0 ? '+' : '' }}{{ (bestBet.netEv * 100).toFixed(1) }}%
        </span>
        <span v-else-if="bestBet.confidence != null" :class="['text-sm font-extrabold tabular-nums', bestBet.confidence >= 70 ? 'text-success' : 'text-primary']">
          {{ bestBet.confidence }}%
        </span>
      </div>
    </div>

    <div v-if="predictions.length" class="mb-3 flex flex-wrap gap-1.5">
      <PredictionBadge
        v-for="prediction in predictions"
        :key="prediction.type"
        :type="prediction.type"
        :prediction="prediction.prediction"
        :line="prediction.line"
        :confidence="prediction.confidence"
        :is-value-bet="prediction.is_value_bet"
      />
    </div>
    <p v-else class="mb-3 text-xs italic text-muted-foreground/65">Belum ada prediksi</p>

    <div class="mt-auto flex items-center gap-2 border-t border-border pt-3">
      <button
        :class="[
          'flex h-9 items-center justify-center gap-1.5 rounded-xl border px-3 text-xs font-bold transition-colors',
          inCart
            ? 'border-brand-yellow/60 bg-brand-yellow/20 text-brand-ink'
            : 'border-border bg-card text-muted-foreground hover:border-primary/25 hover:bg-primary/5 hover:text-primary',
        ]"
        :aria-label="inCart ? 'Hapus dari prediction queue' : 'Tambah ke prediction queue'"
        @click="toggleCart"
      >
        <ShoppingBag v-if="inCart" class="size-3.5" />
        <Plus v-else class="size-3.5" />
        <span class="hidden 2xl:inline">{{ inCart ? 'Queued' : 'Queue' }}</span>
      </button>
      <NuxtLink
        :to="`/matches/${match.id}`"
        class="flex h-9 flex-1 items-center justify-center gap-1.5 rounded-xl bg-primary px-3 text-xs font-bold text-white transition-colors hover:bg-brand-ink"
      >
        Match intelligence
        <ArrowUpRight class="size-3.5" />
      </NuxtLink>
    </div>
  </article>
</template>
