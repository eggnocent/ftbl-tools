<script setup lang="ts">
import { Radar } from 'lucide-vue-next'

withDefaults(defineProps<{
  compact?: boolean
  inverse?: boolean
}>(), {
  compact: false,
  inverse: false,
})
</script>

<template>
  <div class="flex min-w-0 items-center gap-3">
    <span
      :class="[
        'relative flex size-9 shrink-0 items-center justify-center overflow-hidden rounded-xl',
        inverse ? 'bg-white/12 text-white ring-1 ring-white/20' : 'bg-primary text-white shadow-sm',
      ]"
    >
      <span class="absolute -right-2 -top-2 size-5 rounded-full bg-brand-yellow/80" />
      <Radar class="relative size-[18px]" />
    </span>
    <span v-if="!compact" class="min-w-0 leading-none">
      <span :class="['block truncate text-[15px] font-extrabold tracking-[-0.03em]', inverse ? 'text-white' : 'text-foreground']">
        ftbl-tools
      </span>
      <span :class="['mt-1 block text-[9px] font-bold uppercase tracking-[0.18em]', inverse ? 'text-white/55' : 'text-muted-foreground']">
        Match intelligence
      </span>
    </span>
  </div>
</template>
