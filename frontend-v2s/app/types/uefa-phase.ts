export interface UefaPhaseMatchState {
  competition_code?: string | null
  season_key?: string | null
  stage_code?: string | null
  round_code?: string | null
  qualifying_path?: string | null
  matchday_number?: number | null
  match_format?: string | null
  neutral_site?: boolean | null
  nominal_home_only?: boolean
  tie_id?: string | null
  leg_number?: number | null
  aggregate_home_before?: number | null
  aggregate_away_before?: number | null
  aggregate_score_before?: string | null
  resolution_status?: string | null
  prediction_eligible?: boolean
  evidence_mode?: string | null
  reason_codes?: string[]
}

export interface UefaPhasePolicyStatus {
  applicable: boolean
  match_id?: number
  decision_id?: string | null
  policy_version?: string | null
  policy_checksum?: string | null
  status: string
  rollout_status?: string | null
  effective_arm?: 'CONTROL' | 'PHASE' | string
  phase_key?: string | null
  profile_key?: string | null
  evidence_mode?: string | null
  production_effect?: string | null
  used_for_final_prediction?: boolean
  evidence_eligible?: boolean
  publication_integrity_status?: string | null
  match_state?: UefaPhaseMatchState | null
  assignment?: {
    assigned?: boolean
    bucket_percent?: number | null
    canary_percent?: number | null
    authority_valid?: boolean
  } | null
  rollout_authority?: {
    state?: string | null
    canary_percent?: number | null
    event_id?: string | null
    artifact_version?: string | null
    artifact_checksum?: string | null
  } | null
  artifact?: {
    status?: string | null
    artifact_version?: string | null
    artifact_checksum?: string | null
    reason_codes?: string[]
  } | null
  latest_evidence?: {
    run_id?: string | null
    status?: string | null
    finished_at?: string | null
    gate?: {
      eligible_for_full?: boolean
      gate_version?: string | null
    } | null
    report?: {
      settled_paired?: number
      minimum_settled_paired?: number
      settled_canary?: number
      minimum_settled_canary?: number
      canary_duration_days?: number
      minimum_canary_duration_days?: number
      competition_counts?: Record<string, number>
      phase_family_counts?: Record<string, number>
    } | null
  } | null
  reason_codes?: string[]
}
