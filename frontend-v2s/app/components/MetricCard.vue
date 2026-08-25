<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  label: string
  value: string | number
  detail?: string
  tone?: 'neutral' | 'brand' | 'info' | 'success' | 'warning' | 'danger'
}>(), {
  detail: undefined,
  tone: 'neutral',
})

const toneClass = computed(() => ({
  neutral: 'bg-muted text-muted-foreground',
  brand: 'bg-primary/10 text-primary',
  info: 'bg-info/10 text-info-foreground',
  success: 'bg-success/10 text-success',
  warning: 'bg-warning/15 text-warning-foreground',
  danger: 'bg-danger/10 text-danger',
}[props.tone]))
</script>

<template>
  <div class="ui-surface flex min-h-28 flex-col justify-between p-4 sm:p-5">
    <div class="flex items-start justify-between gap-3">
      <p class="ui-label">{{ label }}</p>
      <span v-if="$slots.icon" :class="['flex size-8 items-center justify-center rounded-xl', toneClass]">
        <slot name="icon" />
      </span>
    </div>
    <div class="mt-4">
      <p class="text-2xl font-extrabold tracking-[-0.035em] text-foreground tabular-nums sm:text-3xl">
        {{ value }}
      </p>
      <p v-if="detail" class="mt-1 text-xs text-muted-foreground">{{ detail }}</p>
    </div>
  </div>
</template>
