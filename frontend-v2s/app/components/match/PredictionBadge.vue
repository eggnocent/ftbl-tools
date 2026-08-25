<script setup lang="ts">
const props = defineProps<{
  type: string
  prediction: string
  line?: number | null
  confidence?: number
  isValueBet?: boolean
}>()

const TYPE_LABELS: Record<string, string> = {
  '1x2': '1X2',
  'asian_handicap': 'AH',
  'over_under': 'O/U',
  'btts': 'BTTS',
  'eu_handicap': 'EU',
}

const OUTCOME_STYLES: Record<string, { pill: string; dot: string }> = {
  'home':  { pill: 'bg-home/10 text-primary ring-home/20', dot: 'bg-home' },
  'away':  { pill: 'bg-away/10 text-info-foreground ring-away/25', dot: 'bg-away' },
  'draw':  { pill: 'bg-muted/60 text-muted-foreground ring-border',     dot: 'bg-muted-foreground' },
  'over':  { pill: 'bg-emerald-50 text-emerald-700 ring-emerald-200',   dot: 'bg-emerald-400' },
  'under': { pill: 'bg-rose-50 text-rose-600 ring-rose-200',            dot: 'bg-rose-400' },
  'yes':   { pill: 'bg-emerald-50 text-emerald-700 ring-emerald-200',   dot: 'bg-emerald-400' },
  'no':    { pill: 'bg-rose-50 text-rose-600 ring-rose-200',            dot: 'bg-rose-400' },
}
const DEFAULT_STYLE = { pill: 'bg-muted/40 text-muted-foreground ring-border', dot: 'bg-muted-foreground/50' }

const typeLabel = computed(() => TYPE_LABELS[props.type] ?? props.type.toUpperCase())
const style = computed(() => OUTCOME_STYLES[props.prediction?.toLowerCase()] ?? DEFAULT_STYLE)

const formattedLine = computed(() => {
  if (props.line == null) return ''
  return ` ${props.line > 0 ? '+' : ''}${props.line}`
})

const predictionLabel = computed(() => {
  const p = props.prediction
  if (!p) return '—'
  return p.charAt(0).toUpperCase() + p.slice(1).toLowerCase()
})
</script>

<template>
  <span
    :class="[
      'inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[11px] font-semibold ring-1',
      style.pill,
      isValueBet ? 'bg-brand-yellow/12 text-brand-ink ring-brand-yellow' : '',
    ]"
  >
    <span :class="['w-1.5 h-1.5 rounded-full shrink-0', style.dot]" />
    <span class="opacity-60 font-medium">{{ typeLabel }}</span>
    <span>{{ predictionLabel }}{{ formattedLine }}</span>
    <span
      v-if="isValueBet"
      class="ml-0.5 rounded bg-brand-yellow px-1 text-[9px] font-black uppercase leading-4 text-brand-ink"
    >
      VAL
    </span>
  </span>
</template>
