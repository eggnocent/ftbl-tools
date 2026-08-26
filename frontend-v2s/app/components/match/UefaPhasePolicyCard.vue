<script setup lang="ts">
import { Database, GitBranch, ShieldCheck, Trophy } from 'lucide-vue-next'
import type { UefaPhasePolicyStatus } from '~/types/uefa-phase'

const props = defineProps<{
  policy: UefaPhasePolicyStatus
}>()

const displayStatus = computed(() => (
  props.policy.rollout_status || props.policy.status || 'UNKNOWN'
).toUpperCase())

const statusTone = computed(() => {
  if (displayStatus.value.includes('KILLED') || displayStatus.value.includes('MISMATCH')) return 'danger'
  if (displayStatus.value.includes('FULL')) return 'success'
  if (displayStatus.value.includes('CANARY')) return 'warning'
  return 'neutral'
})

const statusLabel = computed(() => ({
  CANARY_APPLIED: 'Canary diterapkan',
  FULL_APPLIED: 'Full rollout',
  CONTROL_APPLIED: 'Control cohort',
  CONTROL_FALLBACK: 'Control fallback',
  NOT_CAPTURED: 'Belum ada capture',
}[displayStatus.value] ?? displayStatus.value.replaceAll('_', ' ')))

const state = computed(() => props.policy.match_state ?? {})
const authority = computed(() => props.policy.rollout_authority ?? {})
const report = computed(() => props.policy.latest_evidence?.report ?? {})

const structureLabel = computed(() => {
  const parts = [state.value.competition_code, state.value.stage_code, state.value.round_code]
    .filter(Boolean)
    .map(value => String(value).replaceAll('_', ' '))
  if (state.value.leg_number != null) parts.push(`Leg ${state.value.leg_number}`)
  if (state.value.aggregate_score_before) parts.push(`Agregat ${state.value.aggregate_score_before}`)
  return parts.join(' · ') || 'Struktur kompetisi belum tersedia'
})

const formatLabel = computed(() => {
  const parts = [state.value.match_format?.replaceAll('_', ' ')]
  if (state.value.neutral_site === true) parts.push('Neutral venue')
  else if (state.value.neutral_site === false) parts.push('Home/away venue')
  return parts.filter(Boolean).join(' · ') || 'Format belum terverifikasi'
})

const pairedProgress = computed(() => {
  const current = report.value.settled_paired ?? 0
  const minimum = report.value.minimum_settled_paired ?? 150
  return `${current}/${minimum} paired settled`
})

const canaryProgress = computed(() => {
  const current = report.value.settled_canary ?? 0
  const minimum = report.value.minimum_settled_canary ?? 30
  return `${current}/${minimum} canary settled`
})

const durationProgress = computed(() => {
  const current = report.value.canary_duration_days ?? 0
  const minimum = report.value.minimum_canary_duration_days ?? 14
  return `${current}/${minimum} hari`
})

const assignmentLabel = computed(() => {
  const bucket = props.policy.assignment?.bucket_percent
  const percent = props.policy.assignment?.canary_percent ?? authority.value.canary_percent
  if (bucket == null) return `${authority.value.state ?? 'SHADOW'} · ${percent ?? 0}%`
  return `Bucket ${bucket.toFixed(2)} · batas ${percent ?? 0}%`
})

const reasonLabels: Record<string, string> = {
  UEFA_PHASE_CANDIDATE_NOT_READY: 'Metadata phase belum memenuhi kontrak',
  UEFA_PHASE_ROLLOUT_AUTHORITY_DRIFT: 'Artifact tidak cocok dengan authority',
  UEFA_PHASE_ROLLOUT_KILLED: 'Rollout dihentikan oleh safety gate',
  UEFA_PHASE_POLICY_KILL_SWITCH_ACTIVE: 'Kill switch aktif',
  UEFA_PHASE_STATE_READY_REQUIRED: 'Competition state belum READY',
  UEFA_PHASE_FORWARD_PIT_REQUIRED: 'Snapshot forward PIT wajib tersedia',
  UEFA_PHASE_PROFILE_UNAVAILABLE: 'Profil phase belum tersedia',
  UEFA_PHASE_PRE_KICKOFF_REQUIRED: 'Capture harus terjadi sebelum kickoff',
  UEFA_PHASE_PRIMARY_METRIC_CI_NOT_SAFE: 'Primary metric belum aman',
}

const visibleReasons = computed(() => (props.policy.reason_codes ?? []).slice(0, 4))
</script>

<template>
  <section
    v-if="policy.applicable"
    data-testid="uefa-phase-policy-card"
    class="overflow-hidden rounded-2xl border border-border bg-card"
  >
    <div class="flex flex-col gap-4 border-b border-border bg-muted/25 p-5 sm:flex-row sm:items-start sm:justify-between">
      <div class="flex items-start gap-3">
        <div class="flex size-10 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary">
          <Trophy class="size-5" />
        </div>
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h2 class="font-extrabold">UEFA phase rollout</h2>
            <StatusBadge :tone="statusTone" dot>{{ statusLabel }}</StatusBadge>
          </div>
          <p class="mt-1 text-sm text-muted-foreground">
            Stage, ronde, leg, aggregate, dan venue dibekukan secara point-in-time.
          </p>
        </div>
      </div>
      <div class="rounded-xl border border-border bg-background px-3 py-2 text-left sm:text-right">
        <p class="text-[10px] font-bold uppercase tracking-wider text-muted-foreground">Arm efektif</p>
        <p class="mt-0.5 text-sm font-extrabold">{{ policy.effective_arm ?? 'CONTROL' }}</p>
        <p class="text-[11px] text-muted-foreground">
          {{ policy.production_effect === 'PHASE_AND_MARKETS' ? 'Phase memengaruhi lambda & market' : 'Policy generik tetap dipublikasikan' }}
        </p>
      </div>
    </div>

    <div class="grid gap-px bg-border lg:grid-cols-4">
      <div class="bg-card p-4 lg:col-span-2">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <GitBranch class="size-4" /> Struktur pertandingan
        </div>
        <p class="text-sm font-semibold capitalize">{{ structureLabel.toLowerCase() }}</p>
        <p class="mt-2 text-xs capitalize text-muted-foreground">{{ formatLabel.toLowerCase() }}</p>
      </div>
      <div class="bg-card p-4">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <ShieldCheck class="size-4" /> Assignment
        </div>
        <p class="text-sm font-semibold">{{ authority.state ?? 'SHADOW' }} · {{ authority.canary_percent ?? 0 }}%</p>
        <p class="mt-2 text-xs text-muted-foreground">{{ assignmentLabel }}</p>
      </div>
      <div class="bg-card p-4">
        <div class="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
          <Database class="size-4" /> Artifact
        </div>
        <p class="text-sm font-semibold">{{ policy.artifact?.status ?? 'UNKNOWN' }}</p>
        <p class="mt-2 truncate text-xs text-muted-foreground">{{ policy.artifact?.artifact_version ?? 'versi belum tersedia' }}</p>
      </div>
    </div>

    <div class="p-5">
      <div class="grid gap-3 sm:grid-cols-3">
        <div class="rounded-xl border border-border bg-muted/20 p-3">
          <p class="text-xs font-extrabold">Paired evidence</p>
          <p class="mt-2 text-sm font-semibold">{{ pairedProgress }}</p>
        </div>
        <div class="rounded-xl border border-border bg-muted/20 p-3">
          <p class="text-xs font-extrabold">Canary exposure</p>
          <p class="mt-2 text-sm font-semibold">{{ canaryProgress }}</p>
        </div>
        <div class="rounded-xl border border-border bg-muted/20 p-3">
          <p class="text-xs font-extrabold">Durasi canary</p>
          <p class="mt-2 text-sm font-semibold">{{ durationProgress }}</p>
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
      </div>
    </div>
  </section>
</template>
