# AH Contract Decomposition Audit

Generated: `2026-09-28T23:28:12.113438+00:00`

Read-only replay. A contract is included only when its exact 1xBet quote was observed no more than five minutes before the stored prediction odds snapshot. All paired comparisons use the same fixtures.

## Coverage

- Executable target contracts: **425**
- Complete four-contract paired fixtures: **0**
- Missing alternative quotes among executable targets: **425**
- Exact quote coverage by variant: `{"opposite_side_same_line": 425, "same_side_deeper": 191, "same_side_shallower": 227, "target": 425}`
- Exclusion reasons: `{"target_quote_not_found": 217}`

## Pairwise contract comparisons

Each contrast uses only fixtures where both the target and that alternative had exact executable prices.

| Alternative | N | Target ROI | Alt ROI | Target effective | Alt effective | Mean profit Δ | Bootstrap 95% interval |
|---|---:|---:|---:|---:|---:|---:|---:|
| same_side_shallower | 227 | -0.1608 | -0.1760 | 0.4949 | 0.5089 | -0.0152 | [-0.054, 0.028] |
| same_side_deeper | 191 | -0.1636 | -0.1345 | 0.5134 | 0.5278 | 0.0291 | [-0.009, 0.066] |
| opposite_side_same_line | 425 | -0.1624 | -0.0063 | 0.5047 | 0.4953 | 0.1561 | [0.000, 0.325] |

## Chronological holdout

For each alternative, its own paired fixture set is split chronologically: oldest 70% development, newest 30% holdout. No contract is selected from holdout results.

### same_side_shallower

| Period | N | Target ROI | Alternative ROI | Mean profit Δ |
|---|---:|---:|---:|---:|
| development | 158 | -0.1336 | -0.2003 | -0.0667 |
| holdout | 69 | -0.2230 | -0.1203 | 0.1027 |

### same_side_deeper

| Period | N | Target ROI | Alternative ROI | Mean profit Δ |
|---|---:|---:|---:|---:|
| development | 133 | -0.1592 | -0.1438 | 0.0153 |
| holdout | 58 | -0.1739 | -0.1132 | 0.0607 |

### opposite_side_same_line

| Period | N | Target ROI | Alternative ROI | Mean profit Δ |
|---|---:|---:|---:|---:|
| development | 297 | -0.1458 | -0.0289 | 0.1169 |
| holdout | 128 | -0.2007 | 0.0462 | 0.2469 |

Interpretation: this is a contract-sensitivity diagnostic, not a deployable selector. Missing alternative prices are reported, not imputed; results do not identify a winning alternative without stable holdout evidence.
