# Asian Handicap Settlement Audit

Generated: `2026-08-08T03:12:59.625668+00:00`  
Population: all persisted asian_handicap predictions on finished matches with valid scores  
Score authority: matches.home_score/away_score final values

## Summary

- Raw AH predictions: **3795**
- Valid predictions: **3769**
- Invalid predictions: **26**
- Unique matches: **3768**
- Best Bet AH rows: **1163**
- Coarse production accuracy: **58.0%**
- Stake-weighted effective rate: **60.7%**
- Half outcome rate: **18.8%**
- Push rate: **0.0%**
- Mean unit settlement: **0.193**

## Outcome Distribution

| Outcome | Count |
|---|---:|
| win | 1957 |
| half_win | 230 |
| push | 0 |
| half_loss | 478 |
| loss | 1104 |

## Reconciliation

- AccuracyLog coverage: **99.9%**
- Score snapshot mismatches: **0**
- Stored verdict mismatches against final score: **0**
- Stored verdict mismatches against check-time snapshot: **0**

`Effective rate` is not ROI; odds and commission are intentionally excluded from this audit.

### Exact Selection

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| Away +0.25 | 240 | 56.7% | 49.8% | 27.5% | 0.0% | -0.004 |
| Away +0.50 | 417 | 55.9% | 55.9% | 0.0% | 0.0% | 0.118 |
| Away +0.75 | 275 | 63.6% | 69.6% | 17.1% | 0.0% | 0.358 |
| Away -0.25 | 737 | 46.0% | 53.0% | 26.5% | 0.0% | 0.052 |
| Away -0.50 | 143 | 54.5% | 54.5% | 0.0% | 0.0% | 0.091 |
| Away -0.75 | 87 | 65.5% | 61.8% | 19.5% | 0.0% | 0.213 |
| Home +0.25 | 232 | 69.8% | 63.0% | 37.1% | 0.0% | 0.211 |
| Home +0.50 | 112 | 58.0% | 58.0% | 0.0% | 0.0% | 0.161 |
| Home -0.25 | 921 | 55.5% | 63.3% | 24.8% | 0.0% | 0.233 |
| Home -0.50 | 329 | 66.9% | 66.9% | 0.0% | 0.0% | 0.337 |
| Home -0.75 | 248 | 78.6% | 75.6% | 24.6% | 0.0% | 0.450 |

### Line Type

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| half | 1002 | 59.5% | 59.5% | 0.0% | 0.0% | 0.190 |
| quarter | 2764 | 57.5% | 61.1% | 25.6% | 0.0% | 0.194 |

### Line Depth

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| deep | 638 | 69.4% | 70.7% | 20.8% | 0.0% | 0.371 |
| shallow | 3131 | 55.7% | 58.7% | 18.4% | 0.0% | 0.157 |

### Favourite Status

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| favourite | 2469 | 56.8% | 61.5% | 20.3% | 0.0% | 0.206 |
| underdog | 1300 | 60.3% | 59.2% | 15.9% | 0.0% | 0.169 |

### Best Bet vs Candidate

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| best_bet | 1163 | 64.8% | 67.4% | 15.0% | 0.0% | 0.322 |
| candidate | 2606 | 55.0% | 57.6% | 20.5% | 0.0% | 0.136 |

### Confidence Bucket

| Group | N | Coarse | Effective | Half | Push | Unit |
|---|---:|---:|---:|---:|---:|---:|
| 0.55-0.59 | 875 | 59.2% | 62.7% | 18.2% | 0.0% | 0.231 |
| 0.60-0.64 | 299 | 56.9% | 58.3% | 17.7% | 0.0% | 0.152 |
| 0.65-0.69 | 485 | 60.2% | 65.0% | 18.8% | 0.0% | 0.271 |
| <0.55 | 1731 | 56.8% | 58.9% | 21.8% | 0.0% | 0.159 |
| >=0.70 | 379 | 59.1% | 60.2% | 7.1% | 0.0% | 0.197 |

## Invalid Rows

| Reason | Count |
|---|---:|
| match_not_finished | 26 |

## Scope Notes

- The full Prediction population is authoritative for candidate priors; Best Bet is only a reporting segment.
- No database rows are updated by the audit.
- ROI/CLV is deferred because this phase validates settlement semantics first.
- Full row-level data and mismatch details are available in the companion JSON file.
