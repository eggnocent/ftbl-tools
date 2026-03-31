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
} from 'lucide-vue-next'
import { useCartStore } from '~/stores/cart'
import { useLeagues } from '~/composables/useLeagues'

// Fetch leagues — pakai composable yang sama agar key 'leagues' tidak conflict
const { data: leaguesData } = useLeagues()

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
  { label: 'Riwayat', to: '/history', icon: History },
  { label: 'Manual Book', to: '/manual', icon: BookOpen },
]

// Continent icons
const continentIcons: Record<string, string> = {
  'Eropa':         '🌍',
  'Asia':          '🌏',
  'Amerika':       '🌎',
  'Afrika':        '🌍',
  'Internasional': '🏳️',
  'Lainnya':       '🌐',
}

function getContinentIcon(name: string): string {
  return continentIcons[name] ?? '🌐'
}

// Collapsible state for continents
const openContinents = ref<string[]>(['Eropa'])

function isContinentOpen(name: string) {
  return openContinents.value.includes(name)
}

function toggleContinent(name: string) {
  if (isContinentOpen(name)) {
    openContinents.value = openContinents.value.filter(c => c !== name)
  } else {
    openContinents.value = [...openContinents.value, name]
  }
}

// Collapsible state for countries
const openCountries = ref<string[]>(['England'])

function isCountryOpen(name: string) {
  return openCountries.value.includes(name)
}

function toggleCountry(name: string) {
  if (isCountryOpen(name)) {
    openCountries.value = openCountries.value.filter(c => c !== name)
  } else {
    openCountries.value = [...openCountries.value, name]
  }
}

// Auto-open continent + country yang punya active league
watch([activeLeague, leaguesData], ([id]) => {
  if (!id || !leaguesData.value) return
  for (const continent of leaguesData.value) {
    for (const countryGroup of continent.countries) {
      if (countryGroup.competitions.some(c => c.id === id)) {
        if (!isContinentOpen(continent.continent)) {
          openContinents.value = [...openContinents.value, continent.continent]
        }
        if (!isCountryOpen(countryGroup.country)) {
          openCountries.value = [...openCountries.value, countryGroup.country]
        }
        return
      }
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

    <!-- Liga Filter: Benua → Negara → Liga -->
    <div data-tour="league-filter" class="flex flex-col flex-1 min-h-0 px-3 py-3">
      <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground/60 mb-2 px-1">
        Liga
      </p>

      <div class="overflow-y-auto flex-1 pr-0.5 space-y-0.5">
        <div v-for="continent in leaguesData" :key="continent.continent">

          <!-- Continent header -->
          <button
            class="w-full flex items-center gap-2 px-2 py-1.5 rounded-lg hover:bg-muted/60 transition-colors group"
            @click="toggleContinent(continent.continent)"
          >
            <span class="text-sm leading-none">{{ getContinentIcon(continent.continent) }}</span>
            <span class="flex-1 text-left text-xs font-bold uppercase tracking-wider text-muted-foreground/70 group-hover:text-foreground transition-colors">
              {{ continent.continent }}
            </span>
            <ChevronDown
              :class="[
                'w-3.5 h-3.5 text-muted-foreground/40 transition-transform duration-200 shrink-0',
                isContinentOpen(continent.continent) ? 'rotate-180' : '',
              ]"
            />
          </button>

          <!-- Countries list -->
          <Transition
            enter-active-class="transition-all duration-200 overflow-hidden"
            enter-from-class="opacity-0 max-h-0"
            enter-to-class="opacity-100 max-h-[2000px]"
            leave-active-class="transition-all duration-200 overflow-hidden"
            leave-from-class="opacity-100 max-h-[2000px]"
            leave-to-class="opacity-0 max-h-0"
          >
            <div v-if="isContinentOpen(continent.continent)" class="ml-2 pl-2 border-l border-border space-y-0.5 mt-0.5 mb-1">

              <div v-for="countryGroup in continent.countries" :key="countryGroup.country">

                <!-- Country header -->
                <button
                  class="w-full flex items-center gap-2 px-2 py-1 rounded-md hover:bg-muted/40 transition-colors group"
                  @click="toggleCountry(countryGroup.country)"
                >
                  <span class="flex-1 text-left text-[11px] font-semibold text-muted-foreground/60 group-hover:text-foreground transition-colors">
                    {{ countryGroup.country }}
                  </span>
                  <span class="text-[10px] text-muted-foreground/40 mr-0.5">
                    {{ countryGroup.competitions.length }}
                  </span>
                  <ChevronDown
                    :class="[
                      'w-3 h-3 text-muted-foreground/30 transition-transform duration-200 shrink-0',
                      isCountryOpen(countryGroup.country) ? 'rotate-180' : '',
                    ]"
                  />
                </button>

                <!-- Competitions list -->
                <Transition
                  enter-active-class="transition-all duration-200 overflow-hidden"
                  enter-from-class="opacity-0 max-h-0"
                  enter-to-class="opacity-100 max-h-[500px]"
                  leave-active-class="transition-all duration-200 overflow-hidden"
                  leave-from-class="opacity-100 max-h-[500px]"
                  leave-to-class="opacity-0 max-h-0"
                >
                  <div v-if="isCountryOpen(countryGroup.country)" class="ml-2 pl-2 border-l border-border/60 space-y-0.5 mt-0.5 mb-1">
                    <button
                      v-for="comp in countryGroup.competitions"
                      :key="comp.id"
                      :class="[
                        'w-full flex items-center gap-2 px-2 py-1 rounded-md text-xs transition-colors text-left',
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
            </div>
          </Transition>

        </div>

        <p v-if="!leaguesData?.length" class="text-xs text-muted-foreground/50 px-1 py-2">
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
