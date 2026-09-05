# Generate audit — 2026-09-05, 14:48–14:55 WIB

Read-only diagnosis of matches 47098, 48382, 48383, 48384 and 48385. All five runs saved six prediction rows; there was no fatal pipeline failure. The supplied logs were checked against persisted provider audits, prediction snapshots, O/U replay inputs and current code. No predictions, model configuration or application data were changed during this audit.

## Confirmed issues affecting model input

### 1. K League season keys exclude completed matches

The database has **76 finished matches** under `K-League 1 2026`, but only **one** under canonical season `2026`. `_seasonal_observed_rates` in `backend/services/prediction_service.py` accepts an exact season match or an empty season. The noncanonical records are therefore omitted.

For Pohang before the logged generation cutoff, one completed match is keyed `2026` and eleven are keyed `K-League 1 2026`. TeamStats separately reports 25 appearances. The pipeline records zero or one current match for the eight Korean teams in this batch, uses a 90% prior weight and disables current-season L5 xG. This is a season-key defect, not evidence that these teams have just begun their season. Normalizing the season keys alone will not recover any match history absent from the database.

### 2. Sofascore totals are divided by a different sample's match count

`blend_lambda_inputs` replaces `matches_played` with the PIT completed-match count while retaining season-total `sc_*` fields. `compute_sc_features` then divides those totals by the overwritten count.

Reproduced directly from match 48383's immutable upstream input, changing only the denominator:

| Pohang metric | Pipeline: 1 match | Provider sample: 25 matches |
| --- | ---: | ---: |
| DVI | 23.000 | 0.920 |
| CAI | 1.729 | 0.069 |
| DVI multiplier on opponent λ | 1.1000 | 1.0126 |

The numerator is 8 errors leading to shots + 3 × 5 errors leading to goals = 23. The wrong denominator triggers the maximum DVI boost. CAI also boosts AH confidence in the supplied log. For teams whose overwritten denominator is zero, DVI/CAI disappear instead. Provider-total denominators must remain attached to their own sample; merely fixing the season key does not fully fix this coupling.

## Confirmed LLM integration and observability issues

### 3. The LLM deadline rejects late answers but does not bound queue waiting

Provider audits show:

| Match | LLM latency | Late beyond remaining budget | Reasoning tokens |
| --- | ---: | ---: | ---: |
| 47098 | 129.573 s | 58.419 s | 16,042 |
| 48383 | 150.806 s | 69.538 s | 18,302 |

`execute_canonical` checks response usability after synchronous `call()` returns. The provider call does not receive the prediction's remaining deadline as its request timeout. These two late responses safely applied no mutation, but held up the sequential queue for roughly **128 seconds beyond their available budget in total**. The generation defaults explicitly allow thinking for this small structured assessment.

The log field `deadline_lateness_ms=0` concerns the separate prematch execution deadline; actual provider lateness is retained as `metadata_json.late_by_ms`. Those two fields should not be interpreted as the same deadline.

### 4. Jeju's successful HTTP response failed JSON validation

Match 48382 records `Expecting value` after HTTP success. All 416 completion tokens are recorded as reasoning tokens, which is consistent with an empty answer body, but the raw response is not preserved in the diagnostic record examined here. The exact provider-side reason is therefore unconfirmed. The code calls `json.loads(content)` and turns the exception message into a status string. A stable empty/invalid JSON status and response-finish diagnostics are needed; HTTP success does not imply a valid assessment. The fallback prevented this answer from changing production markets.

### 5. V3.2 shadow configuration fails locally and is mislabeled provider failure

All three `PROVIDER_FAILURE` shadow rows actually contain `V32_RESEARCH_SHADOW_ONLY_REQUIRED`. The default mirror runner passes the mirror configuration to `_candidate_compact_assessment_v32`, whose required `runtime_authorization` and `production_assignment_allowed` fields are absent. Calling the default runner with the real configuration reproduces the error before any provider request.

The exception wrapper rewrites the status to `PROVIDER_RUNTIME_ERROR`, so the existing policy-skip classification cannot recognize it. This breaks shadow collection and attributes a local configuration error to the provider. Production effect remains NONE.

### 6. Best-bet snapshot status remains ACTIVE after final rejection

Matches 48383 and 48384 have `feature_snapshot.best_bet_selection.status=ACTIVE`, `active=null`, and a suppression reason `ROBUST_EV_NO_EXECUTABLE_POSITIVE_CONTRACT`. The final decision is NO_BET. Snapshot construction reads the earlier readiness status while taking the active candidate from the later final selector. The snapshot should record the final decision consistently. This does not prove a wager was executed or that a rejected candidate was published as the final best bet.

## Expected behavior and diagnostic limits

- The two O/U traces are the canonical production calculation followed by a legacy diagnostic calculation in `capture_selector`. Persisted O/U probability/line/edge follows the canonical calculation for all five matches. For match 48383, production stores Under 2.5 while the diagnostic trace chooses Under 3.5. Logging needs an explicit run label, but this is not evidence of two production writes or a return to the old probability source.
- `NO_BET`, `POLICY_EXCLUDED`, source-arbitration SHADOW mode, disabled thin-sample features and repeated queue status requests are not inherently bugs.
- An entry labeled VALID in forward evaluation describes captured quote/evidence validity; it is not equivalent to best-bet approval.
- The final BTTS confidence 0.49 is distinct from model probability 0.636. Its stored EV calculation uses the latter. The confidence alone does not establish an EV bug, though the upstream Korean data defects warrant reevaluation after repair.
- `arbitrated:sofascore_pit` is also being passed as a competition name in shadow seasonal queries. This can empty shadow PIT counts; it does not establish that shadow values affected production. This deserves a separate scope-field regression check during implementation.

Priority: repair season normalization and sample provenance first, then enforce the LLM time budget and structured-response handling, then repair shadow configuration and final-status snapshots. Preserve this batch as the pre-fix baseline rather than overwriting its evidence.

Machine-readable evidence: [generate_log_audit_2026-09-05.json](generate_log_audit_2026-09-05.json).
