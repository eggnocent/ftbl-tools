# Asian Handicap exact-quote EV calibration

Calibration version: `ah_exact_ev_market_anchor_v1`. Decision use: **shadow only**.

The fitted model weight uses only matches before 9 September 2026; later matches
are a chronological holdout. The market anchor is the frozen 1xBet no-vig
1X2 probability vector. Every EV is calculated against the frozen exact AH odds
with full/half win and loss payouts. Market-only weight 0 is a baseline,
not proof that an independent positive betting edge exists.

Reconstructible contracts: **412**; physical exact quotes
verified: **379**; fitted model weight:
**0.00**.

| Cohort | N | Raw model log loss | Calibrated log loss | Raw model EV | Calibrated EV | Realized ROI |
|---|---:|---:|---:|---:|---:|---:|
| train | 249 | 1.020 | 0.973 | +3.7% | -6.7% | -16.2% |
| holdout | 163 | 1.062 | 1.023 | +1.6% | -7.1% | -12.9% |
| holdout_odds_at_least_2 | 55 | 1.149 | 1.069 | +31.3% | -8.7% | -22.6% |
| holdout_ungated | 105 | 1.057 | 1.024 | +4.5% | -7.3% | -0.6% |
| holdout_ungated_odds_at_least_2 | 39 | 1.147 | 1.116 | +29.2% | -8.9% | -16.4% |
| physical_quote_verified | 379 | 1.047 | 0.998 | +2.4% | -6.8% | -16.3% |

The holdout bootstrap interval for raw-model minus market-anchor log loss is
`[-0.0018473394807530215, 0.07940435719296615]`; for odds >=2.00 it is
`[0.0019731236878533275, 0.16014645161174035]`.

**Interpretation:** The historical model adds no demonstrated predictive value
over this single-bookmaker anchor in the fitted sample. The shadow calibration
therefore puts zero weight on the model. Because that baseline almost never
produces positive EV at the same bookmaker's execution price, this audit does
not support an AH Best Bet cutover or a positive-EV claim. Collect forward
exact-quote and closing evidence before promoting a new selection policy.
