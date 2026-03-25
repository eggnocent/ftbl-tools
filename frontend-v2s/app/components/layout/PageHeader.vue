<script setup lang="ts">
defineProps<{
  title: string
  subtitle?: string
}>()
</script>

<template>
  <header class="px-8 py-6 border-b border-border bg-card/50">
    <h1 class="text-2xl font-bold text-foreground leading-tight">
      {{ title }}
    </h1>
    <p v-if="subtitle" class="mt-1 text-sm text-muted-foreground">
      {{ subtitle }}
    </p>
  </header>
</template>
