<script setup lang="ts">
const props = defineProps<{
  value: number
  showLabel?: boolean
}>()

// Normalize: jika > 1 berarti sudah dalam persen
const pct = computed(() => {
  const v = props.value > 1 ? props.value : props.value * 100
  return Math.min(100, Math.max(0, Math.round(v)))
})

const normalized = computed(() => pct.value / 100)

const colorClass = computed(() => {
  if (normalized.value >= 0.70) return 'bg-green-400'
  if (normalized.value >= 0.55) return 'bg-amber-400'
  return 'bg-red-400'
})

const labelColorClass = computed(() => {
  if (normalized.value >= 0.70) return 'text-green-600'
  if (normalized.value >= 0.55) return 'text-amber-600'
  return 'text-red-500'
})
</script>

<template>
  <div class="flex items-center gap-2">
    <!-- Bar track -->
    <div class="flex-1 h-1.5 bg-muted rounded-full overflow-hidden">
      <div
        :class="['h-full rounded-full transition-all duration-500', colorClass]"
        :style="{ width: pct + '%' }"
      />
    </div>

    <!-- Label -->
    <span
      v-if="showLabel"
      :class="['text-xs font-semibold w-8 text-right tabular-nums', labelColorClass]"
    >
      {{ pct }}%
    </span>
  </div>
</template>
