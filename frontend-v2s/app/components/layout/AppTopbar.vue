<script setup lang="ts">
import { Menu, PanelLeftClose, PanelLeftOpen } from 'lucide-vue-next'

defineProps<{
  sidebarCollapsed: boolean
}>()

const emit = defineEmits<{
  toggleSidebar: []
  openMobileNav: []
}>()

const route = useRoute()

const routeContext = computed(() => {
  if (route.path.startsWith('/matches/')) return { group: 'Workspace', page: 'Match intelligence' }
  const entries: Array<[string, string, string]> = [
    ['/value-bets', 'Workspace', 'Value Bets'],
    ['/standings', 'Analysis', 'Standings'],
    ['/accuracy', 'Analysis', 'Model accuracy'],
    ['/backtest', 'Analysis', 'Backtest'],
    ['/history', 'Analysis', 'Prediction history'],
    ['/tier-a', 'Data operations', 'Tier A'],
    ['/tier-b', 'Data operations', 'Tier B & C'],
    ['/world-cup', 'Events', 'World Cup 2026'],
    ['/manual', 'Help', 'Manual Book'],
  ]
  const found = entries.find(([path]) => route.path.startsWith(path))
  return found ? { group: found[1], page: found[2] } : { group: 'Workspace', page: 'Dashboard' }
})
</script>

<template>
  <header class="relative z-40 flex h-14 shrink-0 items-center border-b border-border bg-card/90 px-3 backdrop-blur-xl sm:px-4">
    <button class="ui-control-ghost size-9 px-0 lg:hidden" aria-label="Buka navigasi" @click="emit('openMobileNav')">
      <Menu class="size-[18px]" />
    </button>
    <button class="ui-control-ghost hidden size-9 px-0 lg:inline-flex" aria-label="Toggle sidebar" @click="emit('toggleSidebar')">
      <PanelLeftOpen v-if="sidebarCollapsed" class="size-[18px]" />
      <PanelLeftClose v-else class="size-[18px]" />
    </button>

    <div class="ml-2 hidden min-w-0 items-center gap-2 text-xs sm:flex">
      <span class="font-semibold text-muted-foreground">{{ routeContext.group }}</span>
      <span class="text-border">/</span>
      <span class="truncate font-bold text-foreground">{{ routeContext.page }}</span>
    </div>
    <div class="ml-2 sm:hidden">
      <BrandMark compact />
    </div>

    <div class="flex-1" />

    <div class="mr-2 hidden items-center gap-2 md:flex">
      <span class="relative flex size-2">
        <span class="absolute inline-flex size-full animate-ping rounded-full bg-success opacity-40" />
        <span class="relative inline-flex size-2 rounded-full bg-success" />
      </span>
      <span class="text-[10px] font-bold uppercase tracking-[0.12em] text-muted-foreground">Workspace ready</span>
    </div>
    <AppQueueSheet />
  </header>
</template>
