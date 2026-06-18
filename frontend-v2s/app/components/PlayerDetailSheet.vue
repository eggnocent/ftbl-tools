<script setup lang="ts">
// Halaman detail pemain ala FotMob — buka saat klik pemain di lineup.
// Utama: graph stats dari GET /matches/{match_id}/player-stats.
// Fallback legacy: GET /players/detail?name=&team=.
import { ref, watch, computed } from 'vue'

const props = defineProps<{
  open: boolean
  name: string | null
  team: string | null
  fotmobPlayerId?: string | null
  graphStats?: Record<string, any> | null
  statsType?: string | null
  debugInfo?: Record<string, any> | null
}>()
const emit = defineEmits<{ (e: 'close'): void }>()

const config = useRuntimeConfig()
const data = ref<any | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const per90 = ref(false)

watch(() => [props.open, props.name], async () => {
  if (!props.open || !props.name) return
  if (props.graphStats) {
    data.value = null
    error.value = null
    loading.value = false
    per90.value = false
    return
  }
  loading.value = true; error.value = null; data.value = null; per90.value = false
  try {
    data.value = await $fetch(`/players/detail`, {
      baseURL: config.public.apiBase,
      query: { name: props.name, team: props.team || undefined },
    })
  } catch (e: any) {
    error.value = e?.data?.detail || 'Player profile stats belum tersedia untuk pemain ini.'
  } finally {
    loading.value = false
  }
})

const info = computed(() => data.value?.info || {})
const pinfo = computed(() => {
  const m: Record<string, any> = {}
  for (const x of (info.value.playerInformation || [])) m[x.title] = x.value
  return m
})
function infoVal(title: string): string {
  const v = pinfo.value[title]
  if (v == null) return '-'
  if (typeof v === 'object') return v.fallback ?? v.numberValue ?? '-'
  return String(v)
}
const mainPos = computed(() =>
  props.graphStats?.position_label
  || props.graphStats?.position
  || info.value.positionDescription?.primaryPosition?.label
  || info.value.positionDescription?.positions?.[0]?.strPos?.label || '-')
const traits = computed(() => info.value.traits?.items || [])

const seasonStats = computed(() => data.value?.season_stats || {})
const recent = computed(() => data.value?.recent_matches || [])
const shotmap = computed(() => data.value?.shotmap || [])

// ── Season performance: grup id → judul (urutan ala FotMob) ──
const GROUPS: { title: string; ids: string[] }[] = [
  { title: 'Shooting', ids: ['goals', 'expected_goals', 'non_penalty_xg', 'shots', 'shots_on_target', 'headed_shots'] },
  { title: 'Passing', ids: ['assists', 'expected_assists', 'accurate_passes', 'pass_accuracy', 'accurate_long_balls', 'long_ball_accuracy', 'chances_created', 'big_chances_created', 'successful_crosses', 'cross_accuracy'] },
  { title: 'Possession', ids: ['successful_dribbles', 'dribbles', 'dribbles_success_rate', 'duels_won', 'duels_won_percentage', 'aerials_won', 'aerials_won_percentage', 'touches', 'touches_in_opposition_box', 'dispossessed', 'fouls_won'] },
  { title: 'Defending', ids: ['defensive_actions', 'tackles', 'tackles_won', 'interceptions', 'blocked_scoring_attempt', 'fouls_committed', 'recoveries', 'possession_won_final_3rd', 'dribbled_past', 'clearances', 'clean_sheets', 'goals_conceded', 'expected_goals_conceded'] },
  { title: 'Discipline', ids: ['yellow_cards', 'red_cards'] },
]
function statRows(ids: string[]) {
  const out: any[] = []
  for (const id of ids) {
    const s = seasonStats.value[id]
    if (!s) continue
    const val = per90.value && s.per90 != null ? Number(s.per90).toFixed(2) : s.value
    out.push({ id, title: s.title, val, pct: s.percentile ?? 0 })
  }
  return out
}
function barColor(pct: number): string {
  if (pct >= 67) return 'bg-emerald-500'
  if (pct >= 34) return 'bg-orange-400'
  return 'bg-rose-400'
}

// ── Traits hexagon (6 titik, value 0-1) ──
const hexPoints = computed(() => {
  const items = traits.value.slice(0, 6)
  const cx = 110, cy = 95, R = 70
  return items.map((t: any, i: number) => {
    const ang = (Math.PI / 2) - (i * 2 * Math.PI / 6)  // mulai atas, searah jarum jam
    const r = R * Math.max(0.05, Math.min(1, t.value || 0))
    return {
      x: cx + r * Math.cos(ang), y: cy - r * Math.sin(ang),
      lx: cx + (R + 22) * Math.cos(ang), ly: cy - (R + 22) * Math.sin(ang),
      title: t.title, pct: Math.round((t.value || 0) * 100),
    }
  })
})
const hexPath = computed(() => hexPoints.value.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' '))
const hexOuter = computed(() => {
  const cx = 110, cy = 95, R = 70
  return Array.from({ length: 6 }, (_, i) => {
    const ang = (Math.PI / 2) - (i * 2 * Math.PI / 6)
    return `${(cx + R * Math.cos(ang)).toFixed(1)},${(cy - R * Math.sin(ang)).toFixed(1)}`
  }).join(' ')
})

function fmtDate(m: any): string {
  const t = m?.matchDate?.utcTime
  if (!t) return '-'
  const d = new Date(t)
  return d.toLocaleDateString('id-ID', { day: 'numeric', month: 'short' })
}
function result(m: any): { txt: string; cls: string } {
  const hs = m.homeScore, as = m.awayScore
  if (hs == null || as == null) return { txt: '-', cls: 'text-muted-foreground' }
  const my = m.isHomeTeam ? hs : as, opp = m.isHomeTeam ? as : hs
  const r = my > opp ? 'W' : my < opp ? 'L' : 'D'
  return { txt: `${r} ${hs}-${as}`, cls: r === 'W' ? 'text-emerald-600' : r === 'L' ? 'text-rose-500' : 'text-muted-foreground' }
}
function ratingCls(r: any): string {
  const v = Number(r)
  if (!v) return 'bg-muted text-muted-foreground'
  if (v >= 7.5) return 'bg-emerald-500 text-white'
  if (v >= 6.5) return 'bg-orange-400 text-white'
  return 'bg-rose-400 text-white'
}

function fmtMetric(value: any, digits = 2): string {
  if (value == null || value === '') return '—'
  const num = Number(value)
  if (!Number.isFinite(num)) return String(value)
  return num.toFixed(digits).replace(/\.?0+$/, '')
}

const graphMetricRows = computed(() => {
  const s = props.graphStats || {}
  return [
    ['Rating', s.rating, 2],
    ['Minutes', s.minutes_played, 0],
    ['Goals', s.goals, 0],
    ['Assists', s.assists, 0],
    ['Shots', s.shots, 0],
    ['Shots on target', s.shots_on_target, 0],
    ['xG', s.xg, 2],
    ['xA', s.xa, 2],
    ['Passes', s.passes, 0],
    ['Accurate passes', s.accurate_passes, 0],
    ['Pass accuracy', s.pass_accuracy, 2],
    ['Chances created', s.chances_created, 0],
    ['Tackles', s.tackles, 0],
    ['Interceptions', s.interceptions, 0],
    ['Clearances', s.clearances, 0],
    ['Saves', s.saves, 0],
  ] as [string, any, number][]
})

const statsTypeLabel = computed(() =>
  props.statsType === 'PREMATCH_PLAYER_PROFILE_STATS'
    ? 'Pre-match player profile stats'
    : 'Player season profile'
)
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="fixed inset-0 z-50 flex justify-end">
      <div class="absolute inset-0 bg-black/40" @click="emit('close')" />
      <div class="relative w-full max-w-xl h-full bg-background shadow-2xl overflow-y-auto">
        <!-- Header -->
        <div class="sticky top-0 z-10 bg-emerald-700 text-white px-5 py-4 flex items-start justify-between">
          <div>
            <h2 class="text-xl font-bold leading-tight">{{ name }}</h2>
            <p class="text-sm text-emerald-100 mt-0.5">{{ team }} · {{ mainPos }}</p>
          </div>
          <button class="text-emerald-100 hover:text-white text-2xl leading-none" @click="emit('close')">×</button>
        </div>

        <div v-if="loading" class="p-6 text-center text-muted-foreground text-sm">Memuat…</div>
        <div v-else-if="graphStats" class="p-5 space-y-5">
          <div class="bg-card rounded-2xl border border-border p-4 space-y-3">
            <div class="flex items-start justify-between gap-4">
              <div>
                <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">{{ statsTypeLabel }}</p>
                <p class="text-sm text-muted-foreground mt-1">
                  {{ graphStats.position_label || graphStats.position || '—' }}
                  <span v-if="fotmobPlayerId"> · FotMob ID {{ fotmobPlayerId }}</span>
                </p>
              </div>
              <span
                class="text-xs px-2 py-1 rounded-md font-semibold"
                :class="graphStats.in_lineup ? 'bg-emerald-100 text-emerald-700' : 'bg-muted text-muted-foreground'"
              >
                {{ graphStats.in_lineup ? 'Lineup linked' : 'Squad row' }}
              </span>
            </div>
            <div class="grid grid-cols-2 gap-3 text-sm">
              <div><div class="font-semibold">{{ graphStats.starter ? 'Starter' : graphStats.substitute ? 'Substitute' : 'Squad' }}</div><div class="text-xs text-muted-foreground">Role</div></div>
              <div><div class="font-semibold">{{ graphStats.fotmob_team_id || '—' }}</div><div class="text-xs text-muted-foreground">FotMob team</div></div>
            </div>
          </div>

          <div class="bg-card rounded-2xl border border-border overflow-hidden">
            <div class="px-4 py-3 border-b border-border bg-muted/30">
              <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground">Player season profile</p>
            </div>
            <div class="divide-y divide-border">
              <div
                v-for="[label, value, digits] in graphMetricRows"
                :key="label"
                class="px-4 py-2.5 flex items-center justify-between gap-4 text-sm"
              >
                <span class="text-muted-foreground">{{ label }}</span>
                <span class="font-semibold tabular-nums">{{ fmtMetric(value, digits) }}</span>
              </div>
            </div>
          </div>

          <div
            v-if="!graphStats"
            class="bg-card rounded-2xl border border-border p-4 text-sm text-muted-foreground"
          >
            Player profile stats belum tersedia untuk pemain ini
          </div>
        </div>
        <div v-else-if="error" class="p-6 text-center text-muted-foreground text-sm">{{ error }}</div>

        <div v-else-if="data" class="p-5 space-y-6">
          <!-- Info grid + traits -->
          <div class="grid grid-cols-2 gap-x-6 gap-y-3 text-sm">
            <div><div class="font-semibold">{{ data.height_cm ? data.height_cm + ' cm' : '-' }}</div><div class="text-xs text-muted-foreground">Height</div></div>
            <div><div class="font-semibold">{{ data.shirt_number ?? '-' }}</div><div class="text-xs text-muted-foreground">Shirt</div></div>
            <div><div class="font-semibold">{{ data.age ? data.age + ' th' : '-' }}</div><div class="text-xs text-muted-foreground">Age</div></div>
            <div><div class="font-semibold">{{ data.preferred_foot || '-' }}</div><div class="text-xs text-muted-foreground">Preferred foot</div></div>
            <div><div class="font-semibold">{{ infoVal('Country') }}</div><div class="text-xs text-muted-foreground">Country</div></div>
            <div><div class="font-semibold">{{ data.market_value_eur ? '€' + (data.market_value_eur/1e6).toFixed(1) + 'M' : '-' }}</div><div class="text-xs text-muted-foreground">Transfer value</div></div>
          </div>

          <!-- Traits radar -->
          <div v-if="traits.length" class="bg-card rounded-2xl border border-border p-4">
            <p class="font-semibold mb-1">Player traits</p>
            <p class="text-xs text-muted-foreground mb-2">{{ info.traits?.title }}</p>
            <svg viewBox="0 0 220 190" class="w-full max-w-[320px] mx-auto">
              <polygon :points="hexOuter" fill="none" stroke="currentColor" class="text-border" stroke-width="1" />
              <polygon :points="hexPath" fill="rgb(16 185 129 / 0.35)" stroke="rgb(16 185 129)" stroke-width="1.5" />
              <g v-for="(p, i) in hexPoints" :key="i" class="text-[9px]">
                <text :x="p.lx" :y="p.ly" text-anchor="middle" class="fill-current text-muted-foreground">
                  <tspan font-weight="bold" class="fill-foreground">{{ p.pct }}%</tspan>
                </text>
                <text :x="p.lx" :y="p.ly + 9" text-anchor="middle" class="fill-current text-muted-foreground" font-size="8">{{ p.title }}</text>
              </g>
            </svg>
          </div>

          <!-- Season summary card -->
          <div class="bg-card rounded-2xl border border-border p-4">
            <p class="font-semibold mb-3">{{ data.league }} {{ data.season }}</p>
            <div class="grid grid-cols-4 gap-3 text-center">
              <div><div class="text-lg font-bold">{{ data.goals ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Goals</div></div>
              <div><div class="text-lg font-bold">{{ data.assists ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Assists</div></div>
              <div><div class="text-lg font-bold">{{ data.appearances ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Matches</div></div>
              <div><div class="text-lg font-bold">{{ data.minutes ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Minutes</div></div>
              <div><div class="text-lg font-bold inline-block px-2 rounded text-white" :class="ratingCls(data.avg_rating)">{{ data.avg_rating ?? '-' }}</div><div class="text-[11px] text-muted-foreground mt-1">Rating</div></div>
              <div><div class="text-lg font-bold">{{ data.yellow_cards ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Yellow</div></div>
              <div><div class="text-lg font-bold">{{ data.red_cards ?? 0 }}</div><div class="text-[11px] text-muted-foreground">Red</div></div>
            </div>
          </div>

          <!-- Season performance -->
          <div v-if="Object.keys(seasonStats).length" class="bg-card rounded-2xl border border-border p-4">
            <div class="flex items-center justify-between mb-3">
              <p class="font-semibold">Season performance</p>
              <div class="flex text-xs rounded-lg overflow-hidden border border-border">
                <button class="px-3 py-1" :class="!per90 ? 'bg-foreground text-background' : ''" @click="per90 = false">Total</button>
                <button class="px-3 py-1" :class="per90 ? 'bg-foreground text-background' : ''" @click="per90 = true">Per 90</button>
              </div>
            </div>
            <div v-for="g in GROUPS" :key="g.title" class="mb-4 last:mb-0">
              <template v-if="statRows(g.ids).length">
                <p class="text-xs font-bold uppercase tracking-wide text-muted-foreground mb-1.5">{{ g.title }}</p>
                <div v-for="row in statRows(g.ids)" :key="row.id" class="flex items-center gap-2 py-1">
                  <span class="text-sm flex-1 truncate">{{ row.title }}</span>
                  <span class="text-sm font-semibold tabular-nums w-16 text-right">{{ row.val }}</span>
                  <div class="w-24 h-1.5 bg-muted rounded-full overflow-hidden shrink-0">
                    <div class="h-full rounded-full" :class="barColor(row.pct)" :style="{ width: row.pct + '%' }" />
                  </div>
                </div>
              </template>
            </div>
            <p class="text-[10px] text-muted-foreground mt-2">Bar = percentile rank vs posisi sejenis (FotMob).</p>
          </div>

          <!-- Match log -->
          <div v-if="recent.length" class="bg-card rounded-2xl border border-border p-4">
            <p class="font-semibold mb-3">Match stats <span class="text-xs text-muted-foreground font-normal">({{ recent.length }})</span></p>
            <div class="space-y-0.5 max-h-80 overflow-y-auto">
              <div v-for="m in recent.slice(0, 25)" :key="m.id" class="flex items-center gap-2 text-xs py-1 border-b border-border/30 last:border-0">
                <span class="text-muted-foreground w-12 shrink-0">{{ fmtDate(m) }}</span>
                <span class="flex-1 truncate">{{ m.opponentTeamName }}</span>
                <span class="w-14 text-center shrink-0" :class="result(m).cls">{{ result(m).txt }}</span>
                <span class="w-8 text-right text-muted-foreground tabular-nums shrink-0">{{ m.minutesPlayed ?? 0 }}'</span>
                <span class="w-5 text-center tabular-nums shrink-0">{{ m.goals || 0 }}<span class="text-muted-foreground text-[9px]">G</span></span>
                <span class="w-9 text-center font-semibold px-1 rounded shrink-0" :class="ratingCls(m.ratingProps?.rating)">{{ m.ratingProps?.rating || '-' }}</span>
              </div>
            </div>
          </div>

          <!-- Shotmap -->
          <div v-if="shotmap.length" class="bg-card rounded-2xl border border-border p-4">
            <p class="font-semibold mb-1">Season shot map</p>
            <p class="text-xs text-muted-foreground mb-2">{{ shotmap.length }} shots</p>
            <svg viewBox="0 0 100 60" class="w-full bg-muted/40 rounded-lg">
              <rect x="0" y="0" width="100" height="60" fill="none" stroke="currentColor" class="text-border" stroke-width="0.4" />
              <rect x="78" y="20" width="22" height="20" fill="none" stroke="currentColor" class="text-border" stroke-width="0.4" />
              <circle v-for="(s, i) in shotmap" :key="i"
                :cx="s.x ? (s.x) : 50" :cy="s.y ? (60 - s.y * 0.6) : 30" r="1.3"
                :class="s.eventType === 'Goal' ? 'fill-emerald-500' : 'fill-rose-400'"
                fill-opacity="0.8" />
            </svg>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
