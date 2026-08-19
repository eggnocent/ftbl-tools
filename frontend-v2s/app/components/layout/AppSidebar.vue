<script setup lang="ts">
import {
  LayoutDashboard,
  Trophy,
  BarChart2,
  FlaskConical,
  History,
  ShoppingCart,
  ChevronDown,
  TrendingUp,
  BookOpen,
  Globe,
  Zap,
  Cloud,
} from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'
import { useLeaguesByTier } from '~/composables/useLeagues'

// Fetch leagues by tier
const { tierGroups, pending: leaguesPending, error: leaguesError, refresh: refreshLeagues } = useLeaguesByTier()

// Refresh once when the shell mounts so a long-lived dashboard tab does not
// keep stale tier counts after a backend scrape completed in another view.
onMounted(() => { void refreshLeagues() })

// Router for league filter
const router = useRouter()
const route = useRoute()

const activeLeague = computed(() => route.query.league as string | undefined)

function selectLeague(leagueId: string) {
  if (activeLeague.value === leagueId) {
    router.push({ query: { ...route.query, league: undefined } })
  } else {
    router.push({ query: { ...route.query, league: leagueId } })
  }
}

// Cart store
const cartStore = useCartStore()
const cartCount = computed(() => cartStore.count)
const hasCartItems = computed(() => cartCount.value > 0)

const navItems = [
  { label: 'Dashboard', to: '/', icon: LayoutDashboard },
  { label: 'Value Bets', to: '/value-bets', icon: TrendingUp },
  { label: 'Standings', to: '/standings', icon: Trophy },
  { label: 'Akurasi', to: '/accuracy', icon: BarChart2 },
  { label: 'Backtest', to: '/backtest', icon: FlaskConical },
  { label: 'Tier A', to: '/tier-a', icon: Zap },
  { label: 'Tier B', to: '/tier-b', icon: Cloud },
  { label: 'Riwayat', to: '/history', icon: History },
  { label: 'Manual Book', to: '/manual', icon: BookOpen },
]

// Tier icons and colors
const tierConfig: Record<'A' | 'B' | 'C', { icon: string; color: string; bgColor: string }> = {
  'A': { icon: '🟢', color: '#10b981', bgColor: '#ecfdf5' },
  'B': { icon: '🟡', color: '#f59e0b', bgColor: '#fffbeb' },
  'C': { icon: '⚪', color: '#6b7280', bgColor: '#f9fafb' },
}

function getTierIcon(tier: 'A' | 'B' | 'C'): string {
  return tierConfig[tier].icon
}

// Collapsible state for tiers
const openTiers = ref<string[]>(['A', 'B'])

function isTierOpen(tier: string) {
  return openTiers.value.includes(tier)
}

function toggleTier(tier: string) {
  if (isTierOpen(tier)) {
    openTiers.value = openTiers.value.filter(t => t !== tier)
  } else {
    openTiers.value = [...openTiers.value, tier]
  }
}

// Auto-open tier yang punya active league
watch([activeLeague, tierGroups], ([id]) => {
  if (!id || !tierGroups.value) return
  for (const tierGroup of tierGroups.value) {
    if (tierGroup.competitions.some(c => c.id === id)) {
      if (!isTierOpen(tierGroup.tier)) {
        openTiers.value = [...openTiers.value, tierGroup.tier]
      }
      return
    }
  }
}, { immediate: true })
</script>

<template>
  <aside class="w-60 shrink-0 flex flex-col h-screen border-r border-border bg-card shadow-sm">
    <!-- Brand -->
    <div class="flex items-center gap-2.5 p-5 border-b border-border shrink-0 bg-[#111FA2]">
      <span class="text-xl leading-none">⚽</span>
      <span class="font-bold text-white text-base tracking-tight">ftbl-tools</span>
    </div>

    <!-- Navigation -->
    <nav data-tour="sidebar-nav" class="px-3 py-4 space-y-0.5 shrink-0">
      <NuxtLink
        v-for="item in navItems"
        :key="item.to"
        :to="item.to"
        :data-tour="item.to === '/value-bets' ? 'value-bets-link' : item.to === '/accuracy' ? 'accuracy-link' : undefined"
        class="flex items-center gap-3 px-4 py-2.5 rounded-lg text-sm text-muted-foreground hover:bg-accent/30 hover:text-foreground transition-colors relative"
        exact-active-class="bg-[#5478FF]/10 text-[#111FA2] font-semibold active-nav"
        active-class=""
      >
        <component :is="item.icon" class="w-4 h-4 shrink-0" />
        <span>{{ item.label }}</span>
      </NuxtLink>
    </nav>

    <div class="mx-3 border-t border-border" />

    <!-- World Cup shortcut -->
    <div class="px-3 pb-2 shrink-0">
      <NuxtLink
        to="/world-cup"
        class="flex items-center gap-2.5 w-full px-3 py-2 rounded-xl text-sm font-semibold border transition-all text-[#111FA2] bg-[#FFDE42]/20 border-[#FFDE42]/50 hover:bg-[#FFDE42]/40"
        exact-active-class="bg-[#FFDE42]/60 border-[#FFDE42] text-[#111FA2]"
        active-class=""
      >
        <Globe class="w-4 h-4 shrink-0 text-[#111FA2]" />
        <span>FIFA World Cup 2026</span>
        <span class="ml-auto text-[9px] font-bold uppercase tracking-wide px-1.5 py-0.5 rounded-md bg-[#111FA2] text-white">New</span>
      </NuxtLink>
    </div>

    <div class="mx-3 border-t border-border" />

    <!-- Liga Filter: Tier A → Tier B → Tier C -->
    <div data-tour="league-filter" class="flex flex-col flex-1 min-h-0 px-3 py-3">
      <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground/60 mb-2 px-1">
        Liga
      </p>

      <div class="overflow-y-auto flex-1 pr-0.5 space-y-1">
        <p v-if="leaguesPending && !tierGroups.some(t => t.competitions.length)" class="text-xs text-muted-foreground/50 px-1 py-2">
          Memuat daftar liga...
        </p>
        <p v-else-if="leaguesError && !tierGroups.some(t => t.competitions.length)" class="text-xs text-red-500/70 px-1 py-2">
          Gagal memuat daftar liga.
        </p>
        <div v-for="tierGroup in tierGroups" :key="tierGroup.tier">

          <!-- Tier header -->
          <button
            class="w-full flex items-center gap-2 px-2 py-2 rounded-lg hover:bg-muted/60 transition-colors group"
            @click="toggleTier(tierGroup.tier)"
          >
            <span class="text-base leading-none">{{ getTierIcon(tierGroup.tier as 'A' | 'B' | 'C') }}</span>
            <div class="flex-1 text-left">
              <span class="block text-xs font-bold uppercase tracking-wider text-muted-foreground/70 group-hover:text-foreground transition-colors">
                {{ tierGroup.label }}
              </span>
              <span class="block text-[10px] text-muted-foreground/50">
                {{ tierGroup.competitions.length }} liga
              </span>
            </div>
            <ChevronDown
              :class="[
                'w-3.5 h-3.5 text-muted-foreground/40 transition-transform duration-200 shrink-0',
                isTierOpen(tierGroup.tier) ? 'rotate-180' : '',
              ]"
            />
          </button>

          <!-- Competitions list -->
          <Transition
            enter-active-class="transition-all duration-200 overflow-hidden"
            enter-from-class="opacity-0 max-h-0"
            enter-to-class="opacity-100 max-h-[1500px]"
            leave-active-class="transition-all duration-200 overflow-hidden"
            leave-from-class="opacity-100 max-h-[1500px]"
            leave-to-class="opacity-0 max-h-0"
          >
            <div v-if="isTierOpen(tierGroup.tier)" class="ml-2 pl-2 border-l border-border space-y-0.5 mt-0.5 mb-2">
              <button
                v-for="comp in tierGroup.competitions"
                :key="comp.id"
                :class="[
                  'w-full flex items-center gap-2 px-2 py-1.5 rounded-md text-xs transition-colors text-left',
                  activeLeague === comp.id
                    ? 'bg-[#5478FF]/10 text-[#111FA2] font-semibold'
                    : 'text-muted-foreground hover:bg-[#53CBF3]/10 hover:text-foreground',
                ]"
                @click="selectLeague(comp.id)"
              >
                <span class="flex-1 truncate">{{ comp.name }}</span>
                <span
                  v-if="comp.is_cup"
                  class="shrink-0 text-[8px] font-bold uppercase tracking-wide px-1 py-0.5 rounded bg-[#53CBF3]/20 text-[#0a5f80] leading-none"
                >
                  Cup
                </span>
              </button>
            </div>
          </Transition>

        </div>

        <p v-if="!tierGroups?.length" class="text-xs text-muted-foreground/50 px-1 py-2">
          Belum ada liga tersedia.
        </p>
      </div>
    </div>

    <!-- Cart Panel -->
    <div class="shrink-0 border-t border-border p-4">
      <div v-if="!hasCartItems" class="flex items-center gap-2 text-muted-foreground">
        <ShoppingCart class="w-4 h-4" />
        <span class="text-xs">Kosong</span>
      </div>
      <div v-else class="space-y-2">
        <p class="text-xs text-muted-foreground">
          <span class="font-semibold text-foreground">{{ cartCount }}</span> match dipilih
        </p>
        <button
          class="w-full py-2 rounded-lg text-xs font-semibold text-[#111FA2] bg-[#FFDE42] hover:bg-[#f5d100] transition-colors disabled:opacity-50"
          :disabled="cartStore.isGenerating"
          @click="cartStore.generate()"
        >
          <span v-if="cartStore.isGenerating">Memproses...</span>
          <span v-else>Predict All</span>
        </button>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.active-nav::before {
  content: '';
  position: absolute;
  left: 0;
  top: 50%;
  transform: translateY(-50%);
  width: 2px;
  height: 60%;
  border-radius: 0 2px 2px 0;
  background-color: #5478FF;
}
</style>
