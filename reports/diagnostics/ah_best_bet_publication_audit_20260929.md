# Why active AH never became final Best Bet

Audit date: 2026-09-29 Asia/Jakarta. The database was read without changing
selection or publication policy.

## Reproduction and cohort

The cohort is 171 settled, exact-quote rows in immutable
`ah_forward_evaluations` with `selector_arm=target_matched_exact_v2` whose
still-linked Prediction carries `ah_direction_policy_version=model_margin_direction_v1`.
All 171 frozen AH debug records have `best_bet_selected=false`.

Each of the 171 matches also has one production Best Bet decision snapshot:
117 published another market and 54 recorded no bet. **None of their frozen
production candidate payloads contains an AH candidate.** Therefore the
zero publication count is not an observed ranking loss to O/U, BTTS, or 1X2.

## Funnel

| Stage | Matches | Evidence |
|---|---:|---|
| Active AH forward rows with valid exact selected quote and settlement | 171 | AH ledger |
| AH hard excluded from Best Bet | 139 | `best_bet_hard_eligible=false` |
| AH not hard excluded | 32 | `best_bet_hard_eligible=true` |
| Those 32 with ready Best Bet input | 32 | Production Best Bet snapshots |
| Those 32 with a matching physical 1xBet spread quote archived at the AH snapshot time | 25 | `MatchOdds` as-of exact line |
| AH contracts present in production Best Bet candidate payload | 0 | `BestBetDecisionSnapshot.candidate_payload` |
| Final published AH Best Bet | 0 | Frozen AH and Best Bet ledgers |

The hard exclusion reasons overlap; the most frequent are
`NEGATIVE_REAL_EDGE` (87 rows) and `AWAY_MINUS_QUARTER` (69 rows). These account
for much of the 139 hard excluded rows, but do not explain the 32 that passed
the hard gate.

## Root cause of the missing candidate

`market_service` produces AH as `{side: "Home", line: -0.25, ...}` and never
adds a `prediction` key to that result. The production Best Bet builder calls
`matches_displayed_contract` in `best_bet_aggressive_service`, which begins by
reading `item["prediction"]`; when it is absent, the function returns false
before checking the AH side and line. The candidate builder then classifies
every AH quote as `OUTSIDE_DISPLAYED_MARKETS` and omits it from the candidate
payload. DeepSeek receives no AH candidate to rank.

Minimal deterministic reproduction:

```text
matches_displayed_contract({"asian_handicap": {"side": "Home", "line": -0.25}},
                           {"market": "asian_handicap", "selection": "Home -0.25", "line": -0.25})
=> False

Adding a synthetic `prediction: "Home -0.25"` to the AH result => True.
```

Existing Best Bet tests use that synthetic `prediction` shape for AH, which is
why they did not exercise the production interface. This is a contract mismatch
between the AH result and the Best Bet candidate builder. The 25 exact physical
quotes show that missing prices alone cannot explain the empty AH candidate
pool; the remaining eligibility conditions have not been retrospectively
replayed and are not assumed to pass.

## Policy provenance change

New AH ledger rows now freeze `direction_policy_version` directly from the
selection result. The AH forward evaluator reports arm × frozen direction
policy cohorts using this column, without joining `Prediction`. Historical
ledger rows remain `NULL` and are shown as `UNRECORDED_LEGACY`: their policy
version was not recorded at entry time, so a later Prediction link is not
treated as immutable evidence.

No publication rule was changed during this audit. Repairing the AH contract
identity in `matches_displayed_contract` would change the live candidate pool
and needs its own validation of quote, gate, and outcome economics before
activation.

## Follow-up implementation

The subsequent fix makes the Best Bet identity check read the live AH card's
`side` and signed `line`, while retaining the persisted `prediction` fallback.
It rejects a mismatched side, line, or conflicting dual representation. The
gate and match-level exclusion still make a candidate ineligible, and the
publication boundary revalidates the same contract. A deterministic quarter-
ball test confirms exact-odds EV (Home -0.25 at 2.0: +0.225 gross and +0.220
after execution buffer), including a half-loss on a draw. This is a code-path
verification, not a historical profitability claim: the 171 frozen decisions
remain unchanged and no retroactive AH Best Bet is published.

## Forward measurement after the fix

New AH entry rows freeze `model_edge` as a fraction, plus `model_edge_unit`,
`model_edge_metric`, and `model_edge_capture_version=explicit_units_v1`.
Production/FwB inputs are explicitly percentage points; price-aware probability
edges and exact-shadow normalized EV are explicitly fractions. An unlabeled
ad-hoc shadow edge is left unknown instead of converted by magnitude. Old rows
remain unlabelled and unchanged.

New Best Bet decision payloads freeze
`ah_candidate_contract_version=side_line_v1`. The read-only command
`venv/bin/python -m backend.tools.evaluate_ah_best_bet_forward_funnel` reports
all new AH, ungated/executable new AH, all/eligible AH candidates, and final
published AH separately. Settlement uses half-win/half-loss stakes and exact
entry odds; it never substitutes boolean accuracy. It keeps only the first
post-fix decision per fixture and rejects a final AH contract that differs
from its frozen candidate.

At implementation time (2026-09-29), the live database contains zero entries
and zero Best Bet decisions with these new capture markers. All post-fix ROI
fields are therefore `null`, not zero or evidence for/against the policy.
