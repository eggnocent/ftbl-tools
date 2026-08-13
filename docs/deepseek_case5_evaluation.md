# DeepSeek Case 5 evaluation contract

Case 5 is research and rollout governance only. It never fits a production
model, changes a Python probability, or auto-promotes a signal. Every new
material treatment starts in `SHADOW`.

## Canonical treatment

`EvaluationTreatment` has this material identity:

```json
{
  "treatment_id": "sha256(material identity)",
  "provider": "deepseek",
  "model": "...",
  "model_fingerprint": "...",
  "prompt_version": "...",
  "schema_version": "...",
  "policy_version": "...",
  "evidence_mode": "full | context_only",
  "odds_mode": "include | blinded",
  "thinking_mode": true,
  "feature_snapshot_version": "...",
  "market_policy_version": "...",
  "created_at": "..."
}
```

`created_at` is provenance and does not alter the hash. All other fields are
material. A changed hash is a new treatment and cannot inherit an approval.

## Scientific recommendation and deployment decision

Case 5 reports three separate facts:

- `scientific_evaluation_status`: `PASS`, `FAIL`,
  `INSUFFICIENT_EVIDENCE`, or `MANUAL_REVIEW_REQUIRED`;
- `governance_status`: whether a structured override is allowed under the
  configured governance mode;
- `promotion_decision`: the independent operator decision. The evaluator
  always emits `NO_CHANGE` and cannot activate a treatment.

An operator approval never rewrites `INSUFFICIENT_EVIDENCE` as `PASS`.

## Recommended scientific thresholds

`deepseek_case5_thresholds_v1` uses 500 settled samples overall, 100 per
claimable primary segment, and three walk-forward folds. Lookahead and
integrity tolerances are both zero. Non-inferiority limits are configurable:
log loss `0.005`, multiclass Brier `0.003`, ECE `0.02`, and economic ROI
`0.02`. Reliability review starts at provider failures `5%`, schema/evidence
failures `2%`, or p95 latency above 30 seconds. These are gate guardrails, not
claims of statistical significance.

The current governance default is explicitly advisory:

```text
CASE5_SAMPLE_GATE_MODE=advisory
CASE5_MIN_SETTLED_RECOMMENDED=500
CASE5_MIN_SEGMENT_RECOMMENDED=100
CASE5_MIN_FOLDS_RECOMMENDED=3
CASE5_EARLY_CANARY_PERCENT=5
CASE5_FULL_REQUIRES_SCIENTIFIC_PASS=true
```

`hard` remains a supported `CASE5_SAMPLE_GATE_MODE`. In advisory mode only the
scientific sufficiency/performance layer is overridable. Lookahead/PIT errors,
treatment contamination or mismatch, evidence/candidate/economic integrity
errors, shadow-purity/normalization/settlement errors, compliance/execution
rejection, active kill switch, drift, unknown treatment, and corrupted data are
non-overridable.

The 100-row segment recommendation is evaluated only for segments declared in
`pre_registered_primary_segments`; exploratory league/season slices cannot be
selected after observing their results and cannot drive promotion governance.

## State and safety

`SHADOW → ELIGIBLE_FOR_REVIEW → CANARY_APPROVED → CANARY → FULL_APPROVED → FULL`

The early path is `SHADOW → (OPERATOR_EARLY_CANARY_APPROVED) →
CANARY_APPROVED → CANARY`. The parenthesized value is a governance decision,
not a rollout state. It requires an exact treatment id, complete structured
risk acknowledgement, scientific-report hash, threshold snapshot, operator,
timestamp, valid compliance state, and an empty hard-blocker check. It cannot
jump to `FULL`.

Transitions and overrides are manual and append-only in
`treatment_promotion_decisions`. Normal scientific `PASS` never activates a
state by itself. Full approval still requires canary history, explicit operator
approval, valid compliance, inactive kill switch, and (by conservative default)
scientific `PASS`; that last requirement is separately configurable rather
than being silently equated to sample count. A kill switch moves a treatment
to `SHADOW`, clears its approval, records `REVERTED`, and the runtime adapter
returns `PYTHON_ONLY`. The early-risk label remains in audit history. A material drift calls for
`REVALIDATION_REQUIRED`; the changed identity starts a fresh `SHADOW` record.

## Interpretation

Reports keep predictive (proper 1X2 scores/calibration), economic
(settlement-aware P&L/CLV), and operational reliability separate. Segments and
probability buckets are labelled `exploratory` unless pre-registered. Promotion
metrics are fixed as `promotion_metric` before looking at results. Reports say
only “Observed out-of-sample performance …”; they do not claim profit or causal
improvement.
