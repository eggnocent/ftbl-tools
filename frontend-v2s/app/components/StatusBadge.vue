<script setup lang="ts">
import { computed } from 'vue'

type Tone = 'neutral' | 'brand' | 'info' | 'success' | 'warning' | 'danger' | 'live'

const props = withDefaults(defineProps<{
  tone?: Tone
  dot?: boolean
  size?: 'sm' | 'md'
}>(), {
  tone: 'neutral',
  dot: false,
  size: 'sm',
})

const toneClass = computed(() => ({
  neutral: 'border-border bg-muted text-muted-foreground',
  brand: 'border-primary/15 bg-primary/10 text-primary',
  info: 'border-info/20 bg-info/10 text-info-foreground',
  success: 'border-success/20 bg-success/10 text-success-foreground',
  warning: 'border-warning/25 bg-warning/12 text-warning-foreground',
  danger: 'border-danger/20 bg-danger/10 text-danger-foreground',
  live: 'border-brand-yellow/60 bg-brand-yellow/25 text-brand-ink',
}[props.tone]))

const dotClass = computed(() => ({
  neutral: 'bg-muted-foreground',
  brand: 'bg-brand-blue',
  info: 'bg-info',
  success: 'bg-success',
  warning: 'bg-warning',
  danger: 'bg-danger',
  live: 'bg-brand-navy',
}[props.tone]))
</script>

<template>
  <span
    :class="[
      'inline-flex shrink-0 items-center gap-1.5 rounded-lg border font-bold leading-none',
      size === 'sm' ? 'px-2 py-1 text-[10px]' : 'px-2.5 py-1.5 text-xs',
      toneClass,
    ]"
  >
    <span v-if="dot" class="relative flex size-1.5">
      <span v-if="tone === 'live'" :class="['absolute inline-flex size-full animate-ping rounded-full opacity-60', dotClass]" />
      <span :class="['relative inline-flex size-1.5 rounded-full', dotClass]" />
    </span>
    <slot />
  </span>
</template>
