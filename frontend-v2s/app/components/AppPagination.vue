<script setup lang="ts">
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'

const props = defineProps<{
  page: number
  totalPages: number
}>()

const emit = defineEmits<{ 'update:page': [page: number] }>()

function goTo(p: number) {
  if (p < 1 || p > props.totalPages || p === props.page) return
  emit('update:page', p)
}

// Build page windows with ellipsis
const pages = computed<(number | '...')[]>(() => {
  const total = props.totalPages
  const current = props.page

  if (total <= 7) {
    return Array.from({ length: total }, (_, i) => i + 1)
  }

  const result: (number | '...')[] = []
  const WINDOW = 2

  // Always include first page
  result.push(1)

  const windowStart = Math.max(2, current - WINDOW)
  const windowEnd = Math.min(total - 1, current + WINDOW)

  if (windowStart > 2) result.push('...')

  for (let i = windowStart; i <= windowEnd; i++) {
    result.push(i)
  }

  if (windowEnd < total - 1) result.push('...')

  // Always include last page
  result.push(total)

  return result
})
</script>

<template>
  <div class="flex items-center gap-1">
    <!-- Prev button -->
    <button
      :class="[
        'w-8 h-8 rounded-lg flex items-center justify-center transition-colors',
        page <= 1
          ? 'opacity-40 cursor-not-allowed text-muted-foreground'
          : 'text-muted-foreground hover:bg-muted',
      ]"
      :disabled="page <= 1"
      @click="goTo(page - 1)"
      aria-label="Halaman sebelumnya"
    >
      <ChevronLeft class="w-4 h-4" />
    </button>

    <!-- Page buttons -->
    <template v-for="(p, i) in pages" :key="i">
      <span
        v-if="p === '...'"
        class="w-8 h-8 flex items-center justify-center text-sm text-muted-foreground select-none"
      >
        …
      </span>
      <button
        v-else
        :class="[
          'w-8 h-8 rounded-lg text-sm flex items-center justify-center transition-colors',
          p === page
            ? 'bg-primary text-white font-semibold shadow-sm'
            : 'text-muted-foreground hover:bg-muted',
        ]"
        @click="goTo(p)"
      >
        {{ p }}
      </button>
    </template>

    <!-- Next button -->
    <button
      :class="[
        'w-8 h-8 rounded-lg flex items-center justify-center transition-colors',
        page >= totalPages
          ? 'opacity-40 cursor-not-allowed text-muted-foreground'
          : 'text-muted-foreground hover:bg-muted',
      ]"
      :disabled="page >= totalPages"
      @click="goTo(page + 1)"
      aria-label="Halaman berikutnya"
    >
      <ChevronRight class="w-4 h-4" />
    </button>
  </div>
</template>
