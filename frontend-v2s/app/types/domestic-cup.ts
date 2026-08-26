export interface DomesticCupPolicySideScope {
  competition_key?: string | null
  season_key?: string | null
  pyramid_level?: number | null
  scope_source?: string | null
  history_sample_size?: number | null
}

export interface DomesticCupPolicyInputScope {
  match_competition?: string | null
  season_key?: string | null
  mode?: string | null
  evidence_mode?: string | null
  home?: DomesticCupPolicySideScope | null
  away?: DomesticCupPolicySideScope | null
}

export interface DomesticCupPolicyMatchState {
  tie_state?: string | null
  tie_format?: string | null
  leg_number?: number | null
  venue_mode?: string | null
  resolution_status?: string | null
  evidence_mode?: string | null
  aggregate?: {
    home?: number | null
    away?: number | null
    leader?: string | null
  } | null
}

export interface DomesticCupPolicyComponent {
  authority?: {
    state?: string | null
    canary_percent?: number | null
  } | null
  artifact?: {
    status?: string | null
    version?: string | null
    versions?: Record<string, string | null>
    reason_codes?: string[]
  } | null
  evidence?: {
    settled_snapshots?: number | null
    minimum_settled?: number | null
    eligible_for_canary?: boolean
    eligible_for_full?: boolean
    reason_codes?: string[]
  } | null
}

export interface DomesticCupPolicyStatus {
  applicable: boolean
  decision_id?: string | null
  prediction_id?: string | null
  policy_version?: string | null
  policy_checksum?: string | null
  status: string
  effective_arm: string
  production_effect: string
  used_for_final_prediction?: boolean
  input_scope?: DomesticCupPolicyInputScope | null
  match_state?: DomesticCupPolicyMatchState | null
  candidate_lambdas?: Record<string, { home?: number; away?: number } | null>
  published_lambda?: { home?: number; away?: number } | null
  applied_components?: string[]
  reason_codes?: string[]
  components?: Record<string, DomesticCupPolicyComponent>
  latest_evidence?: {
    run_id?: string | null
    status?: string | null
    finished_at?: string | null
  } | null
}
