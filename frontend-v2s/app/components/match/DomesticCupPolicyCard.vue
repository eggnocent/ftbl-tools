<script setup lang="ts">
import { Database, GitCompareArrows, ShieldCheck, Trophy } from 'lucide-vue-next'
import type {
  DomesticCupPolicyComponent,
  DomesticCupPolicyStatus,
} from '~/types/domestic-cup'

const props = defineProps<{
  policy: DomesticCupPolicyStatus
  homeTeam: string
  awayTeam: string
}>()

const statusTone = computed(() => {
  const status = props.policy.status?.toUpperCase() ?? ''
  if (status.includes('KILLED') || status.includes('ERROR')) return 'danger'
  if (status.includes('FULL') || status.includes('APPLIED')) return 'success'
  if (status.includes('CANARY') || status.includes('READY')) return 'warning'
  return 'neutral'
})

const statusLabel = computed(() => {
  const labels: Record<string, string> = {
    SHADOW_BLOCKED: 'Shadow · bukti belum cukup',
    SHADOW_CAPTURED: 'Shadow · kandidat terekam',
    CANARY_APPLIED: 'Canary aktif',
    FULL_APPLIED: 'Full rollout',
    CONTROL_FALLBACK: 'Control fallback',
  }
  return labels[props.policy.status] ?? props.policy.status.replaceAll('_', ' ')
})

const armLabel = computed(() => ({
  CONTROL: 'Control (legacy)',
  STRENGTH: 'Kekuatan divisi',
  MATCH_STATE: 'Kondisi tie',
  JOINT: 'Gabungan',
}[props.policy.effective_arm] ?? props.policy.effective_arm))

const sideLabel = (side: 'home' | 'away') => {
  const scope = props.policy.input_scope?.[side]
  const team = side === 'home' ? props.homeTeam : props.awayTeam
  if (!scope?.competition_key) return `${team} · scope belum tersedia`
  const level = scope.pyramid_level != null ? `Divisi ${scope.pyramid_level}` : 'level belum diketahui'
  return `${team} · ${scope.competition_key} · ${level}`
}

const divisionGap = computed(() => {
  const home = props.policy.input_scope?.home?.pyramid_level
  const away = props.policy.input_scope?.away?.pyramid_level
  return home != null && away != null ? Math.abs(home - away) : null
})

const stateLabel = computed(() => {
  const state = props.policy.match_state
  if (!state) return 'State pertandingan belum tersedia'
  const parts = [state.tie_state, state.venue_mode]
    .filter(Boolean)
    .map(value => String(value).replaceAll('_', ' '))
  if (state.aggregate?.home != null && state.aggregate?.away != null) {
    parts.push(`agregat ${state.aggregate.home}–${state.aggregate.away}`)
  }
  return parts.join(' · ') || 'State pertandingan belum tersedia'
})

const registryBadge = computed(() => {
  const state = props.policy.match_state
  if (state?.format_resolution_status === 'CONFLICT') {
    return { label: 'CONFLICT', tone: 'danger' as const }
  }
  if (state?.format_resolution_status === 'READY') {
    return { label: 'RULE ACTIVE', tone: 'success' as const }
  }
  return { label: 'RULE PARTIAL', tone: 'warning' as const }
})

const modelBadge = computed(() => {
  const level = props.policy.profile_selection?.level
  if (level === 'FORMAT_FAMILY' || level === 'GLOBAL') {
    return { label: 'POOLED FALLBACK', tone: 'warning' as const }
  }
  return { label: 'MODEL SHADOW', tone: 'neutral' as const }
})

const componentNames: Record<string, string> = {
  strength: 'Strength gap',
  match_state: 'Match state',
  joint: 'Joint policy',
}

const componentRows = computed(() => (
  ['strength', 'match_state', 'joint'].map((key) => ({
    key,
    name: componentNames[key],
    value: (props.policy.components?.[key] ?? {}) as DomesticCupPolicyComponent,
  }))
))

function componentTone(component: DomesticCupPolicyComponent) {
  const state = component.authority?.state?.toUpperCase()
  if (state === 'KILLED') return 'danger'
  if (state === 'FULL') return 'success'
  if (state === 'CANARY') return 'warning'
  return 'neutral'
}

function evidenceLabel(component: DomesticCupPolicyComponent) {
  const current = component.evidence?.settled_snapshots ?? 0
  const minimum = component.evidence?.minimum_settled
  return minimum != null ? `${current}/${minimum} settled` : `${current} settled`
}

const reasonLabels: Record<string, string> = {
  NO_POLICY_DECISION_CAPTURED: 'Belum ada prediksi policy yang dibekukan',
  NO_FORWARD_EVIDENCE_RUN: 'Belum ada siklus bukti forward',
  INSUFFICIENT_FORWARD_EVIDENCE: 'Bukti forward belum memenuhi gate',
  FORWARD_SAMPLE_GATE_FAILED: 'Sampel forward belum cukup',
  STRENGTH_ARTIFACT_MISSING: 'Artifact strength belum tersedia',
  MATCH_STATE_ARTIFACT_MISSING: 'Artifact match-state belum tersedia',
  MATCH_STATE_HISTORICAL_SAMPLE_GATE_FAILED: 'Sampel match-state belum cukup',
  DOMESTIC_CUP_POLICY_SHADOW_NO_PRODUCTION_EFFECT: 'Shadow tidak memengaruhi produksi',
  DOMESTIC_CUP_POLICY_PRE_KICKOFF_REQUIRED: 'Capture pre-kickoff wajib',
  DOMESTIC_CUP_POLICY_RECONSTRUCTED_DIAGNOSTIC: 'Data historis hanya untuk diagnosis',
  DOMESTIC_CUP_STRENGTH_FORWARD_EVIDENCE_REQUIRED: 'Scope strength wajib berasal dari bukti forward',
  DOMESTIC_CUP_FORMAT_FORWARD_EVIDENCE_REQUIRED: 'Format cup wajib terverifikasi secara forward PIT',
  DOMESTIC_CUP_MATCH_STATE_FORWARD_EVIDENCE_REQUIRED: 'Match-state wajib berasal dari bukti forward',
  DOMESTIC_CUP_JOINT_FORWARD_EVIDENCE_REQUIRED: 'Joint policy wajib memakai bukti forward lengkap',
  DOMESTIC_CUP_MARKET_MODEL_CONTEXT_REQUIRED: 'Konteks ensemble produksi tidak lengkap atau tidak cocok',
  DOMESTIC_CUP_POLICY_PROBABILITY_BOUNDARY_MISMATCH: 'Probabilitas policy berbeda dari output produksi',
  PUBLISHED_PROBABILITY_MISMATCH: 'Probabilitas tersimpan tidak cocok dengan arm terpilih',
  POLICY_OR_ARTIFACT_VERSION_DRIFT: 'Versi policy atau artifact tidak cocok',
  DOMESTIC_CUP_PROFILE_POOLED_FALLBACK: 'Profil memakai fallback pool karena sampel per-cup belum cukup',
  DOMESTIC_CUP_STRENGTH_PROFILE_UNAVAILABLE: 'Profil strength belum tersedia; control dipertahankan',
}

const visibleReasons = computed(() => (props.policy.reason_codes ?? []).slice(0, 4))
const remainingReasons = computed(() => Math.max(
  0,
  (props.policy.reason_codes?.length ?? 0) - visibleReasons.value.length,
))
</script>

<template>
  <section
    v-if="policy.applicable"
    data-testid="domestic-cup-policy-card"
    class="overflow-hidden rounded-2xl border border-border bg-card"
  >
    <div class="flex flex-col gap-4 border-b border-border bg-muted/25 p-5 sm:flex-row sm:items-start sm:justify-between">
      <div class="flex items-start gap-3">
        <div class="flex size-10 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary">
          <Trophy class="size-5" />
        </div>
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="font-extrabold">Domestic cup policy</h2>
            <StatusBadge :tone="statusTone" dot>{{ statusLabel }}</StatusBadge>
            <StatusBadge :tone="registryBadge.tone">{{ registryBadge.label }}</StatusBadge>
            <StatusBadge :tone="modelBadge.tone">{{ modelBadge.label }}</StatusBadge>
          </div>
          <p class="mt-1 text-sm text-muted-foreground">
            Perbedaan divisi dan kondisi tie dievaluasi terpisah dari model liga.
          </p>
        </div>
      </div>
      <div class="rounded-xl border border-border bg-background px-3 py-2 text-left sm:text-right">
        <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Arm efektif</p>
        <p class="mt-0.5 text-sm font-extrabold">{{ armLabel }}</p>
        <p class="text-[11px] text-muted-foreground">
          {{ policy.production_effect === 'NONE' ? 'Tidak mengubah output produksi' : 'Memengaruhi lambda & market' }}
        </p>
      </div>
    </div>

    <div class="grid gap-px bg-border md:grid-cols-3">
      <div class="bg-card p-4">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <GitCompareArrows class="size-4" /> Scope tim
        </div>
        <p class="text-sm font-semibold">{{ sideLabel('home') }}</p>
        <p class="mt-1 text-sm font-semibold">{{ sideLabel('away') }}</p>
        <p class="mt-2 text-xs text-muted-foreground">
          {{ divisionGap == null ? 'Gap divisi belum terverifikasi' : `Gap ${divisionGap} tingkat divisi` }}
        </p>
      </div>
      <div class="bg-card p-4">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <ShieldCheck class="size-4" /> Kondisi tie
        </div>
        <p class="text-sm font-semibold capitalize">{{ stateLabel.toLowerCase() }}</p>
        <p class="mt-2 text-xs text-muted-foreground">
          Evidence {{ policy.match_state?.evidence_mode ?? 'belum diketahui' }} ·
          {{ policy.match_state?.resolution_status ?? 'UNKNOWN' }}
        </p>
        <p class="mt-1 text-xs text-muted-foreground">
          {{ policy.match_state?.round_code?.replaceAll('_', ' ') ?? 'Ronde belum dipetakan' }} ·
          {{ policy.match_state?.format_family?.replaceAll('_', ' ') ?? 'keluarga format belum tersedia' }}
        </p>
      </div>
      <div class="bg-card p-4">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <Database class="size-4" /> Bukti rollout
        </div>
        <p class="text-sm font-semibold">
          {{ policy.latest_evidence?.status?.replaceAll('_', ' ') ?? 'Belum ada evidence run' }}
        </p>
        <p class="mt-2 text-xs text-muted-foreground">
          {{ policy.decision_id ? 'Keputusan immutable tersedia' : 'Menunggu capture prediksi pre-match' }}
        </p>
        <p class="mt-1 text-xs text-muted-foreground">
          Profil {{ policy.profile_selection?.profile_key ?? 'CONTROL' }}
        </p>
      </div>
    </div>

    <div class="p-5">
      <div class="grid gap-3 lg:grid-cols-3">
        <div
          v-for="component in componentRows"
          :key="component.key"
          class="rounded-xl border border-border bg-muted/20 p-3"
        >
          <div class="flex items-center justify-between gap-2">
            <p class="text-xs font-extrabold">{{ component.name }}</p>
            <StatusBadge :tone="componentTone(component.value)">
              {{ component.value.authority?.state ?? 'SHADOW' }}
            </StatusBadge>
          </div>
          <div class="mt-2 flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
            <span>{{ evidenceLabel(component.value) }}</span>
            <span>{{ component.value.evidence?.eligible_for_canary ? 'Canary eligible' : 'Gate tertutup' }}</span>
          </div>
        </div>
      </div>

      <div v-if="visibleReasons.length" class="mt-4 flex flex-wrap items-center gap-1.5">
        <span class="mr-1 text-[11px] font-bold uppercase tracking-wide text-muted-foreground">Alasan</span>
        <span
          v-for="reason in visibleReasons"
          :key="reason"
          class="rounded-md bg-muted px-2 py-1 text-[11px] font-semibold text-muted-foreground"
        >
          {{ reasonLabels[reason] ?? reason.replaceAll('_', ' ').toLowerCase() }}
        </span>
        <span v-if="remainingReasons" class="text-[11px] font-semibold text-muted-foreground">
          +{{ remainingReasons }} lainnya
        </span>
      </div>
    </div>
  </section>
</template>
