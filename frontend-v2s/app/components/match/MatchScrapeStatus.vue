<script setup lang="ts">
interface ScrapeStatus {
  id?: number
  status?: string
  error_summary?: string | null
}

const props = defineProps<{
  job?: ScrapeStatus | null
  error?: string | null
  note?: string | null
}>()

const tone = computed(() => {
  if (props.job?.status === 'SUCCESS') return 'success'
  if (props.job?.status === 'PARTIAL_SUCCESS') return 'warning'
  if (props.job?.status === 'FAILED' || props.error) return 'danger'
  return 'info'
})

const message = computed(() => props.error ?? props.note ?? props.job?.error_summary ?? 'Pipeline sedang mengumpulkan data pertandingan.')
</script>

<template>
  <div class="-mx-4 border-t border-border bg-muted/25 px-4 py-3 sm:-mx-6 sm:px-6 lg:-mx-8 lg:px-8">
    <div class="flex flex-wrap items-center gap-2 text-xs">
      <span class="font-bold text-foreground">Data pipeline</span>
      <StatusBadge :tone="tone">{{ job?.status ?? 'ERROR' }}</StatusBadge>
      <span v-if="job?.id" class="font-semibold text-muted-foreground tabular-nums">Job #{{ job.id }}</span>
      <span :class="error || job?.error_summary ? 'text-danger-foreground' : 'text-muted-foreground'">{{ message }}</span>
      <div class="ml-auto hidden items-center gap-1.5 xl:flex">
        <span v-for="stage in ['Mapping', 'History', 'Lineup', 'Players', 'Manager', 'Odds', 'Audit']" :key="stage" class="rounded-md bg-card px-2 py-1 font-semibold text-muted-foreground shadow-sm">
          {{ stage }}
        </span>
      </div>
    </div>
  </div>
</template>
