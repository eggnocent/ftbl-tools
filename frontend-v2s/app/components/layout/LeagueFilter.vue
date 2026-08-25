<script setup lang="ts">
import { Check, ChevronRight, Filter, Loader2, Search, Trophy, X } from 'lucide-vue-next'
import { useLeaguesByTier } from '~/composables/useLeagues'

const route = useRoute()
const router = useRouter()
const open = ref(false)
const search = ref('')

const { tierGroups, pending, error } = useLeaguesByTier()

const activeId = computed(() => typeof route.query.league === 'string' ? route.query.league : undefined)
const activeCompetition = computed(() => tierGroups.value.flatMap(group => group.competitions).find(item => item.id === activeId.value))

const visibleGroups = computed(() => {
  const query = search.value.trim().toLocaleLowerCase('id-ID')
  if (!query) return tierGroups.value
  return tierGroups.value
    .map(group => ({
      ...group,
      competitions: group.competitions.filter(item =>
        item.name.toLocaleLowerCase('id-ID').includes(query) || item.id.toLocaleLowerCase('id-ID').includes(query),
      ),
    }))
    .filter(group => group.competitions.length)
})

function selectLeague(id?: string) {
  void router.push({ query: { ...route.query, league: id } })
  open.value = false
  search.value = ''
}
</script>

<template>
  <Sheet v-model:open="open">
    <div data-tour="league-filter" class="flex max-w-full items-center">
      <button
        :class="[
          'ui-control max-w-full',
          activeCompetition ? 'border-primary/20 bg-primary/10 text-primary' : '',
        ]"
        @click="open = true"
      >
        <Filter class="size-3.5 shrink-0" />
        <span class="max-w-36 truncate">{{ activeCompetition?.name ?? 'Semua liga' }}</span>
        <ChevronRight class="size-3.5 shrink-0 opacity-50" />
      </button>
      <button
        v-if="activeCompetition"
        class="ml-1 flex size-8 shrink-0 items-center justify-center rounded-lg text-muted-foreground hover:bg-danger/10 hover:text-danger"
        aria-label="Hapus filter liga"
        @click="selectLeague(undefined)"
      >
        <X class="size-3.5" />
      </button>
    </div>

    <SheetContent side="left" class="flex w-full flex-col gap-0 p-0 sm:max-w-sm">
      <SheetHeader class="border-b border-border px-5 py-5 pr-12 text-left">
        <SheetTitle>Pilih liga</SheetTitle>
        <SheetDescription>Filter pertandingan berdasarkan tier dan kompetisi.</SheetDescription>
      </SheetHeader>

      <div class="border-b border-border p-4">
        <div class="relative">
          <Search class="absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
          <input
            v-model="search"
            type="search"
            placeholder="Cari nama atau kode liga…"
            class="h-10 w-full rounded-xl border border-input bg-background pl-9 pr-3 text-sm placeholder:text-muted-foreground"
          >
        </div>
      </div>

      <div class="flex-1 overflow-y-auto p-3">
        <div v-if="pending && !tierGroups.length" class="flex items-center justify-center gap-2 py-12 text-sm text-muted-foreground">
          <Loader2 class="size-4 animate-spin" /> Memuat liga…
        </div>
        <EmptyState v-else-if="error && !tierGroups.length" compact title="Liga gagal dimuat" description="Periksa koneksi backend lalu coba lagi." />
        <EmptyState v-else-if="!visibleGroups.length" compact title="Liga tidak ditemukan" description="Coba kata kunci yang berbeda." />

        <div v-else class="space-y-5">
          <div v-for="group in visibleGroups" :key="group.tier">
            <div class="mb-2 flex items-center justify-between px-2">
              <p class="ui-label">{{ group.label }}</p>
              <StatusBadge :tone="group.tier === 'A' ? 'success' : group.tier === 'B' ? 'warning' : 'neutral'">
                {{ group.competitions.length }} liga
              </StatusBadge>
            </div>
            <div class="space-y-1">
              <button
                v-for="competition in group.competitions"
                :key="competition.id"
                :class="[
                  'flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-left text-sm transition-colors',
                  activeId === competition.id ? 'bg-primary/10 font-bold text-primary' : 'text-muted-foreground hover:bg-muted hover:text-foreground',
                ]"
                @click="selectLeague(competition.id)"
              >
                <Trophy v-if="competition.is_cup" class="size-3.5 shrink-0 text-warning" />
                <span v-else class="size-1.5 shrink-0 rounded-full bg-border" />
                <span class="min-w-0 flex-1 truncate">{{ competition.name }}</span>
                <span class="shrink-0 text-[10px] font-semibold opacity-55">{{ competition.id }}</span>
                <Check v-if="activeId === competition.id" class="size-4 shrink-0" />
              </button>
            </div>
          </div>
        </div>
      </div>
    </SheetContent>
  </Sheet>
</template>
