<script setup lang="ts">
withDefaults(defineProps<{
  title: string
  subtitle?: string
  eyebrow?: string
  compact?: boolean
}>(), {
  subtitle: undefined,
  eyebrow: undefined,
  compact: false,
})
</script>

<template>
  <header class="border-b border-border bg-card/90 backdrop-blur-xl">
    <div :class="['px-4 sm:px-6 lg:px-8', compact ? 'py-4' : 'py-5 sm:py-6']">
      <div class="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div class="min-w-0">
          <p v-if="eyebrow" class="ui-label mb-2 text-primary">{{ eyebrow }}</p>
          <h1 class="truncate text-xl font-extrabold tracking-[-0.035em] text-foreground sm:text-2xl">
            {{ title }}
          </h1>
          <p v-if="subtitle" class="mt-1 max-w-2xl text-sm leading-relaxed text-muted-foreground">
            {{ subtitle }}
          </p>
        </div>
        <div v-if="$slots.actions" class="flex shrink-0 flex-wrap items-center gap-2">
          <slot name="actions" />
        </div>
      </div>
      <div v-if="$slots.filters" class="mt-5 border-t border-border pt-4">
        <slot name="filters" />
      </div>
    </div>
  </header>
</template>
