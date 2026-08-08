# Asian Handicap Odds/Edge Audit

Generated: `2026-08-08T03:13:00.391822+00:00`

## Findings

- Valid predictions: **3769**
- Reasoning parseable: **3767**
- Real-edge arithmetic mismatches: **0**
- No-odds policy rows: **135**
- Snapshot main line differs from selected line: **153**
- Reconstructible selected-line entry quotes: **0**
- Derived-field mismatch rows: **2**

## Reasoning Status

| Status | Count |
|---|---:|
| no_odds_policy | 135 |
| real_edge_arithmetic_ok | 3632 |
| unparseable | 2 |

## Snapshot Status

| Status | Count |
|---|---:|
| main_line_differs_from_selected | 153 |
| no_spreads_snapshot | 3616 |

## Interpretation

- `odds_at_prediction` currently stores the main spread line and implied fields, not the selected-line raw quote or full spread ladder.
- A reasoning edge can therefore exist without a reconstructible entry price.
- Derived-field mismatches indicate that stored edge/implied values may have been recomputed from a later odds snapshot or are legacy residue.
- This report is diagnostic only; it does not modify predictions or odds.

## Derived-Field Mismatches

| Prediction | Selection | Status | Reasoning edge | Stored edge | Reasoning implied | Stored implied |
|---:|---|---|---:|---:|---:|---:|
| 1343 | Away -0.25 | edge_stale | 6.2% | 16.2% | 45.8% | 45.8% |
| 299399 | Home -0.50 | edge_and_implied_stale | 10.9% | 6.0% | 45.7% | 50.6% |
