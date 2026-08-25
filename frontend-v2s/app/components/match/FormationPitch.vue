<script setup lang="ts">
interface Player {
  name: string
  position?: string
  number?: number | null
}

const props = defineProps<{
  // Home team (kiri → kanan)
  homeFormation: string
  homePlayers: Player[]
  homeDotClass?: string
  // Away team (kanan → kiri)
  awayFormation: string
  awayPlayers: Player[]
  awayDotClass?: string
}>()

const emit = defineEmits<{ (e: 'playerClick', name: string, side: 'home' | 'away'): void }>()

// Parse "4-2-3-1" → [1, 4, 2, 3, 1]
function parseRows(formation: string): number[] {
  const parts = formation.split('-').map(Number).filter(n => !isNaN(n) && n > 0)
  return parts.length ? [1, ...parts] : [1]
}

// Assign players ke rows berurutan
function groupByRows(players: Player[], rows: number[]): Player[][] {
  let i = 0
  return rows.map(count => {
    const row = players.slice(i, i + count)
    i += count
    return row
  })
}

const homeRows = computed(() => parseRows(props.homeFormation))
const awayRows = computed(() => parseRows(props.awayFormation))

const homeByRow = computed(() => groupByRows(props.homePlayers, homeRows.value))
const awayByRow = computed(() => groupByRows(props.awayPlayers, awayRows.value))

// X% home: GK di kiri (6%), attack menuju tengah (46%)
function homeX(rowIdx: number, totalRows: number): number {
  return 6 + (rowIdx / Math.max(totalRows - 1, 1)) * 40
}

// X% away: GK di kanan (94%), attack menuju tengah (54%)
function awayX(rowIdx: number, totalRows: number): number {
  return 94 - (rowIdx / Math.max(totalRows - 1, 1)) * 40
}

// Y% player dalam row (spread vertikal)
function playerY(colIdx: number, total: number): number {
  return ((colIdx + 1) / (total + 1)) * 100
}

// Nama belakang
function shortName(fullName: string): string {
  const parts = fullName.trim().split(' ')
  return parts.length > 1 ? (parts[parts.length - 1] ?? fullName) : fullName
}
</script>

<template>
  <!-- aspect ratio 340/540 ≈ 63% — sedikit lebih tinggi agar pemain tidak berdesakan -->
  <div class="relative w-full rounded-xl overflow-hidden" style="padding-bottom: 63%">
    <div class="absolute inset-0">

      <!-- ── Pitch SVG ── -->
      <svg
        class="absolute inset-0 w-full h-full"
        viewBox="0 0 540 310"
        xmlns="http://www.w3.org/2000/svg"
        preserveAspectRatio="none"
      >
        <!-- Base green -->
        <rect width="540" height="310" fill="#2e7d32"/>

        <!-- Grass stripes vertical -->
        <rect x="0"   width="45" height="310" fill="rgba(0,0,0,0.04)"/>
        <rect x="90"  width="45" height="310" fill="rgba(0,0,0,0.04)"/>
        <rect x="180" width="45" height="310" fill="rgba(0,0,0,0.04)"/>
        <rect x="270" width="45" height="310" fill="rgba(0,0,0,0.04)"/>
        <rect x="360" width="45" height="310" fill="rgba(0,0,0,0.04)"/>
        <rect x="450" width="45" height="310" fill="rgba(0,0,0,0.04)"/>

        <!-- Outer border -->
        <rect x="8" y="8" width="524" height="294" rx="2" fill="none" stroke="rgba(255,255,255,0.5)" stroke-width="1.5"/>

        <!-- Halfway line (vertical) -->
        <line x1="270" y1="8" x2="270" y2="302" stroke="rgba(255,255,255,0.45)" stroke-width="1.2"/>

        <!-- Center circle -->
        <circle cx="270" cy="155" r="42" fill="none" stroke="rgba(255,255,255,0.4)" stroke-width="1.2"/>
        <circle cx="270" cy="155" r="2.5" fill="rgba(255,255,255,0.5)"/>

        <!-- Penalty area LEFT -->
        <rect x="8" y="70" width="115" height="170" fill="none" stroke="rgba(255,255,255,0.35)" stroke-width="1.2"/>
        <!-- Goal area LEFT -->
        <rect x="8" y="108" width="40" height="94" fill="none" stroke="rgba(255,255,255,0.25)" stroke-width="1"/>
        <!-- Goal LEFT -->
        <rect x="1" y="120" width="9" height="70" rx="1" fill="rgba(255,255,255,0.12)" stroke="rgba(255,255,255,0.35)" stroke-width="1"/>
        <!-- Penalty spot LEFT -->
        <circle cx="88" cy="155" r="2" fill="rgba(255,255,255,0.45)"/>
        <!-- Penalty arc LEFT -->
        <path d="M 123 130 A 40 40 0 0 1 123 180" fill="none" stroke="rgba(255,255,255,0.25)" stroke-width="1"/>

        <!-- Penalty area RIGHT -->
        <rect x="417" y="70" width="115" height="170" fill="none" stroke="rgba(255,255,255,0.35)" stroke-width="1.2"/>
        <!-- Goal area RIGHT -->
        <rect x="492" y="108" width="40" height="94" fill="none" stroke="rgba(255,255,255,0.25)" stroke-width="1"/>
        <!-- Goal RIGHT -->
        <rect x="530" y="120" width="9" height="70" rx="1" fill="rgba(255,255,255,0.12)" stroke="rgba(255,255,255,0.35)" stroke-width="1"/>
        <!-- Penalty spot RIGHT -->
        <circle cx="452" cy="155" r="2" fill="rgba(255,255,255,0.45)"/>
        <!-- Penalty arc RIGHT -->
        <path d="M 417 130 A 40 40 0 0 0 417 180" fill="none" stroke="rgba(255,255,255,0.25)" stroke-width="1"/>
      </svg>

      <!-- ── Home players (kiri) ── -->
      <div v-for="(row, rowIdx) in homeByRow" :key="`h-${rowIdx}`">
        <div
          v-for="(player, colIdx) in row"
          :key="player.name || colIdx"
          class="absolute flex flex-col items-center cursor-pointer"
          :style="{
            left: `${homeX(rowIdx, homeRows.length)}%`,
            top:  `${playerY(colIdx, row.length)}%`,
            transform: 'translate(-50%, -50%)',
          }"
          @click="emit('playerClick', player.name, 'home')"
        >
          <div
            :class="[
              'w-9 h-9 rounded-full flex items-center justify-center text-xs font-bold text-white',
              'shadow-[0_2px_6px_rgba(0,0,0,0.55)] border-2 border-white/80',
              homeDotClass ?? 'bg-brand-blue',
            ]"
          >{{ player.number ?? '' }}</div>
          <span
            class="text-[10px] font-semibold text-white text-center leading-tight mt-0.5 truncate"
            style="text-shadow:0 1px 4px rgba(0,0,0,0.95); max-width:56px;"
          >{{ shortName(player.name) }}</span>
        </div>
      </div>

      <!-- ── Away players (kanan) ── -->
      <div v-for="(row, rowIdx) in awayByRow" :key="`a-${rowIdx}`">
        <div
          v-for="(player, colIdx) in row"
          :key="player.name || colIdx"
          class="absolute flex flex-col items-center cursor-pointer"
          :style="{
            left: `${awayX(rowIdx, awayRows.length)}%`,
            top:  `${playerY(colIdx, row.length)}%`,
            transform: 'translate(-50%, -50%)',
          }"
          @click="emit('playerClick', player.name, 'away')"
        >
          <div
            :class="[
              'w-9 h-9 rounded-full flex items-center justify-center text-xs font-bold text-white',
              'shadow-[0_2px_6px_rgba(0,0,0,0.55)] border-2 border-white/80',
              awayDotClass ?? 'bg-brand-cyan',
            ]"
          >{{ player.number ?? '' }}</div>
          <span
            class="text-[10px] font-semibold text-white text-center leading-tight mt-0.5 truncate"
            style="text-shadow:0 1px 4px rgba(0,0,0,0.95); max-width:56px;"
          >{{ shortName(player.name) }}</span>
        </div>
      </div>

    </div>
  </div>
</template>
