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
  stage_code?: string | null
  round_code?: string | null
  tie_id?: string | null
  format_family?: string | null
  format_resolution_status?: string | null
  parent_resolution_status?: string | null
  format_evidence_mode?: string | null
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

export interface DomesticCupMarketModel {
  model_used?: string | null
  var_home?: number | null
  var_away?: number | null
  n_matches?: number | null
  is_cup?: boolean
  is_nt?: boolean
  match_league?: string | null
  dc_rho_requested?: number | null
  dc_rho_effective?: number | null
  dc_rho_clipped?: boolean
}

export interface DomesticCupMarketProbabilities {
  p1x2?: {
    home?: number | null
    draw?: number | null
    away?: number | null
  } | null
  btts?: {
    yes?: number | null
    no?: number | null
  } | null
  over_2_5?: number | null
  market_model?: DomesticCupMarketModel | null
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
  candidate_probabilities?: Record<string, DomesticCupMarketProbabilities | null>
  published_lambda?: { home?: number; away?: number } | null
  published_probabilities?: DomesticCupMarketProbabilities | null
  profile_selection?: {
    status?: string | null
    level?: 'COMPETITION' | 'FORMAT_FAMILY' | 'GLOBAL' | 'LEGACY_GLOBAL' | 'CONTROL' | string | null
    profile_key?: string | null
    competition_key?: string | null
    format_family?: string | null
  } | null
  applied_components?: string[]
  reason_codes?: string[]
  components?: Record<string, DomesticCupPolicyComponent>
  latest_evidence?: {
    run_id?: string | null
    status?: string | null
    policy_version?: string | null
    policy_checksum?: string | null
    finished_at?: string | null
  } | null
}
