<script setup lang="ts">
import {
  CheckCircle2,
  CircleDashed,
  ExternalLink,
  Loader2,
  Play,
  ShoppingBag,
  Trash2,
  XCircle,
} from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'

const open = ref(false)
const cartStore = useCartStore()

const count = computed(() => cartStore.count)
const completed = computed(() => cartStore.doneCount)
const total = computed(() => cartStore.progress.total)
const progressPct = computed(() => total.value ? Math.round((completed.value / total.value) * 100) : 0)

function queueStatus(matchId: number) {
  return cartStore.queue?.items.find(item => item.match_id === matchId)?.status ?? 'pending'
}

function formatDate(value: string) {
  try {
    return new Date(value).toLocaleDateString('id-ID', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })
  } catch {
    return value
  }
}

async function generate() {
  await cartStore.generate()
}
</script>

<template>
  <Sheet v-model:open="open">
    <button
      :class="[
        'relative inline-flex h-9 items-center gap-2 rounded-xl border px-3 text-sm font-semibold transition-colors',
        count || cartStore.queue
          ? 'border-primary/20 bg-primary/10 text-primary hover:bg-primary/15'
          : 'border-border bg-card text-muted-foreground hover:bg-muted hover:text-foreground',
      ]"
      aria-label="Buka prediction queue"
      @click="open = true"
    >
      <ShoppingBag class="size-4" />
      <span class="hidden sm:inline">Prediction queue</span>
      <span v-if="count" class="flex min-w-5 items-center justify-center rounded-md bg-primary px-1.5 py-0.5 text-[9px] font-extrabold text-white tabular-nums">
        {{ count }}
      </span>
      <span v-if="cartStore.isGenerating" class="absolute -right-1 -top-1 size-2.5 rounded-full border-2 border-card bg-success" />
    </button>

    <SheetContent side="right" class="flex w-full flex-col gap-0 p-0 sm:max-w-md">
      <SheetHeader class="border-b border-border px-5 py-5 pr-12 text-left">
        <div class="flex items-center gap-3">
          <span class="flex size-10 items-center justify-center rounded-xl bg-primary/10 text-primary">
            <ShoppingBag class="size-5" />
          </span>
          <div>
            <SheetTitle>Prediction queue</SheetTitle>
            <SheetDescription>{{ count }} pertandingan dipilih</SheetDescription>
          </div>
        </div>
      </SheetHeader>

      <div v-if="cartStore.queue" class="border-b border-border bg-muted/35 px-5 py-4">
        <div class="flex items-center justify-between gap-3 text-xs">
          <span class="font-semibold text-foreground">
            {{ cartStore.isGenerating ? 'Generating predictions' : 'Queue selesai' }}
          </span>
          <span class="font-bold text-primary tabular-nums">{{ completed }}/{{ total }}</span>
        </div>
        <div class="mt-2 h-1.5 overflow-hidden rounded-full bg-muted">
          <div class="h-full rounded-full bg-primary transition-all duration-500" :style="{ width: `${progressPct}%` }" />
        </div>
      </div>

      <div class="flex-1 overflow-y-auto">
        <EmptyState
          v-if="!cartStore.items.length"
          compact
          title="Queue masih kosong"
          description="Tambahkan pertandingan dari Dashboard untuk menjalankan batch prediction."
        >
          <template #icon><CircleDashed class="size-6" /></template>
        </EmptyState>

        <div v-else class="divide-y divide-border">
          <div v-for="item in cartStore.items" :key="item.id" class="group flex items-start gap-3 px-5 py-4">
            <span class="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-xl bg-muted text-muted-foreground">
              <Loader2 v-if="queueStatus(item.id) === 'processing'" class="size-4 animate-spin text-primary" />
              <CheckCircle2 v-else-if="queueStatus(item.id) === 'done'" class="size-4 text-success" />
              <XCircle v-else-if="queueStatus(item.id) === 'error'" class="size-4 text-danger" />
              <CircleDashed v-else class="size-4" />
            </span>
            <div class="min-w-0 flex-1">
              <p class="truncate text-sm font-bold text-foreground">{{ item.home_team }} vs {{ item.away_team }}</p>
              <p class="mt-1 truncate text-[11px] text-muted-foreground">{{ item.league }} · {{ formatDate(item.match_date) }}</p>
            </div>
            <div class="flex shrink-0 items-center gap-1 opacity-100 sm:opacity-0 sm:group-hover:opacity-100">
              <NuxtLink
                :to="`/matches/${item.id}`"
                target="_blank"
                rel="noopener noreferrer"
                class="flex size-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-primary/10 hover:text-primary"
                :aria-label="`Buka detail ${item.home_team} vs ${item.away_team} di tab baru`"
                title="Buka detail di tab baru"
              >
                <ExternalLink class="size-3.5" />
              </NuxtLink>
              <button class="flex size-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-danger/10 hover:text-danger" @click="cartStore.remove(item.id)">
                <Trash2 class="size-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>

      <div class="border-t border-border bg-card p-4">
        <p v-if="cartStore.error" class="mb-3 rounded-xl bg-danger/10 px-3 py-2 text-xs font-semibold text-danger-foreground">
          {{ cartStore.error }}
        </p>
        <div class="flex gap-2">
          <button
            class="ui-control-ghost px-3"
            :disabled="!cartStore.items.length || cartStore.isGenerating"
            @click="cartStore.clear()"
          >
            Clear
          </button>
          <button
            class="flex h-10 flex-1 items-center justify-center gap-2 rounded-xl bg-primary px-4 text-sm font-bold text-white shadow-sm transition-colors hover:bg-brand-ink disabled:cursor-not-allowed disabled:opacity-45"
            :disabled="!cartStore.items.length || cartStore.isGenerating"
            @click="generate"
          >
            <Loader2 v-if="cartStore.isGenerating" class="size-4 animate-spin" />
            <Play v-else class="size-4" />
            {{ cartStore.isGenerating ? 'Processing queue…' : 'Predict selected' }}
          </button>
        </div>
      </div>
    </SheetContent>
  </Sheet>
</template>
