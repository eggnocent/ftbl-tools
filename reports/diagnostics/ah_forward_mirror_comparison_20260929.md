# AH mirror-side comparison against immutable forward ledger

Generated 2026-09-29 Asia/Jakarta. Read-only database analysis.

## Question

The retrospective contract audit found that mirroring the selected side at the
same handicap appeared to improve ROI. This comparison checks that signal
against the immutable `target_matched_exact_v2` forward ledger before treating
it as evidence of an active direction-policy defect.

## Method

- Baseline rows are unique `AhForwardEvaluation` records with
  `selector_arm=target_matched_exact_v2`, `entry_status=VALID`, and settled
  final scores.
- The alternative is the opposite selection at the mirrored line (for example,
  Home −0.25 versus Away +0.25). Its exact price is resolved from archived
  `MatchOdds` as of the same frozen `entry_snapshot_at`, using the same
  `get_odds_summary(as_of=...)` aggregation path as the original quote.
- The reconstructed target quote matched the frozen ledger `entry_odds`
  exactly for all 423 rows where the mirror quote was available (mean and max
  absolute price difference: 0.000).
- The frozen target settlement and profit were independently recomputed from
  score, side, line, and exact odds for all 462 valid settled ledger rows; there
  were **zero** settlement/profit mismatches.
- Quarter-line settlement uses `settle_ah`; profit uses exact odds, including
  half-wins and half-losses. Paired bootstrap intervals resample matches.
- Active-policy attribution uses the still-linked `Prediction.feature_snapshot`
  field `ah_direction_policy_version=model_margin_direction_v1`: 171 rows link,
  and 144 of those have an exact mirrored quote. This policy version is **not
  frozen directly on the AH ledger row**, so attribution can be lost if the
  linked Prediction is regenerated. Gated status and `best_bet_selected`, by
  contrast, are frozen on the ledger. Gated and ungated rows are shown
  separately because a gated AH pick is not a published executable best bet.

## Results

| Cohort | N paired | Target ROI | Mirrored ROI | Mean profit delta / match | Bootstrap 95% interval |
|---|---:|---:|---:|---:|---:|
| All forward ledger rows | 423 | −16.59% | +0.07% | +0.1667 | [+0.0018, +0.3199] |
| Active direction-policy linked | 144 | −18.88% | +1.08% | +0.1996 | [−0.0586, +0.4552] |
| Active policy, ungated | 89 | −8.23% | −10.90% | −0.0267 | [−0.3417, +0.2926] |
| Active policy, gated | 55 | −36.12% | +20.46% | +0.5658 | [+0.1417, +0.9889] |

Chronological split of the active-policy paired cohort, ordered by actual
match kickoff (oldest 70% versus newest 30%):

| Period | N | Target ROI | Mirrored ROI | Mean profit delta / match |
|---|---:|---:|---:|---:|
| Oldest 70% (development) | 100 | −19.55% | +1.97% | +0.2152 |
| Newest 30% (holdout) | 44 | −17.37% | −0.95% | +0.1642 |

The gate split is decisive for interpretation. Among the 144 active-policy
paired rows, 55 were gated and 89 ungated. The gated mirror advantage persists
in both periods (development delta +0.635, N=38; holdout delta +0.412, N=17),
but those rows are not eligible recommendations. In the ungated sample, the
mirror is slightly worse overall (delta −0.0267, N=89); its newest 27-match
holdout is notably worse (delta −0.1428 per match). The ungated confidence
interval remains wide and spans both signs.

The immutable debug field `best_bet_selected` is false on **all 171** currently
linked active-policy rows, including all 62 gated rows. Thus neither the target nor
its mirror was actually the final published best bet in this cohort. This
ledger comparison audits AH contract direction, not published-best-bet ROI.

## Conclusion

This does **not** establish a defect in the active direction policy. The
headline mirror advantage comes from gated, unpublished rows. On the 89
ungated active-policy fixtures with both exact contracts priced, reversing
direction did not improve returns; the newest 27 pairs favor the original
direction, though both samples are small. Keep the direction policy unchanged.

The sharper next audit is the publication boundary: why no AH rows in this
active cohort were selected as final `best_bet`, and whether that agrees with
the intended published-market policy. Separately monitor ungated prospective
pairs before asserting that either direction is better.

## Reproducibility

- Source table: `ah_forward_evaluations` (`target_matched_exact_v2`)
- Prediction linkage is used only to classify policy version; that subgroup
  tag is not itself immutable. Target contract, score, quote, gate status,
  publication flag, and settlement come from the immutable ledger.
- Existing implementation/tool: `backend/tools/audit_ah_contract_decomposition.py`
