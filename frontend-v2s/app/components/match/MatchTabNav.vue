<script setup lang="ts">
import { BarChart3, Clock3, DollarSign, TrendingUp, Users, Zap } from 'lucide-vue-next'

defineProps<{
  modelValue: string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: string]
}>()

const tabs = [
  { key: 'prediksi', label: 'Prediksi', icon: Zap },
  { key: 'statistik', label: 'Statistik', icon: TrendingUp },
  { key: 'odds', label: 'Odds', icon: DollarSign },
  { key: 'lineup', label: 'Lineup', icon: Users },
  { key: 'h2h', label: 'H2H', icon: Clock3 },
  { key: 'players', label: 'Stats Tim', icon: BarChart3 },
]
</script>

<template>
  <nav class="-mx-4 flex gap-0 overflow-x-auto border-t border-border px-4 sm:-mx-6 sm:px-6 lg:-mx-8 lg:px-8" aria-label="Match intelligence sections">
    <button
      v-for="tab in tabs"
      :key="tab.key"
      :class="[
        'flex shrink-0 items-center gap-1.5 border-b-2 px-3 py-3 text-xs font-bold transition-colors sm:px-4 sm:text-sm',
        modelValue === tab.key
          ? 'border-brand-blue text-primary'
          : 'border-transparent text-muted-foreground hover:text-foreground',
      ]"
      :aria-current="modelValue === tab.key ? 'page' : undefined"
      @click="emit('update:modelValue', tab.key)"
    >
      <component :is="tab.icon" class="size-4" />
      {{ tab.label }}
    </button>
  </nav>
</template>
