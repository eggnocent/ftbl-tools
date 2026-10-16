# AH adversarial EV stress test

**Eksploratif; shadow only.** Parameter fit hanya memakai data sebelum cutoff. Seluruh angka EV memakai quote AH persis dan settlement quarter-line. Holdout adalah catatan historis selector, bukan seluruh pasar, sehingga ada selection bias. Ambang ditampilkan lengkap; jangan memilih yang terbaik sesudah melihat hasil.

Data: 249 train, 163 holdout, 412 total. Fit beta=0.30, temperature=0.70; direct-blend weight=0.00.

| Metode holdout | N | Log loss | Brier | EV rata-rata | ROI semua | ROI EV≥0 | ROI EV≥5% | ROI EV≥10% | ROI EV≥20% |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| market_anchor | 163 | 1.023 | 0.614 | -7.1% | -12.9% | -100.0% | — | — | — |
| raw_model | 163 | 1.062 | 0.640 | +1.6% | -12.9% | -18.3% | -26.7% | -31.9% | -30.7% |
| direct_blend_trainfit | 163 | 1.023 | 0.614 | -7.1% | -12.9% | -100.0% | — | — | — |
| market_temperature_trainfit | 163 | 1.029 | 0.619 | -4.6% | -12.9% | -7.2% | -22.7% | — | — |
| model_temperature_trainfit | 163 | 1.070 | 0.645 | +7.8% | -12.9% | -16.0% | -14.6% | -21.0% | -27.2% |
| adversarial_logit_mix_trainfit | 163 | 1.033 | 0.620 | +0.1% | -12.9% | -15.5% | -4.0% | +48.3% | — |

For adversarial logit-mix EV≥0: n=84, realized ROI=-15.5%, cluster-bootstrap 95% interval=[-0.31486904761904766, 0.008023809523809515].

**Interpretation:** logit-mix fitted on old data does not beat the market anchor on holdout log loss/Brier. The EV≥10% slice shows a positive retrospective result on only 7 matches, but the threshold sweep and sample size make that result hypothesis-generating only. Do not deploy or claim profitability from it. The raw model produces much larger positive EV predictions but materially worse realized ROI.
