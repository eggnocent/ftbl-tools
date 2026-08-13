# Audit matematika core Python 1X2 — 2026-08-13

## Scope dan verdict

Audit ini hanya mencakup jalur Python yang membentuk lambda dan probabilitas 1X2. Tidak ada perubahan pada DeepSeek, treatment, rollout, atau policy ekonomi.

Verdict: **`1X2_MATH_NEEDS_FIX`**. Score engine Poisson/Negative-Binomial/Dixon–Coles telah dibuat valid dan teruji, tetapi jalur feature-to-lambda masih mempunyai satu overlap yang terkonfirmasi (absensi pemain) serta risiko PIT dan cross-league yang harus diselesaikan sebelum seluruh kontrak 1X2 dapat disebut bersih.

## 1. Jalur runtime aktual

1. `PredictionService.predict_by_match_id` mengambil match dan menetapkan cutoff history.
2. `_get_enriched_stats` mengambil `TeamStats`, melakukan name resolution dan, jika sample kompetisi kurang dari 20, fallback ke liga domestik. `_blend_euro_stats` mencampur data kompetisi bila tersedia.
3. `prepare_match_source_arbitration` dapat memilih source canonical; default shadow mempertahankan legacy source.
4. `_apply_early_season_blending` / `blend_lambda_inputs` membentuk rate current/prior-season secara per-field.
5. Venue split di-blend menuju overall menurut cup/HA policy; `LeagueEff` dapat menskalakan xG pada domestic league dengan HA lemah.
6. `_compute_adjusted_lambdas` membentuk baseline xG yang dikoreksi xGA lawan relatif terhadap mean liga. Bila DC ratings aktif, `AdjSkip-DC` mengembalikan carrier `adj_lambda` ke raw venue xG agar opponent strength tidak dihitung dua kali.
7. Sebelum score model, `adj_lambda` dapat dipengaruhi lineup-xG legacy (default off), legacy missing-player, player module, rest, DVI, dan IBQ.
8. `llm_service.predict_match`—meski nama modulnya historis—menjalankan math Python: cup dampening, NT shrink, offensive efficiency, L5 attack, L5 defense, DC-rating blend, optional NT market-lambda anchor, dan knockout factor.
9. `_compute_ensemble_markets` membangun matriks Poisson, optional Negative Binomial, blend, koreksi Dixon–Coles, normalisasi, lalu menjumlahkan H/D/A.
10. `_python_select_markets` membaca H/D/A. Dalam default `bounded`, arah awal Python berasal dari argmax dengan Draw sebagai tie-break. Confidence/risk dan business gates diproses terpisah.
11. Platt remap secara eksplisit mengecualikan 1X2; `model_probability` tetap probabilitas outcome terpilih dari matriks, sedangkan `confidence` adalah risk/display score.

## 2. Formula lambda formal

Pipeline bersifat piecewise dan memuat affine blend, cap, dan rounding; karena itu tidak dapat direduksi secara jujur menjadi satu produk multiplier saja. Untuk sisi home:

```text
xH = first_available(xG_home_per_match, xG_overall_per_match, 1.3)
dA = xGA_away_away / mean_league(xGA_away)
mA = clip(0.35 + 0.65*dA, 0.80, 1.20)
baseH = clip(xH*mA, 0.30, 4.50)
```

Sisi away simetris:

```text
xA = first_available(xG_away_per_match, xG_overall_per_match, 1.3)
dH = xGA_home_home / mean_league(xGA_home)
mH = clip(0.35 + 0.65*dH, 0.80, 1.20)
baseA = clip(xA*mH, 0.30, 4.50)
```

Jika league DC ratings tersedia dan `AdjSkip-DC` aktif, `baseH/baseA` kembali ke `xH/xA` sebelum hook feature. Hook pre-score secara berurutan membentuk:

```text
carrierH = clip(xH * legacy_lineup * legacy_missing * player * rest * rest_diff * DVI_away * IBQ_home, .30, 4.50)
rawH = cup_dampen(NT_shrink(carrierH))
rawH = rawH * OffEffH        # hanya jika adj_lambda tidak tersedia
l5H = rawH * (1 + wL5*clip((xG_H_L5-xG_H)/xG_H, -.20, .20))
l5defH = l5H * clip(exp(.03*away_def_ratio), 1-cap, 1+cap)
dcBlendH = (1-wDC)*l5defH + wDC*lambdaH_DC
lambdaH = knockout_factor * optional_market_anchor(dcBlendH)
```

Formula away identik dengan subject/opponent ditukar. Setiap tahap yang disebut `clip` juga melalui pembulatan tiga desimal di implementasi. Source-arbitration production mode dapat menonaktifkan opponent-adjusted/DVI/IBQ sehingga formula aktual selalu harus dibaca bersama trace source dan mode.

## 3. Kontrak unit

| Quantity | Unit |
|---|---|
| xG, xGA, goals, lambda | expected goals per team per match |
| variance | goals squared per match |
| probability internal | fraction 0–1 |
| `p1x2` presentation | percent 0–100 |
| form points | score/rank heuristic, tidak masuk H/D/A langsung |
| `att_delta_z`, missing z | standardized dimensionless score |
| player/rest/cup/DVI/IBQ factors | dimensionless multiplier |
| `rho` | dimensionless DC dependency parameter |

Boundary score engine kini menolak boolean, NaN, infinity, lambda negatif, lambda di atas 10 (indikasi salah unit seperti 120 vs 1.20), variance negatif/non-finite, dan ensemble weight di luar `[0,1]`.

## 4. Season, venue, dan competition

- Schedule current-season: `0–2=.10`, `3–4=.25`, `5–7=.50`, `8–9=.75`, `>=10=1.0`.
- Bila current dan prior tersedia, rate = `w*current + (1-w)*prior`.
- Bila prior tidak tersedia, nilai current dipertahankan penuh (`current_only`), bukan dikalikan 10%. Metadata tetap menampilkan nominal weight sehingga log dapat disalahbaca, tetapi nilai matematis ternormalisasi dengan benar.
- Konsekuensinya, pada `0 current matches + prior unavailable` satu-satunya source rate mendapat bobot efektif 100%, walau metadata tetap menulis current 10%/prior 90%. Ini bukan missing-mass bug, tetapi merupakan high-variance fallback policy; source sample count dan effective weight perlu dibuat eksplisit sebelum model dianggap fully auditable.
- L5 memerlukan minimal tiga current-season observations dan tidak diwarisi dari prior season.
- Venue-specific attack dibandingkan dengan venue-specific defense dan league defense baseline pada jalur opponent-adjustment. Tidak ada pembagian attack strength terhadap league attack mean; ini model `team xG × relative opponent defense`, bukan model attack/defense strength klasik lengkap.
- Domestic home advantage: **`SINGLE_COUNTED`** di raw path melalui venue split; tidak ada generic home multiplier tambahan. DC ratings mempunyai `exp(gamma)` sendiri lalu di-blend sebagai model kedua, bukan dikalikan lagi.
- Cup: **`POTENTIALLY_DOUBLE_COUNTED`**. Venue stats sudah di-shrink menuju overall lalu faktor home/away cup yang asimetris diterapkan. Ini mungkin calibration yang disengaja, tetapi belum ada attribution test yang membuktikan dua langkah dibutuhkan bersama.
- Cross-league cup fallback langsung membandingkan rate domestic masing-masing tim. Tidak ada league-strength coefficient. Cup dampening bukan normalisasi kekuatan liga. Ini asumsi model yang material.

## 5. Adjustment audit

### Cup

UEFA factors adalah UCL `.97/.94`, UEL `.95/.90`, UECL/default `.93/.88`; domestic cup `.93/.90`. Faktor hanya diterapkan sekali di `predict_match`. Second-leg aggregate factor kemudian dapat mengalikan kedua lambda (`1.04–1.12`). Nilai hard-coded dan belum mempunyai policy-version tersendiri.

### Offensive efficiency

`OffEff=clip(goals_per_match/xG_per_match, .82, 1.22)`, aktif bila deviasi di atas 5% dan `adj_lambda` tidak tersedia. Tidak ada minimum sample tersendiri. Karena baseline berasal dari xG, multiplier ini dapat mengembalikan lambda hampir persis ke goals; bila LeagueEff sebelumnya mengalikan xG, ratio goals/xG dapat membatalkan scaling tersebut. Ini **`POTENTIAL_DOUBLE_COUNT`/cancellation**, bukan bug aritmetika.

### Form/momentum

- L5 xG attack kini hanya diterapkan sekali sebagai blend `.30` (atau `.50` pada PL/Serie A/La Liga), dengan relative movement cap ±20%.
- L5 xGA mengubah lambda lawan melalui `exp(.03*ratio)`, cap ±3% (NT ±2%).
- W/D/L dan adjusted-form tidak mengubah H/D/A; disagreement hanya memangkas `confidence` sebesar default `.02`.
- Player match-log form dapat memengaruhi player multiplier bila module ACTIVE; itu feature yang berbeda dari team W/D/L form.

### Player/lineup

- Player module full menggunakan `exp(.05*z_attack - .04*z_missing_attack + .04*z_opponent_missing_defense + .03*GK_absence)` dan cap default ±5%.
- Subject/opponent sign home-away simetris. Missing defense lawan menaikkan attack side yang benar.
- Hanya status `ACTIVE` boleh masuk lambda. `LOW_CONFIDENCE`, `PROMPT_ONLY`, dan `SKIPPED` tidak mengubah lambda.
- **`CONFIRMED_DOUBLE_COUNT`**: legacy missing-player adjustment berjalan lebih dulu (hingga 18%), lalu mode player-module default `full` membaca absensi yang sama lagi (hingga 5%) pada side ACTIVE. Tidak diubah dalam audit karena keputusan memilih/menggabungkan estimator memerlukan evaluasi kebijakan, bukan sekadar koreksi tanda.

### Rest/DVI/IBQ

- Rest absolute memakai `.92/.97/1/.98/.95`; bila home lebih rested minimal dua hari, home menerima counter-factor `.95` lagi. Co-fire ini empiris dan berpotensi overlap.
- `DVI`: `clip(1 + (DVI-.5)*.03, .95, 1.10)` ke lambda lawan.
- `IBQ`: `clip(1 + .5*IBQ, .95, 1.10)` ke lambda sendiri.

## 6. Score model

Poisson marginal menggunakan `exp(-lambda)*lambda^k/k!`. NB hanya aktif bila kedua variance > mean dan sample minimum minimal 10; matrix blend default adalah league `.65 NB`, cup `.45`, NT `.55`, high-variance top league sampai `.80`, low-data `.45`.

Score support sekarang adaptive. Grid historis `0..6` menjadi minimum, lalu tiap marginal diperpanjang sampai omitted mass `<=5e-11` (hard maximum 256). Contoh pre-fix retained mass:

| lambda H/A | old 0..6 mass | lost mass | new max goal | new pre-DC mass |
|---|---:|---:|---:|---:|
| 1.2 / 1.2 | 0.99949784 | 0.00050216 | 13 | 0.99999999990 |
| 2.5 / 0.5 | 0.98581170 | 0.01418830 | 18 / 10 | 0.99999999996 |
| 4.0 / 4.0 | 0.79090077 | 0.20909923 | 23 | 0.99999999998 |

Dixon–Coles factors yang digunakan:

```text
tau(0,0) = 1 - lambdaH*lambdaA*rho
tau(1,0) = 1 + lambdaA*rho
tau(0,1) = 1 + lambdaH*rho
tau(1,1) = 1 - rho
tau(other) = 1
```

Sign mengikuti implementasi DC: rho positif menekan 0-0/1-1 dan menambah 1-0/0-1; rho negatif melakukan kebalikannya. Fitted rho sekarang diproyeksikan ke interval admissible per fixture sehingga empat cell tidak negatif. Contoh lambda 4/4 dan cup rho `.0886`: rho efektif `<1/16` dan minimum cell tetap nonnegative; sebelum fix `tau(0,0)=-.4176`.

Catatan asumsi: tau klasik diterapkan setelah campuran Poisson/NB. Identitas mass-preserving DC tepat untuk base Poisson, tidak persis untuk arbitrary NB mixture; normalisasi eksplisit mempertahankan probability measure, tetapi ini model hybrid, bukan DC klasik murni.

Setelah koreksi, matrix divalidasi finite/nonnegative dan dinormalisasi. Ekstraksi tepat:

```text
P(Home) = sum M[h,a] untuk h>a
P(Draw) = sum M[h,a] untuk h=a
P(Away) = sum M[h,a] untuk h<a
```

`p1x2_exact` berjumlah satu dalam tolerance `1e-12`; display satu-desimal juga dipaksa berjumlah 100.0 tanpa mengubah ordering.

## 7. Calibration dan pick

- Tidak ada calibrator probabilitas multiclass pada final H/D/A saat ini.
- Platt mengubah heuristic `confidence` market lain dan secara eksplisit mengecualikan 1X2 serta EU handicap. Ia tidak menulis kembali score matrix/HDA.
- `confidence` dapat berubah karena edge, form, data quality, early season, dan cap lain; `model_probability` tetap P outcome yang dipilih.
- Default bounded Python direction berawal dari argmax H/D/A (Draw menang pada rounded tie). Business logic dan legacy diagnostic mode dapat menghasilkan pick yang berbeda dari pure argmax; itu policy selection, bukan transformasi H/D/A. Legacy mode memerlukan diagnostic authorization.

## 8. Property, edge, sensitivity

Tests mencakup lambda `0/0`, sangat kecil, `.2/.2`, `1.2/1.2`, `2.5/.5`, dan `4/4`: semua finite, nonnegative, normalized, dan tanpa NaN. Own-lambda monotonicity serta symmetry pada equal lambda lulus. Menurunkan kedua equal lambda menaikkan draw probability.

Representative sensitivity menggunakan lambda `1.4/1.1`, league rho fixed `-0.0257`; baseline H/D/A = `43.479/27.284/29.236%`:

| Perturbation | lambda H/A | delta H pp | delta D pp | delta A pp |
|---|---|---:|---:|---:|
| home -5% | 1.330 / 1.100 | -1.892 | +0.612 | +1.279 |
| home +5% | 1.470 / 1.100 | +1.850 | -0.620 | -1.230 |
| away -5% | 1.400 / 1.045 | +1.275 | +0.197 | -1.472 |
| away +5% | 1.400 / 1.155 | -1.244 | -0.217 | +1.461 |
| both -5% | 1.330 / 1.045 | -0.632 | +0.859 | -0.226 |
| both +5% | 1.470 / 1.155 | +0.593 | -0.792 | +0.199 |

Tidak ada swing aneh dari perturbation ±5%; per-side 5% lambda move menghasilkan sekitar 1.2–1.9 pp pada win probability di fixture representatif.

## 9. Double-counting matrix

| Factor | Raw data | Applied at | Classification |
|---|---|---|---|
| xG | team/venue xG | baseline lambda | `NO_OVERLAP` after L5 fix |
| xGA | opponent venue xGA / league mean | opponent adjustment | `NO_OVERLAP` when AdjSkip-DC active |
| goals | goals/match | OffEff and DC ratings | `POTENTIAL_DOUBLE_COUNT` |
| goals/xG | goals and xG | OffEff | `POTENTIAL_DOUBLE_COUNT` / LeagueEff cancellation |
| L5 xG | recent match xG | one momentum blend | `NO_OVERLAP` after fix |
| W/D/L form | result history | confidence only | `NO_OVERLAP` with H/D/A |
| home advantage | venue splits; DC gamma | raw model and DC model blend | `NO_OVERLAP` domestic; cup potential |
| cup | venue shrink + side dampen + KO factor | pre-score lambda | `POTENTIAL_DOUBLE_COUNT` |
| rest | last-match date | absolute + differential | `POTENTIAL_DOUBLE_COUNT` |
| lineup | player delta | player module | `NO_OVERLAP` if legacy lineup blend remains off |
| absences | same missing list | legacy missing + player full | `CONFIRMED_DOUBLE_COUNT` |
| shots/GAP | shots | O/U/BTTS downstream, not H/D/A | `NO_OVERLAP` for 1X2 |
| league strength | none | not applied cross-league | missing model term/assumption |
| market odds | h2h/totals/spread | rare NT lambda anchor | economic endogeneity risk |

## 10. Golden fixtures dan Poisson-vs-DC

Golden fixtures tidak membaca `football.db`; rho dipaku di test.

| Fixture | lambda H/A | Pure Poisson H/D/A % | DC H/D/A % | DC delta pp |
|---|---|---|---|---|
| evenly matched | 1.2 / 1.2 | 36.169 / 27.662 / 36.169 | 35.833 / 28.334 / 35.833 | -.336 / +.671 / -.336 |
| strong home | 2.5 / .5 | 81.071 / 13.439 / 5.490 | 80.911 / 13.759 / 5.330 | -.160 / +.320 / -.160 |
| strong away | .5 / 2.5 | 5.490 / 13.439 / 81.071 | 5.330 / 13.759 / 80.911 | -.160 / +.320 / -.160 |
| low scoring | .4 / .4 | 23.793 / 52.415 / 23.793 | 23.608 / 52.784 / 23.608 | -.185 / +.370 / -.185 |
| high scoring | 2.2 / 1.8 | 47.503 / 20.345 / 32.152 | 47.317 / 20.718 / 31.965 | -.186 / +.373 / -.186 |
| cup fallback | 1.209 / .99 | 41.047 / 28.909 / 30.045 | 42.223 / 26.557 / 31.221 | +1.176 / -2.352 / +1.176 |

Perubahan DC berada pada struktur low-score dan tidak menimbulkan unexplained large swing pada fixtures ini. Cup rho positif `.0886` memang mengurangi draw lebih kuat daripada fitted league rho negatif `-.0257`.

## 11. Magic-number inventory

| Policy | Numbers | Config/version status |
|---|---|---|
| default/raw lambda | `1.3`, clamp `.3–4.5`; boundary max `10` | fallback hard-coded; boundary tested |
| minimum stats | competition `20`; recent xG `3` | module constants, not external policy version |
| season blend | `.10/.25/.50/.75/1.0` | `early_season_v1` |
| opponent defense | blend `.65`, cap ±20% | hard-coded, tested indirectly |
| cup venue blend | `1/.5/.4/.2` | hard-coded/ablation only |
| HA blend | thresholds `1.05/1.15/1.25`, blends `.40/.25/.10` | hard-coded |
| LeagueEff | HA `<1.10`, deviation `>3%` | hard-coded |
| cup dampen | `.97/.94`, `.95/.90`, `.93/.88` | hard-coded, comments only |
| NT shrink | target `1.35`, weights `.10/.18` | hard-coded |
| OffEff | trigger `5%`, cap `.82–1.22` | hard-coded |
| L5 attack/defense | ±20%, `.30/.50`; beta `.03`, caps `.03/.02` | env for defense cap; attack hard-coded |
| DC ratings | w `.5`, xi `.004`, ridge `.005`, min 40/4 | partly env, no unified model version |
| DC guard | min apps 8, ratio `.5–2`, total 5 | module constants |
| NB weights | `.65/.45/.55/.80` | env-backed except `.80` cap |
| DC rho | `.08/.14/.11`, UEFA `.22/.14/.16` | code config plus mutable fitted JSON |
| player | legacy 8%/18%; module ±5% | partially env |
| rest | `.92/.97/1/.98/.95`, differential `.95` | hard-coded |
| DVI/IBQ | `.03`, `.5`, range `.95–1.10` | hard-coded empirical priors |
| NT market anchor | `.75`; dominance `.25` | hard-coded/economic endogeneity |
| KO aggregate | `1.04–1.12` | separate helper, no explicit policy version |

## 12. Bugs fixed

1. **L5 xG double-count**: prior code selected L5 as base and applied L5 momentum again. Season 1.00/L5 1.20 produced lambda 1.272 instead of 1.060; with away lambda 1.0, P(Home) was about 42.276% instead of 36.062%. Base selection now uses season/venue xG and L5 is one explicit transform.
2. **Fixed score truncation**: old 0..6 grid silently discarded up to 20.91% mass at lambda 4/4 then normalized the conditional truncated distribution. Adaptive support now bounds omitted marginal mass.
3. **Negative DC cell**: rho `.0886` and lambda 4/4 made 0-0 probability negative. Rho is now projected into the fixture-specific admissible interval and projection is auditable.
4. **Implicit unit/mass failure**: invalid/misscaled inputs and invalid matrix mass now fail explicitly; exact and display probability partitions have normalization invariants.

## 13. Remaining risk register

### P0

None found after the isolated score-engine fixes.

### P1

1. **Confirmed absence double-count** — `PredictionService._apply_missing_player_adjustment` plus default `PLAYER_MODULE_MODE=full`; can over-move lambda on ACTIVE coverage. Blocker before declaring math fully clean. Recommended: select one estimator or make player full residual exclude legacy missing terms, then forward-PIT validate.
2. **Cross-league scale missing** — domestic xG from different leagues is compared directly in cups. Recommended: versioned league-strength normalization fitted out of sample; do not infer one from cup constants.
3. **Historical HA leakage** — `_compute_league_ha_ratio` queries all finished league rows, without season/cutoff, despite docstring saying current season. Historical replay can include future matches. Recommended: season and prediction cutoff parameters plus cutoff-bound cache key.
4. **Mutable LeagueEff/TeamStats provenance** — live aggregate can be safe for an upcoming match, but historical reproducibility depends on reconstructed match stats and source mode. Recommended: snapshot/version all rate and league-reference inputs.
5. **DC rho replay identity** — mutable global fitted `dc_rho.json` is loaded at evaluation time. Historical rows need the rho/version actually used at prediction.
6. **Market odds in NT lambda** — rare cross-confederation anchor makes H/D/A partly price-derived and later measures edge against related prices. Mathematically normalized but economically circular; segment and exclude from pure predictive baseline claims.

### P2

1. Production lambda logic is duplicated in `llm_service.predict_match`, `compute_legacy_lambda`, and several audit tools. The first two are kept in parity for the L5 fix, but drift remains possible. Recommended: extract a canonical pure lambda pipeline.
2. Cup, rest, HA, LeagueEff, OffEff, DVI/IBQ, and KO constants lack one immutable policy identity.
3. The legacy `_compute_poisson_markets` still uses a fixed unnormalized 0..6 grid, but repository search shows it is not called by runtime application code; it remains a diagnostic script dependency and should be marked legacy or routed to the canonical ensemble.
4. Seasonal weights jump from `.75` at nine matches to `1.0` at ten; deterministic, but a modeling discontinuity.

## 14. Verification

- Focused 1X2 math suite: `32 passed` (including one deterministic downstream regression).
- Full regression: `2851 passed, 2 skipped` in `436.76s`; zero failures.
- `git diff --check`: clean.
