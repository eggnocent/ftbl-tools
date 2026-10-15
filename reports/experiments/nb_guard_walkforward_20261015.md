# NB variance-guard walk-forward — 20261015

## Point-in-time definition

Every observation is an immutable `OuReplaySnapshot`; admissibility is `entry_status(match_date, captured_at, captured_at, "PREMATCH") == "VALID"`, which applies `utc_naive` and `wib_naive_to_utc_naive`. No current TeamStats is read.

- Primer: largest snapshot id among valid pre-kickoff captures, one per match: **n=281**; raw Poisson z mean/variance = **0.0406/1.1926**.
- Sekunder: all valid pre-kickoff snapshots: **n=301**; raw Poisson z mean/variance = **0.0247/1.2635**.
The two cohorts are deliberately reported separately. Secondary is not independent because 20 captures repeat fixtures.

## How parameters are fit

For each kickoff group, φ (and k/m when applicable) is selected only by minimum **prior** total-distribution log loss. Training observations must have `kickoff < test kickoff`; ties follow the listed grid order. With no prior outcome the candidate falls back to frozen status quo. The `*_in_sample_control` rows select the same grid on the entire evaluated cohort and are explicitly leaked controls, not evidence.

## Results

| candidate | Primer (independent fixture) | Sekunder (all PIT-safe captures) |
|---|---|---|
| A_status_quo | n=281; P→NB=0; LL=1.9870; Br=0.8457; BTTS=0.2668; z=0.0374/1.1682; χ²/n=0.0663 | n=301; P→NB=0; LL=2.0222; Br=0.8539; BTTS=0.2750; z=0.0221/1.2388; χ²/n=0.0842 |
| B_floor_fit_walk_forward | n=281; P→NB=103; LL=1.9782; Br=0.8437; BTTS=0.2678; z=0.0346/1.0593; χ²/n=0.0593 | n=301; P→NB=115; LL=2.0092; Br=0.8511; BTTS=0.2749; z=0.0201/1.1215; χ²/n=0.0805 |
| C_shrink_fit_walk_forward | n=281; P→NB=23; LL=1.9854; Br=0.8453; BTTS=0.2663; z=0.0369/1.1511; χ²/n=0.0646 | n=301; P→NB=25; LL=2.0202; Br=0.8534; BTTS=0.2743; z=0.0221/1.2216; χ²/n=0.0840 |
| D_floor_gate_fit_walk_forward | n=281; P→NB=103; LL=1.9782; Br=0.8437; BTTS=0.2678; z=0.0346/1.0593; χ²/n=0.0593 | n=301; P→NB=115; LL=2.0092; Br=0.8511; BTTS=0.2749; z=0.0201/1.1215; χ²/n=0.0805 |
| D_shrink_gate_fit_walk_forward | n=281; P→NB=23; LL=1.9854; Br=0.8453; BTTS=0.2663; z=0.0369/1.1511; χ²/n=0.0646 | n=301; P→NB=25; LL=2.0202; Br=0.8534; BTTS=0.2743; z=0.0221/1.2216; χ²/n=0.0840 |
| B_floor_in_sample_control | n=281; P→NB=107; LL=1.9777; Br=0.8437; BTTS=0.2675; z=0.0350/1.0565; χ²/n=0.0594 | n=301; P→NB=119; LL=2.0088; Br=0.8511; BTTS=0.2746; z=0.0205/1.1189; χ²/n=0.0807 |
| C_shrink_in_sample_control | n=281; P→NB=14; LL=1.9818; Br=0.8445; BTTS=0.2660; z=0.0392/1.1468; χ²/n=0.0636 | n=301; P→NB=17; LL=2.0169; Br=0.8526; BTTS=0.2741; z=0.0243/1.2177; χ²/n=0.0818 |
| D_floor_gate_in_sample_control | n=281; P→NB=107; LL=1.9777; Br=0.8437; BTTS=0.2675; z=0.0350/1.0565; χ²/n=0.0594 | n=301; P→NB=119; LL=2.0088; Br=0.8511; BTTS=0.2746; z=0.0205/1.1189; χ²/n=0.0807 |
| D_shrink_gate_in_sample_control | n=281; P→NB=14; LL=1.9818; Br=0.8445; BTTS=0.2660; z=0.0392/1.1468; χ²/n=0.0636 | n=301; P→NB=17; LL=2.0169; Br=0.8526; BTTS=0.2741; z=0.0243/1.2177; χ²/n=0.0818 |
| E_remove_guard_no_floor | undefined (263) | undefined (280) |

Scores: LL = categorical total-goals log loss; Br = multiclass total-PMF Brier; BTTS = binary Brier Yes/No; z is diagnostic only. Lower LL/Brier is better.

## Recommendation

Recommendation: **do not cut over**. The best primary walk-forward candidate by total log loss is `B_floor_fit_walk_forward`; retain legacy production behaviour and, at most, shadow this rule. Parameter search is broad relative to n=281, and the confidence intervals below must exclude no-effect before any production enablement.

Paired bootstrap (candidate − status quo), resampled by fixture so secondary duplicate captures are clustered:

```json
{
  "primary": {
    "total_logloss": {
      "delta": -0.008735379234016913,
      "ci95": [
        -0.022429793548150317,
        0.00373834128464561
      ]
    },
    "total_brier": {
      "delta": -0.002019550168363469,
      "ci95": [
        -0.005181268118056998,
        0.0006858115257703829
      ]
    },
    "btts_brier": {
      "delta": 0.001007601612099645,
      "ci95": [
        -0.003563359430604978,
        0.005569533807829175
      ]
    }
  },
  "secondary": {
    "total_logloss": {
      "delta": -0.012909083459011256,
      "ci95": [
        -0.028744161940482894,
        0.0009133446396499177
      ]
    },
    "total_brier": {
      "delta": -0.0027690916154355255,
      "ci95": [
        -0.005888396450291025,
        -1.049657693059766e-05
      ]
    },
    "btts_brier": {
      "delta": -7.023392815794666e-05,
      "ci95": [
        -0.004769723127035823,
        0.004573608843537422
      ]
    }
  }
}
```

## Reliability (recommendation)

### Primer

| band | n | mean prediction | hit rate |
|---|---:|---:|---:|
| 0.50-0.55 | 58 | 0.5267 | 0.5517 |
| 0.55-0.6 | 80 | 0.5740 | 0.5750 |
| 0.60-0.65 | 82 | 0.6255 | 0.6341 |
| 0.65-0.7 | 68 | 0.6730 | 0.6618 |
| 0.70-0.75 | 62 | 0.7252 | 0.5806 |
| 0.75-+ | 81 | 0.8075 | 0.6173 |

### Sekunder

| band | n | mean prediction | hit rate |
|---|---:|---:|---:|
| 0.50-0.55 | 62 | 0.5259 | 0.5484 |
| 0.55-0.6 | 88 | 0.5746 | 0.5795 |
| 0.60-0.65 | 90 | 0.6256 | 0.6111 |
| 0.65-0.7 | 70 | 0.6732 | 0.6714 |
| 0.70-0.75 | 72 | 0.7247 | 0.5000 |
| 0.75-+ | 81 | 0.8075 | 0.6173 |

## Walk-forward parameter folds

Counts below are choices made before each kickoff; full per-fold choices are preserved in JSON.

### Primer

- `B_floor_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "B_floor_phi_1.25": 276}`
- `C_shrink_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "C_shrink_phi_1.10_k_0": 46, "C_shrink_phi_1.10_k_20": 27, "C_shrink_phi_1.10_k_8": 6, "C_shrink_phi_1.25_k_20": 71, "C_shrink_phi_1.25_k_8": 126}`
- `D_floor_gate_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "D_floor_phi_1.25_m_0": 276}`
- `D_shrink_gate_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "D_shrink_phi_1.10_k_0_m_0": 46, "D_shrink_phi_1.10_k_20_m_0": 27, "D_shrink_phi_1.10_k_8_m_0": 6, "D_shrink_phi_1.25_k_20_m_0": 71, "D_shrink_phi_1.25_k_8_m_0": 126}`

### Sekunder

- `B_floor_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "B_floor_phi_1.25": 296}`
- `C_shrink_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "C_shrink_phi_1.10_k_0": 48, "C_shrink_phi_1.10_k_20": 29, "C_shrink_phi_1.10_k_8": 6, "C_shrink_phi_1.25_k_20": 71, "C_shrink_phi_1.25_k_8": 142}`
- `D_floor_gate_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "D_floor_phi_1.25_m_0": 296}`
- `D_shrink_gate_fit_walk_forward`: `{"A_status_quo_no_prior": 5, "D_shrink_phi_1.10_k_0_m_0": 48, "D_shrink_phi_1.10_k_20_m_0": 29, "D_shrink_phi_1.10_k_8_m_0": 6, "D_shrink_phi_1.25_k_20_m_0": 71, "D_shrink_phi_1.25_k_8_m_0": 142}`

## Discriminative slices (recommended candidate)

Deltas are candidate − status quo. Small `n` is reported, not generalized.

| cohort / slice | n | Δ LL | Δ total Brier | Δ BTTS Brier |
|---|---:|---:|---:|---:|
| Primer / n_lt_3 | 12 | 0.0000 | 0.0000 | 0.0000 |
| Primer / n_gte_3 | 253 | -0.0107 | -0.0024 | 0.0001 |
| Primer / tier_a | 162 | -0.0045 | -0.0000 | 0.0010 |
| Primer / tier_b | 101 | -0.0197 | -0.0060 | -0.0016 |
| Primer / market_implied_present | 276 | -0.0093 | -0.0021 | 0.0008 |
| Primer / market_implied_absent | 5 | 0.0180 | 0.0028 | 0.0112 |
| Sekunder / n_lt_3 | 12 | 0.0000 | 0.0000 | 0.0000 |
| Sekunder / n_gte_3 | 273 | -0.0151 | -0.0032 | -0.0011 |
| Sekunder / tier_a | 178 | -0.0108 | -0.0010 | -0.0001 |
| Sekunder / tier_b | 105 | -0.0212 | -0.0066 | -0.0029 |
| Sekunder / market_implied_present | 296 | -0.0135 | -0.0029 | -0.0003 |
| Sekunder / market_implied_absent | 5 | 0.0180 | 0.0028 | 0.0112 |

## Coverage and evidence limits

- Primary: both variances=125/281; both `matches_played`=262/281; n distribution={"1": 4, "2": 8, "3": 19, "4": 41, "5": 25, "6": 68, "7": 27, "8": 14, "9": 13, "10": 1, "11": 5, "12": 6, "14": 3, "15": 3, "18": 1, "19": 4, "20": 8, "21": 5, "22": 1, "23": 1, "24": 5, "25": 2, "26": 1}.
- Secondary: both variances=140/301; both `matches_played`=282/301; n distribution={"1": 4, "2": 8, "3": 19, "4": 41, "5": 25, "6": 72, "7": 27, "8": 16, "9": 23, "10": 1, "11": 5, "12": 6, "14": 3, "15": 3, "18": 1, "19": 4, "20": 8, "21": 6, "22": 2, "23": 1, "24": 5, "25": 4, "26": 1}.
- Frozen payloads do not persist `var_goals_home_matches`/`away_matches`; C/D use the production-context proxy `matches_played`, not an asserted side-variance count. Thus n-aware shrinkage is sensitivity evidence only.
- n=281 and many correlated grid choices are underpowered for a deployment claim. `var(z)` approaching 1 is not treated as a win criterion; it can be mechanically optimized by φ.
- The next expansion is PIT-safe TeamStatSnapshot/TeamStatValues reconstruction with strict `captured_at < kickoff`, frozen λ, and persisted side-specific variance n. Its cost is a new as-of join/audit and potentially sparse coverage; it is not performed here.
- Historical published BTTS model_probability is absent; BTTS here is the frozen/recomputed score-matrix probability, not a calibration audit of published BTTS picks.

## Proposed opt-in patch (not applied)

No production file is changed. If a preregistered forward shadow confirms the simple floor arm, use a default-off control and legacy killswitch:

```diff
diff --git a/backend/services/llm_service.py b/backend/services/llm_service.py
@@
+_NB_VARIANCE_GUARD_LEGACY = os.environ.get('NB_VARIANCE_GUARD_LEGACY', '1').lower() in ('1', 'true', 'yes')
+_NB_VARIANCE_FLOOR_PHI = float(os.environ.get('NB_VARIANCE_FLOOR_PHI', '1.25'))
@@ after var_home/var_away resolution
+if not _NB_VARIANCE_GUARD_LEGACY:
+    if var_home is not None: var_home = max(var_home, _NB_VARIANCE_FLOOR_PHI * lam_home)
+    if var_away is not None: var_away = max(var_away, _NB_VARIANCE_FLOOR_PHI * lam_away)
```

## Reproduce

```bash
PYTHONPATH=. ./venv/bin/python /tmp/nb_guard_walkforward_run.py
```
