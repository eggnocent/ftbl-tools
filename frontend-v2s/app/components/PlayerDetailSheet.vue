<script setup lang="ts">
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
const careerTab = ref<'club' | 'season'>('club')

// always fetch full profile when opened
watch(() => [props.open, props.name, props.fotmobPlayerId], async () => {
  if (!props.open || !props.name) return
  loading.value = true; error.value = null; data.value = null; per90.value = false
  try {
    data.value = await $fetch(`/players/detail`, {
      baseURL: config.public.apiBase,
      query: {
        name: props.name,
        team: props.team || undefined,
        player_id: props.fotmobPlayerId || undefined,
      },
    })
  } catch (e: any) {
    const pid = props.fotmobPlayerId
    const detail = e?.data?.detail || ''
    error.value = pid
      ? `Profile/player stats belum tersedia untuk FotMob player ID ${pid}.\nLineup data tetap tersedia (rating & statistik match ada di tab Lineup).`
      : (detail || 'Player profile belum tersedia.')
  } finally {
    loading.value = false
  }
})

// ── Computed helpers ──
const playerId = computed(() => data.value?.player_id || props.fotmobPlayerId || null)
const photoUrl = computed(() =>
  playerId.value ? `https://images.fotmob.com/image_resources/playerimages/${playerId.value}.png` : null
)

const info = computed(() => data.value?.info || {})
const pinfo = computed(() => {
  const m: Record<string, any> = {}
  for (const x of (info.value.playerInformation || [])) m[x.title] = x
  return m
})
function infoVal(title: string): string {
  const x = pinfo.value[title]
  if (!x) return '—'
  const v = x.value
  if (!v) return '—'
  if (v.fallback) return String(v.fallback)
  if (v.numberValue != null) return String(v.numberValue)
  return '—'
}
function infoDate(title: string): string {
  const x = pinfo.value[title]
  const d = x?.value?.dateValue || x?.value?.fallback?.utcTime
  if (!d) return '—'
  return new Date(d).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })
}

const positions = computed(() => info.value.positionDescription?.positions || [])
const primaryPos = computed(() =>
  info.value.positionDescription?.primaryPosition?.label
  || positions.value.find((p: any) => p.isMainPosition)?.strPos?.label
  || data.value?.position || props.graphStats?.position_label || '—'
)
const otherPositions = computed(() =>
  (info.value.positionDescription?.nonPrimaryPositions || []).map((p: any) => p.label).join(', ')
)

const traits = computed(() => info.value.traits?.items || [])
const traitsTitle = computed(() => info.value.traits?.title || 'Stats compared to similar players')

const seasonStats = computed(() => data.value?.season_stats || {})
const recent = computed(() => (data.value?.recent_matches || []))
const shotmap = computed(() => data.value?.shotmap || [])

// career history
const careerSenior = computed(() =>
  info.value.careerHistory?.careerItems?.senior?.teamEntries || []
)
const careerSeason = computed(() =>
  info.value.careerHistory?.careerItems?.senior?.seasonEntries || []
)
const careerNT = computed(() =>
  info.value.careerHistory?.careerItems?.nationalTeam?.teamEntries || []
)

function careerDates(entry: any): string {
  const s = entry.startDate ? new Date(entry.startDate).getFullYear() : '?'
  const e = entry.endDate ? new Date(entry.endDate).getFullYear() : 'now'
  return `${s} – ${e}`
}

// ── Season performance groups ──
const GROUPS: { title: string; ids: string[] }[] = [
  { title: 'Shooting', ids: ['goals', 'expected_goals', 'expected_goals_on_target', 'non_penalty_xg', 'shots', 'ShotsOnTarget', 'headed_shots'] },
  { title: 'Passing', ids: ['assists', 'expected_assists', 'successful_passes', 'successful_passes_accuracy', 'long_balls_accurate', 'long_ball_succeeeded_accuracy', 'chances_created', 'big_chance_created_team_title', 'crosses_succeeeded', 'crosses_succeeeded_accuracy'] },
  { title: 'Possession', ids: ['dribbles_succeeded', 'won_contest_subtitle', 'duel_won', 'duel_won_percentage', 'aerial_won', 'aerial_won_percentage', 'touches', 'touches_in_opp_box', 'dispossessed', 'fouls_won'] },
  { title: 'Defending', ids: ['defensive_actions', 'matchstats.headers.tackles', 'tackles_won', 'interceptions', 'blocked_scoring_attempt', 'fouls_committed', 'recoveries', 'possession_won_final_3rd', 'dribbled_past', 'clearances', 'clean_sheets', 'goals_conceded', 'xg_conceded'] },
  { title: 'Discipline', ids: ['yellow_cards', 'red_cards'] },
]
function statRows(ids: string[]) {
  const out: any[] = []
  for (const id of ids) {
    const s = seasonStats.value[id]
    if (!s) continue
    const val = per90.value && s.per90 != null
      ? Number(s.per90).toFixed(2)
      : (typeof s.value === 'number' ? (Number.isInteger(s.value) ? s.value : Number(s.value).toFixed(2)) : s.value)
    out.push({ id, title: s.title, val, pct: s.percentile ?? 0 })
  }
  return out
}
function barColor(pct: number): string {
  if (pct >= 67) return 'bg-emerald-500'
  if (pct >= 34) return 'bg-amber-400'
  return 'bg-rose-400'
}

// ── Traits hexagon ──
const hexPoints = computed(() => {
  const items = traits.value.slice(0, 6)
  const cx = 110, cy = 100, R = 72
  return items.map((t: any, i: number) => {
    const ang = (Math.PI / 2) - (i * 2 * Math.PI / 6)
    const r = R * Math.max(0.04, Math.min(1, t.value || 0))
    return {
      x: cx + r * Math.cos(ang), y: cy - r * Math.sin(ang),
      lx: cx + (R + 26) * Math.cos(ang), ly: cy - (R + 26) * Math.sin(ang),
      title: t.title, pct: Math.round((t.value || 0) * 100),
    }
  })
})
const hexPath = computed(() => hexPoints.value.map((p: any) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' '))
const hexOuter = computed(() => {
  const cx = 110, cy = 100, R = 72
  return Array.from({ length: 6 }, (_, i) => {
    const ang = (Math.PI / 2) - (i * 2 * Math.PI / 6)
    return `${(cx + R * Math.cos(ang)).toFixed(1)},${(cy - R * Math.sin(ang)).toFixed(1)}`
  }).join(' ')
})

// ── Recent matches ──
function fmtDate(m: any): string {
  const t = m?.matchDate?.utcTime
  if (!t) return '—'
  const d = new Date(t)
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
}
function matchResult(m: any): { txt: string; cls: string } {
  const hs = m.homeScore, as = m.awayScore
  if (hs == null || as == null) return { txt: '—', cls: 'text-muted-foreground' }
  const my = m.isHomeTeam ? hs : as, opp = m.isHomeTeam ? as : hs
  const r = my > opp ? 'W' : my < opp ? 'L' : 'D'
  return {
    txt: r,
    cls: r === 'W' ? 'text-emerald-600 font-bold' : r === 'L' ? 'text-rose-500 font-bold' : 'text-muted-foreground font-bold',
  }
}
function matchScore(m: any): string {
  if (m.homeScore == null) return '—'
  return `${m.homeScore}-${m.awayScore}`
}
function ratingCls(r: any): string {
  const v = Number(r)
  if (!v) return 'bg-zinc-200 text-zinc-500 dark:bg-zinc-700 dark:text-zinc-400'
  if (v >= 7.5) return 'bg-emerald-500 text-white'
  if (v >= 6.5) return 'bg-amber-400 text-white'
  return 'bg-rose-400 text-white'
}
function leagueInitials(name: string): string {
  if (!name) return '?'
  if (name.toLowerCase().includes('world cup')) return 'WC'
  if (name.toLowerCase().includes('laliga') || name.toLowerCase().includes('la liga')) return 'LL'
  if (name.toLowerCase().includes('friendl')) return 'FR'
  if (name.toLowerCase().includes('champions')) return 'CL'
  if (name.toLowerCase().includes('europa')) return 'EL'
  if (name.toLowerCase().includes('copa')) return 'CR'
  return name.slice(0, 2).toUpperCase()
}
function leagueColor(name: string): string {
  if (!name) return 'bg-zinc-400'
  const n = name.toLowerCase()
  if (n.includes('world cup')) return 'bg-red-600'
  if (n.includes('laliga') || n.includes('la liga')) return 'bg-orange-500'
  if (n.includes('champions')) return 'bg-blue-600'
  if (n.includes('europa')) return 'bg-orange-400'
  if (n.includes('friendl')) return 'bg-zinc-500'
  return 'bg-indigo-500'
}

function fmtVal(v: any, digits = 0): string {
  if (v == null || v === '' || v === false) return '—'
  const n = Number(v)
  if (!Number.isFinite(n)) return String(v)
  return digits > 0 ? n.toFixed(digits).replace(/\.?0+$/, '') : String(n)
}
function fmtMoney(v: any): string {
  if (!v) return '—'
  const m = Number(v) / 1e6
  return `€${m >= 1 ? m.toFixed(1) : (Number(v)/1e3).toFixed(0)+'k'}M`
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="fixed inset-0 z-50 flex justify-end">
      <div class="absolute inset-0 bg-black/50" @click="emit('close')" />

      <!-- Sheet panel -->
      <div class="relative w-full max-w-lg h-full bg-background shadow-2xl overflow-y-auto flex flex-col">

        <!-- ── HEADER ── -->
        <div class="bg-[#1a3a5c] text-white flex-shrink-0">
          <div class="px-5 pt-4 pb-0 flex items-start justify-between">
            <div class="flex items-center gap-3">
              <!-- Player photo -->
              <div class="w-16 h-16 rounded-full bg-white/10 overflow-hidden flex-shrink-0 border-2 border-white/20">
                <img
                  v-if="photoUrl"
                  :src="photoUrl"
                  :alt="name || ''"
                  class="w-full h-full object-cover object-top"
                  @error="($event.target as HTMLImageElement).style.display='none'"
                />
                <div v-else class="w-full h-full flex items-center justify-center text-white/40 text-2xl">👤</div>
              </div>
              <div>
                <h2 class="text-xl font-bold leading-tight">{{ name }}</h2>
                <p class="text-sm text-blue-200 mt-0.5 flex items-center gap-1">
                  <span>{{ team }}</span>
                </p>
              </div>
            </div>
            <button class="text-white/60 hover:text-white text-2xl leading-none mt-1" @click="emit('close')">×</button>
          </div>

          <!-- Position below name in header -->
          <div v-if="!loading && data" class="px-5 pb-3 mt-1 text-sm text-blue-100">
            {{ primaryPos }}
            <span v-if="otherPositions" class="text-blue-300"> · {{ otherPositions }}</span>
          </div>
        </div>

        <!-- Loading -->
        <div v-if="loading" class="flex-1 flex items-center justify-center">
          <div class="text-center text-muted-foreground text-sm py-12">
            <div class="animate-spin w-8 h-8 border-2 border-primary border-t-transparent rounded-full mx-auto mb-3" />
            Memuat profil pemain…
          </div>
        </div>

        <!-- Error -->
        <div v-else-if="error && !data" class="flex-1 flex flex-col items-center justify-center gap-3 p-6">
          <div class="w-10 h-10 rounded-full bg-muted flex items-center justify-center text-muted-foreground text-lg">?</div>
          <p class="text-muted-foreground text-sm text-center whitespace-pre-line leading-relaxed">{{ error }}</p>
          <p v-if="fotmobPlayerId" class="text-[10px] font-mono text-muted-foreground/60">fotmob_player_id: {{ fotmobPlayerId }}</p>
        </div>

        <!-- ── CONTENT ── -->
        <div v-else-if="data" class="flex-1 p-4 space-y-4">

          <!-- Bio grid -->
          <div class="bg-card rounded-xl border border-border p-4 grid grid-cols-2 gap-y-3 text-sm">
            <div>
              <div class="font-semibold">{{ data.height_cm ? data.height_cm + ' cm' : '—' }}</div>
              <div class="text-xs text-muted-foreground">Height</div>
            </div>
            <div>
              <div class="font-semibold">{{ data.shirt_number ?? '—' }}</div>
              <div class="text-xs text-muted-foreground">Shirt</div>
            </div>
            <div>
              <div class="font-semibold">{{ data.age ? data.age + ' years' : '—' }}</div>
              <div class="text-xs text-muted-foreground">{{ infoVal('Age') !== '—' ? infoVal('Age') + ' yrs' : '' }}Age</div>
            </div>
            <div>
              <div class="font-semibold">{{ data.preferred_foot || '—' }}</div>
              <div class="text-xs text-muted-foreground">Preferred foot</div>
            </div>
            <div>
              <div class="font-semibold">{{ infoVal('Country') }}</div>
              <div class="text-xs text-muted-foreground">Country</div>
            </div>
            <div>
              <div class="font-semibold">{{ fmtMoney(data.market_value_eur) }}</div>
              <div class="text-xs text-muted-foreground">Transfer value</div>
            </div>
            <div class="col-span-2" v-if="infoDate('Contract end') !== '—'">
              <div class="font-semibold">{{ infoDate('Contract end') }}</div>
              <div class="text-xs text-muted-foreground">Contract end</div>
            </div>
          </div>

          <!-- Position + Traits row -->
          <div class="grid grid-cols-2 gap-3">
            <!-- Position pitch -->
            <div class="bg-card rounded-xl border border-border p-3">
              <p class="text-xs font-semibold mb-1">Position</p>
              <p class="text-xs text-primary font-medium">{{ primaryPos }}</p>
              <p v-if="otherPositions" class="text-[10px] text-muted-foreground mt-0.5">{{ otherPositions }}</p>
              <!-- Simplified pitch SVG -->
              <svg viewBox="0 0 100 140" class="w-full mt-2 rounded" style="background:#2d5a27">
                <!-- pitch lines -->
                <rect x="5" y="5" width="90" height="130" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.8"/>
                <line x1="5" y1="70" x2="95" y2="70" stroke="rgba(255,255,255,0.3)" stroke-width="0.8"/>
                <circle cx="50" cy="70" r="12" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.8"/>
                <rect x="25" y="5" width="50" height="18" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.8"/>
                <rect x="25" y="117" width="50" height="18" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.8"/>
                <!-- position dots -->
                <g v-for="pos in positions" :key="pos.position">
                  <circle
                    v-if="pos.pitchPositionData"
                    :cx="100 - (pos.pitchPositionData.right * 100)"
                    :cy="pos.pitchPositionData.top * 140"
                    :r="pos.isMainPosition ? 5 : 3.5"
                    :fill="pos.isMainPosition ? '#60a5fa' : 'rgba(255,255,255,0.5)'"
                    stroke="white"
                    stroke-width="0.8"
                  />
                  <text
                    v-if="pos.pitchPositionData && pos.strPosShort"
                    :x="100 - (pos.pitchPositionData.right * 100)"
                    :y="pos.pitchPositionData.top * 140 + 1"
                    text-anchor="middle"
                    dominant-baseline="middle"
                    font-size="3"
                    fill="white"
                    font-weight="bold"
                  >{{ pos.strPosShort.label }}</text>
                </g>
              </svg>
            </div>

            <!-- Traits radar -->
            <div class="bg-card rounded-xl border border-border p-3" v-if="traits.length">
              <p class="text-xs font-semibold mb-0.5">Player traits</p>
              <p class="text-[10px] text-muted-foreground mb-1">{{ traitsTitle }}</p>
              <svg viewBox="0 0 220 200" class="w-full">
                <polygon :points="hexOuter" fill="none" stroke="currentColor" class="text-border" stroke-width="1.2"/>
                <polygon :points="hexPath" fill="rgba(59,130,246,0.3)" stroke="rgb(59,130,246)" stroke-width="1.5"/>
                <g v-for="(p, i) in hexPoints" :key="i">
                  <text :x="p.lx" :y="p.ly - 2" text-anchor="middle" font-size="8" font-weight="bold" class="fill-foreground">{{ p.pct }}%</text>
                  <text :x="p.lx" :y="p.ly + 8" text-anchor="middle" font-size="7" class="fill-muted-foreground">{{ p.title }}</text>
                </g>
              </svg>
            </div>
          </div>

          <!-- Season summary card -->
          <div class="bg-card rounded-xl border border-border overflow-hidden">
            <div class="px-4 py-2.5 border-b border-border flex items-center gap-2">
              <span class="font-semibold text-sm">{{ data.league }}</span>
              <span class="text-xs text-muted-foreground">{{ data.season }}</span>
            </div>
            <div class="p-4">
              <div class="grid grid-cols-4 gap-3 text-center">
                <div>
                  <div class="text-xl font-bold">{{ fmtVal(data.goals) }}</div>
                  <div class="text-[11px] text-muted-foreground">Goals</div>
                </div>
                <div>
                  <div class="text-xl font-bold">{{ fmtVal(data.assists) }}</div>
                  <div class="text-[11px] text-muted-foreground">Assists</div>
                </div>
                <div>
                  <div class="text-xl font-bold">{{ fmtVal(data.appearances) }}</div>
                  <div class="text-[11px] text-muted-foreground">Matches</div>
                </div>
                <div>
                  <div class="text-xl font-bold">{{ fmtVal(data.minutes) }}</div>
                  <div class="text-[11px] text-muted-foreground">Minutes</div>
                </div>
              </div>
              <div class="grid grid-cols-3 gap-3 text-center mt-3">
                <div>
                  <div class="inline-block px-3 py-0.5 rounded text-sm font-bold" :class="ratingCls(data.avg_rating)">
                    {{ data.avg_rating ?? '—' }}
                  </div>
                  <div class="text-[11px] text-muted-foreground mt-1">Rating</div>
                </div>
                <div>
                  <div class="text-xl font-bold flex items-center justify-center gap-1">
                    <span class="inline-block w-3 h-3 bg-amber-400 rounded-sm" />
                    {{ fmtVal(data.yellow_cards) }}
                  </div>
                  <div class="text-[11px] text-muted-foreground">Yellow</div>
                </div>
                <div>
                  <div class="text-xl font-bold flex items-center justify-center gap-1">
                    <span class="inline-block w-3 h-3 bg-rose-500 rounded-sm" />
                    {{ fmtVal(data.red_cards) }}
                  </div>
                  <div class="text-[11px] text-muted-foreground">Red</div>
                </div>
              </div>
            </div>
          </div>

          <!-- Match stats (recent matches) -->
          <div v-if="recent.length" class="bg-card rounded-xl border border-border overflow-hidden">
            <div class="px-4 py-2.5 border-b border-border flex items-center justify-between">
              <span class="font-semibold text-sm">Match stats</span>
              <span class="text-xs text-muted-foreground">{{ recent.length }} matches</span>
            </div>
            <!-- Column headers -->
            <div class="px-3 py-1.5 grid text-[10px] text-muted-foreground font-semibold uppercase border-b border-border/50"
              style="grid-template-columns: 52px 1fr 32px 28px 20px 20px 20px 20px 32px">
              <span>Date</span>
              <span>Opponent</span>
              <span class="text-center">Score</span>
              <span class="text-center">Min</span>
              <span class="text-center">⚽</span>
              <span class="text-center">🅰️</span>
              <span class="text-center">🟨</span>
              <span class="text-center">🟥</span>
              <span class="text-center">Rtg</span>
            </div>
            <div class="divide-y divide-border/30 max-h-72 overflow-y-auto">
              <div
                v-for="m in recent.slice(0, 30)"
                :key="m.id"
                class="px-3 py-1.5 grid items-center text-xs gap-1"
                style="grid-template-columns: 52px 1fr 32px 28px 20px 20px 20px 20px 32px"
              >
                <!-- Date + league badge -->
                <div class="flex items-center gap-1">
                  <span
                    class="text-[9px] font-bold px-1 py-0.5 rounded text-white flex-shrink-0"
                    :class="leagueColor(m.leagueName)"
                    :title="m.leagueName"
                  >{{ leagueInitials(m.leagueName) }}</span>
                  <span class="text-muted-foreground text-[10px] leading-none">{{ fmtDate(m) }}</span>
                </div>
                <!-- Opponent -->
                <span class="truncate">{{ m.opponentTeamName }}</span>
                <!-- Score: W/D/L + score -->
                <div class="text-center">
                  <span :class="matchResult(m).cls" class="text-[10px]">{{ matchResult(m).txt }}</span>
                  <span class="text-muted-foreground ml-0.5 text-[10px]">{{ matchScore(m) }}</span>
                </div>
                <!-- Minutes -->
                <span class="text-center text-muted-foreground">{{ m.minutesPlayed ?? '—' }}</span>
                <!-- Goals -->
                <span class="text-center font-semibold">{{ m.goals || 0 }}</span>
                <!-- Assists -->
                <span class="text-center font-semibold">{{ m.assists || 0 }}</span>
                <!-- Yellow -->
                <span class="text-center">
                  <span v-if="m.yellowCards" class="inline-block w-2.5 h-3 bg-amber-400 rounded-[1px]" />
                  <span v-else class="text-muted-foreground text-[10px]">0</span>
                </span>
                <!-- Red -->
                <span class="text-center">
                  <span v-if="m.redCards" class="inline-block w-2.5 h-3 bg-rose-500 rounded-[1px]" />
                  <span v-else class="text-muted-foreground text-[10px]">0</span>
                </span>
                <!-- Rating -->
                <span class="text-center">
                  <span
                    class="text-[10px] font-bold px-1.5 py-0.5 rounded"
                    :class="ratingCls(m.ratingProps?.rating)"
                  >{{ m.ratingProps?.rating || '—' }}</span>
                </span>
              </div>
            </div>
          </div>

          <!-- Season performance -->
          <div v-if="Object.keys(seasonStats).length" class="bg-card rounded-xl border border-border overflow-hidden">
            <div class="px-4 py-2.5 border-b border-border flex items-center justify-between">
              <span class="font-semibold text-sm">Season performance</span>
              <div class="flex text-xs rounded-lg overflow-hidden border border-border">
                <button class="px-3 py-1 transition-colors" :class="!per90 ? 'bg-foreground text-background' : 'hover:bg-muted'" @click="per90 = false">Total</button>
                <button class="px-3 py-1 transition-colors" :class="per90 ? 'bg-foreground text-background' : 'hover:bg-muted'" @click="per90 = true">Per 90</button>
              </div>
            </div>
            <div class="p-4 space-y-4">
              <div v-for="g in GROUPS" :key="g.title">
                <template v-if="statRows(g.ids).length">
                  <p class="text-xs font-bold uppercase tracking-wider text-muted-foreground mb-2">{{ g.title }}</p>
                  <div class="space-y-2">
                    <div v-for="row in statRows(g.ids)" :key="row.id" class="flex items-center gap-3">
                      <span class="text-sm flex-1 min-w-0 truncate">{{ row.title }}</span>
                      <span class="text-sm font-semibold tabular-nums w-14 text-right shrink-0">{{ row.val }}</span>
                      <div class="w-28 h-1.5 bg-muted rounded-full overflow-hidden shrink-0">
                        <div class="h-full rounded-full transition-all" :class="barColor(row.pct)" :style="{ width: row.pct + '%' }" />
                      </div>
                    </div>
                  </div>
                </template>
              </div>
              <p class="text-[10px] text-muted-foreground">Bar = percentile vs similar position (FotMob)</p>
            </div>
          </div>

          <!-- Career -->
          <div v-if="careerSenior.length || careerNT.length" class="bg-card rounded-xl border border-border overflow-hidden">
            <div class="px-4 py-2.5 border-b border-border flex items-center justify-between">
              <span class="font-semibold text-sm">Career</span>
              <div class="flex text-xs rounded-lg overflow-hidden border border-border">
                <button class="px-3 py-1 transition-colors" :class="careerTab === 'club' ? 'bg-foreground text-background' : 'hover:bg-muted'" @click="careerTab = 'club'">Club</button>
                <button class="px-3 py-1 transition-colors" :class="careerTab === 'season' ? 'bg-foreground text-background' : 'hover:bg-muted'" @click="careerTab = 'season'">Season</button>
              </div>
            </div>

            <!-- Club tab -->
            <div v-if="careerTab === 'club'" class="divide-y divide-border/50">
              <div v-if="careerSenior.length" class="px-4 py-2 text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Senior career</div>
              <div v-for="c in careerSenior" :key="c.teamId" class="px-4 py-2.5 flex items-center gap-3 text-sm">
                <div class="flex-1 min-w-0">
                  <div class="font-medium truncate">{{ c.team }}</div>
                  <div class="text-[11px] text-muted-foreground">{{ careerDates(c) }}</div>
                </div>
                <div class="text-right shrink-0">
                  <span class="font-semibold">{{ c.appearances }}</span>
                  <span class="text-muted-foreground text-xs ml-1">apps</span>
                </div>
                <div class="text-right shrink-0 w-10">
                  <span class="font-semibold">{{ c.goals }}</span>
                  <span class="text-muted-foreground text-xs ml-1">G</span>
                </div>
              </div>
              <div v-if="careerNT.length" class="px-4 py-2 text-[10px] font-bold uppercase tracking-wider text-muted-foreground border-t border-border">National team</div>
              <div v-for="c in careerNT" :key="c.teamId" class="px-4 py-2.5 flex items-center gap-3 text-sm">
                <div class="flex-1 min-w-0">
                  <div class="font-medium truncate">{{ c.team }}</div>
                  <div class="text-[11px] text-muted-foreground">{{ careerDates(c) }}</div>
                </div>
                <div class="text-right shrink-0">
                  <span class="font-semibold">{{ c.appearances }}</span>
                  <span class="text-muted-foreground text-xs ml-1">apps</span>
                </div>
                <div class="text-right shrink-0 w-10">
                  <span class="font-semibold">{{ c.goals }}</span>
                  <span class="text-muted-foreground text-xs ml-1">G</span>
                </div>
              </div>
            </div>

            <!-- Season tab -->
            <div v-else-if="careerTab === 'season'" class="divide-y divide-border/50">
              <div
                v-for="s in careerSeason.slice(0, 10)"
                :key="s.seasonName"
                class="px-4 py-2.5 text-sm"
              >
                <div class="flex items-center justify-between gap-3">
                  <span class="font-medium">{{ s.seasonName }}</span>
                  <div class="flex items-center gap-3 text-right text-xs">
                    <div><span class="font-semibold">{{ s.appearances }}</span><span class="text-muted-foreground ml-1">apps</span></div>
                    <div><span class="font-semibold">{{ s.goals }}</span><span class="text-muted-foreground ml-1">G</span></div>
                    <div v-if="s.rating?.rating">
                      <span class="px-1.5 py-0.5 rounded text-[10px] font-bold" :class="ratingCls(s.rating.rating)">{{ s.rating.rating }}</span>
                    </div>
                  </div>
                </div>
                <!-- per-tournament breakdown -->
                <div v-if="s.tournamentStats?.length" class="mt-1 space-y-0.5 pl-2">
                  <div v-for="t in s.tournamentStats" :key="t.tournamentId" class="flex items-center justify-between text-xs text-muted-foreground">
                    <span class="truncate">{{ t.leagueName }}</span>
                    <span class="shrink-0 ml-2">{{ t.appearances }} apps · {{ t.goals }}G · {{ t.assists }}A</span>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <!-- Shot map -->
          <div v-if="shotmap.length" class="bg-card rounded-xl border border-border p-4">
            <p class="font-semibold text-sm mb-1">Season shot map</p>
            <p class="text-xs text-muted-foreground mb-2">{{ shotmap.length }} shots</p>
            <svg viewBox="0 0 100 60" class="w-full rounded-lg" style="background:#2d5a27">
              <rect x="0" y="0" width="100" height="60" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.5"/>
              <rect x="78" y="20" width="22" height="20" fill="none" stroke="rgba(255,255,255,0.3)" stroke-width="0.5"/>
              <circle v-for="(s, i) in shotmap" :key="i"
                :cx="s.x ?? 50" :cy="60 - (s.y ?? 30) * 0.6" r="1.5"
                :fill="s.eventType === 'Goal' ? '#10b981' : '#f87171'"
                fill-opacity="0.85"
              />
            </svg>
            <div class="flex gap-4 mt-2 text-xs text-muted-foreground">
              <span class="flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-full bg-emerald-500 inline-block"/>Goal</span>
              <span class="flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-full bg-rose-400 inline-block"/>Miss</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
