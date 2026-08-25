<script setup lang="ts">
import {
  Activity,
  BarChart3,
  BookOpen,
  ChartNoAxesCombined,
  Cloud,
  FlaskConical,
  Gauge,
  History,
  LifeBuoy,
  Sparkles,
  Trophy,
  Zap,
} from 'lucide-vue-next'

withDefaults(defineProps<{
  collapsed?: boolean
  mobile?: boolean
}>(), {
  collapsed: false,
  mobile: false,
})

const emit = defineEmits<{
  navigate: []
}>()

const route = useRoute()

const groups = [
  {
    label: 'Workspace',
    items: [
      { label: 'Dashboard', to: '/', icon: Gauge },
      { label: 'Value Bets', to: '/value-bets', icon: ChartNoAxesCombined, tour: 'value-bets-link' },
    ],
  },
  {
    label: 'Analysis',
    items: [
      { label: 'Standings', to: '/standings', icon: Trophy },
      { label: 'Akurasi', to: '/accuracy', icon: BarChart3, tour: 'accuracy-link' },
      { label: 'Backtest', to: '/backtest', icon: FlaskConical },
      { label: 'Riwayat', to: '/history', icon: History },
    ],
  },
  {
    label: 'Data operations',
    items: [
      { label: 'Tier A', to: '/tier-a', icon: Zap },
      { label: 'Tier B & C', to: '/tier-b', icon: Cloud },
    ],
  },
]

function isActive(to: string) {
  if (to === '/') return route.path === '/'
  return route.path === to || route.path.startsWith(`${to}/`)
}
</script>

<template>
  <aside
    :class="[
      'flex h-full flex-col overflow-hidden border-r border-sidebar-border bg-sidebar text-sidebar-foreground transition-[width] duration-200',
      collapsed && !mobile ? 'w-[72px]' : 'w-64',
    ]"
  >
    <div :class="['flex h-16 shrink-0 items-center border-b border-sidebar-border', collapsed && !mobile ? 'justify-center px-3' : 'px-4']">
      <BrandMark :compact="collapsed && !mobile" />
    </div>

    <nav data-tour="sidebar-nav" class="flex-1 overflow-y-auto px-3 py-4">
      <div v-for="(group, groupIndex) in groups" :key="group.label" :class="groupIndex ? 'mt-5' : ''">
        <p v-if="!collapsed || mobile" class="mb-2 px-3 text-[9px] font-bold uppercase tracking-[0.18em] text-muted-foreground/70">
          {{ group.label }}
        </p>
        <div class="space-y-1">
          <NuxtLink
            v-for="item in group.items"
            :key="item.to"
            :to="item.to"
            :title="collapsed && !mobile ? item.label : undefined"
            :data-tour="item.tour"
            :class="[
              'group relative flex h-10 items-center rounded-xl text-sm font-semibold transition-colors',
              collapsed && !mobile ? 'justify-center px-2' : 'gap-3 px-3',
              isActive(item.to)
                ? 'bg-sidebar-accent text-sidebar-accent-foreground'
                : 'text-muted-foreground hover:bg-muted/65 hover:text-foreground',
            ]"
            @click="emit('navigate')"
          >
            <span
              v-if="isActive(item.to)"
              class="absolute inset-y-2 left-0 w-0.5 rounded-r-full bg-brand-blue"
            />
            <component :is="item.icon" class="size-[17px] shrink-0" />
            <span v-if="!collapsed || mobile" class="truncate">{{ item.label }}</span>
          </NuxtLink>
        </div>
      </div>

      <div class="mt-5">
        <p v-if="!collapsed || mobile" class="mb-2 px-3 text-[9px] font-bold uppercase tracking-[0.18em] text-muted-foreground/70">
          Events
        </p>
        <NuxtLink
          to="/world-cup"
          :title="collapsed && !mobile ? 'FIFA World Cup 2026' : undefined"
          :class="[
            'group relative flex min-h-11 items-center rounded-xl border border-brand-yellow/55 bg-brand-yellow/15 font-semibold text-brand-ink transition-colors hover:bg-brand-yellow/25',
            collapsed && !mobile ? 'justify-center px-2' : 'gap-3 px-3',
            isActive('/world-cup') ? 'ring-1 ring-brand-yellow/70' : '',
          ]"
          @click="emit('navigate')"
        >
          <Trophy class="size-[17px] shrink-0" />
          <span v-if="!collapsed || mobile" class="min-w-0 flex-1 text-xs leading-tight">FIFA World Cup 2026</span>
          <span v-if="!collapsed || mobile" class="rounded-md bg-brand-navy px-1.5 py-1 text-[8px] font-extrabold uppercase text-white">Live</span>
        </NuxtLink>
      </div>
    </nav>

    <div class="shrink-0 border-t border-sidebar-border p-3">
      <NuxtLink
        to="/manual"
        :title="collapsed && !mobile ? 'Manual Book' : undefined"
        :class="[
          'flex h-10 items-center rounded-xl text-sm font-semibold transition-colors',
          collapsed && !mobile ? 'justify-center px-2' : 'gap-3 px-3',
          isActive('/manual') ? 'bg-sidebar-accent text-sidebar-accent-foreground' : 'text-muted-foreground hover:bg-muted hover:text-foreground',
        ]"
        @click="emit('navigate')"
      >
        <BookOpen class="size-[17px] shrink-0" />
        <span v-if="!collapsed || mobile">Manual Book</span>
      </NuxtLink>
      <div v-if="!collapsed || mobile" class="mt-3 flex items-center gap-2 rounded-xl bg-muted/60 px-3 py-2.5">
        <span class="relative flex size-2">
          <span class="absolute inline-flex size-full animate-ping rounded-full bg-success opacity-50" />
          <span class="relative inline-flex size-2 rounded-full bg-success" />
        </span>
        <span class="min-w-0 flex-1 text-[10px] font-semibold text-muted-foreground">Analyst workspace</span>
        <LifeBuoy class="size-3.5 text-muted-foreground/60" />
      </div>
    </div>
  </aside>
</template>
