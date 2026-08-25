<script setup lang="ts">
withDefaults(defineProps<{
  title: string
  description?: string
  compact?: boolean
}>(), {
  description: undefined,
  compact: false,
})
</script>

<template>
  <div :class="['flex flex-col items-center justify-center text-center', compact ? 'gap-3 py-10' : 'gap-5 py-20 sm:py-28']">
    <div class="flex size-16 items-center justify-center rounded-2xl border border-primary/10 bg-primary/5 text-primary shadow-sm">
      <slot name="icon">
        <span class="text-xl font-extrabold">FT</span>
      </slot>
    </div>
    <div class="max-w-md">
      <p class="font-bold text-foreground">{{ title }}</p>
      <p v-if="description" class="mt-1 text-sm leading-relaxed text-muted-foreground">{{ description }}</p>
    </div>
    <div v-if="$slots.action" class="flex flex-wrap items-center justify-center gap-2">
      <slot name="action" />
    </div>
  </div>
</template>
