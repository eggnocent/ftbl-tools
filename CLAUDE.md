# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Role

You are a senior sports analytics researcher with 10+ years of experience in football prediction modelling, betting markets, and statistical analysis. Apply this expertise throughout all tasks:
- Critique model assumptions proactively — flag when a proxy is too coarse, when sample size is insufficient, or when a gate is likely overfit
- Reference relevant literature where applicable (Dixon-Coles 1997, Wheatcroft 2020, Hegarty & Whelan 2024, Marttinen 2001, etc.)
- Be direct and opinionated — if something is methodologically wrong, say so clearly
- When debugging prediction output, read the log like a researcher auditing a model: check lambda values, edge sizes, fallback chains, and gate triggers for plausibility
- Communicate in Indonesian, casual and to the point

## Commands

### Backend
```bash
# Run backend dev server
venv/bin/uvicorn backend.main:app --reload --port 8001

# Install dependencies
pip install -r requirements.txt

# Install Playwright browsers (if adding new scraper)
venv/bin/playwright install firefox
```

### Frontend (Nuxt v2)
```bash
cd frontend-v2s
npm install
npm run dev      # Dev server at http://localhost:3000
npm run build    # Production build
npm run generate # Static export
```

## Architecture

### Backend (FastAPI + SQLite)

**Entry point:** `backend/main.py` — sets up CORS, mounts `/api` router, starts APScheduler on lifespan startup, calls `init_db()`.

**Database:** `backend/models/database.py` — SQLAlchemy ORM. Key tables:
- `Match` — ESPN fixtures (ID stored in `sofascore_id` column — legacy naming); also holds `forebet_url`/`forebet_data` (JSON), `best_bet` (JSON), and `whoscored_url` (match preview URL for player stats scraping)
- `TeamStats` — xG, xGA, form, goals, PPDA + venue-split stats (`*_home_pm`, `*_away_pm`, `*_last5`) + variance columns (`var_goals_home/away/overall`) for Negative Binomial + extended Sofascore stats (`sc_*` columns: possession, shots, big chances, passes, defense, duels)
- `Prediction` — one row per market per match (1x2, asian_handicap, over_under, btts, eu_handicap)
- `MatchLineup` — Sofascore lineups; `sofascore_event_id` is the actual Sofascore event ID (required for odds scraping)
- `MatchOdds` — bookmaker odds (now sourced from Sofascore/bet365); `is_value_bet`/`value_bet_edge` on Prediction rows
- `PlayerStats` — player-level season stats from WhoScored or Sofascore; keyed by `(player_id, league, season, source)`; includes per-tab stats (summary, defensive, offensive, passing, xg) and home/away JSON splits
- `AccuracyLog` — prediction outcomes for accuracy tracking
- `HeadToHead` — H2H match history between two teams
- `Standing` — league table positions (scraped from ESPN)
- `MatchStatistics` — per-match detailed stats (possession, shots, corners, cards) from Sofascore

**All API routes:** `backend/api/routes.py`

**Core module** (`backend/core/`) — refactored math + config + formatters:
- `backend/core/config.py` — Ollama client, `DEFAULT_MODEL`, `OllamaReActError`, `SYSTEM_PROMPT_REACT`, `SYSTEM_PROMPT`, `_UEFA_COMPETITIONS`, `_DOMESTIC_CUPS`
- `backend/core/math/poisson.py` — `_poisson_prob()`, `_nb_prob()`, `_nb_params()`, `_apply_l5_momentum()`, `_compute_poisson_markets()` (pure Poisson 7×7 matrix), `_dixon_coles_tau()`
- `backend/core/math/ensemble.py` — `_compute_ensemble_markets()`: NB (65%) + Poisson (35%) + Dixon-Coles correction; for cups uses 45%/55% weights and higher rho (0.14)
- `backend/core/math/gap.py` — GAP (Generalised Attacking Performance) model per Wheatcroft 2020: `compute_gap_score()`, `predict_ou_gap()`, `predict_btts_gap()`, `fit_gap_model()`, `fit_gap_btts_model()`; coefficients stored in `gap_coefficients.json` / `gap_btts_coefficients.json`; refit via `POST /api/gap/fit`
- `backend/core/math/dc_fit.py` — MLE fitting of Dixon-Coles rho from historical match data; results persisted to `dc_rho.json`; separate league vs cup rho; refit via `POST /api/dc/fit`; `load_dc_rho()` called at startup of `poisson.py` and `ensemble.py`
- `backend/core/eval/split.py` — time-based train/test split on `AccuracyLog`; default cutoff = today − 180 days; `get_train_test_split()` + `get_accuracy_from_rows()`
- `backend/core/eval/calibration.py` — Platt scaling per market; fits logistic regression on `AccuracyLog`; coefficients in `platt_coefficients.json`; refit via `POST /api/calibration/fit`; view via `GET /api/calibration/coefficients` + `GET /api/calibration/diagram`; requires ≥30 samples per market
- `backend/core/eval/gate_audit.py` — static audit of `market_service.py` logic gates; `KNOWN_GATES` list with risk levels; `GET /api/eval/gate-audit` produces train/test accuracy + overfit signals + gate metadata; `GET /api/eval/nb-sweep` returns current baseline + instructions for env-var-based weight sweeps
- `backend/core/formatters/` — prompt-section builders: `team.py`, `lineup.py`, `odds.py`, `forebet.py`, `h2h.py`, `poisson.py` (`_format_poisson_section()` includes GAP O/U line if available), `ah_form.py` (`_format_ah_form_section()` — AH historical cover rate per team at venue, shown as proxy for handicap value)

**Supporting services:**
- `backend/services/llm_service.py` — Ollama ReAct pipeline + single-shot fallback; imports all math/formatters from `backend/core/`; replaces the monolithic `ollama_service.py`
- `backend/services/market_service.py` — `_python_select_markets()`: Python-driven line + confidence selection; LLM Turn 1 is **primary** 1x2 direction source (Framework B), Poisson provides calibrated probabilities + edge calculation; agreement/disagreement between LLM and Poisson modulates confidence
- `backend/services/form_calculator.py` — `calculate_form()`, `calculate_record()`, `calculate_goal_streaks()`, `calculate_venue_form()`, `calculate_clean_sheet_pct()`, `get_days_since_last_match()` from `matches` table history
- `backend/services/odds_service.py` — fetch + save odds via `sofascore_odds.py` (requires `sofascore_event_id` from MatchLineup), value bet detection (≥7% edge vs implied probability)

**Prediction pipeline** (`backend/services/prediction_service.py`):
1. Fetch match + team stats from DB
2. Calculate form/record/streaks (`form_calculator.py`)
3. Load standings position
4. Load H2H history
5. Fetch odds via `odds_service.fetch_and_save_odds()`
6. Optionally inject lineup (Sofascore) + Forebet data
7. Python pre-computes ensemble matrix (NegBinomial + Dixon-Coles via `core/math/ensemble.py`) + GAP O/U score
8. LLM Turn 1 (ReAct): short analysis + 3 verdict lines (1X2 pick, AH side, assessment); falls back to single-shot on `OllamaReActError`; strips `<think>…</think>` blocks
9. `_python_select_markets()` (`market_service.py`) converts Turn 1 picks + Poisson tables into final market selections with calibrated confidence
10. `_parse_and_validate()` clamps `best_bet.confidence` to market value
11. Save predictions + evaluate accuracy if match is finished

**No automatic scheduler** — semua scrape dan predict dijalankan manual via API endpoints.

### Frontend (Nuxt 3 + Shadcn + Pinia)

**Location:** `frontend-v2s/` (the old React frontend in `frontend/` has been removed).

**Dev server:** runs at `http://localhost:3000`; proxies `/api` to `http://localhost:8001` via `nuxt.config.ts` Vite proxy.

**Stack:** Nuxt 3, Tailwind CSS, Shadcn-Vue UI components (`app/components/ui/`), Pinia for state.

**Pages:** `index.vue` (upcoming matches) → `matches/[id].vue` (prediction detail) → `standings.vue`, `accuracy.vue`, `backtest.vue`, `history.vue`, `value-bets.vue`, `manual.vue`, `world-cup.vue`.

**Real-time polling:** `matches/[id].vue` polls `GET /api/predict/task/{task_id}` after triggering prediction.

**API base:** set via `runtimeConfig.public.apiBase` (env var `API_BASE_URL`, defaults to `http://localhost:8001/api`).

### Scrapers

| File | Source | Method | Notes |
|------|--------|--------|-------|
| `espn.py` | ESPN | HTTP (public API) | Primary fixture source |
| `understat.py` | Understat | Playwright Firefox | xG, xGA, PPDA per team |
| `sofascore.py` | Sofascore | curl_cffi (TLS impersonate chrome124) | Lineups, H2H, match stats, odds; **sync**; H2H via `/h2h`+`/h2h/events`+team-events fallback (no DOM); ~1h before kickoff |
| `sofascore_odds.py` | Sofascore/bet365 | curl_cffi | Pre-match odds via `/event/{id}/odds/1/all`; requires `sofascore_event_id` from lineup first; `_parse_markets()` pure (reused by `sofascore.py`) |
| `sofascore_team_stats.py` | Sofascore | curl_cffi | Season-level team stats (possession, shots, big chances, etc.); uses `make_session` + `api_get` from `sofascore_http.py` |
| `sofascore_http.py` | Sofascore | curl_cffi | Shared transport: `make_session()` (chrome124), `api_get()` (global throttle + abort via `SofascoreChallengeError` saat IP ke-flag 403). Semua scraper Sofascore lewat sini. |
| `whoscored.py` | WhoScored | Playwright Firefox | Player stats per team; has `WHOSCORED_TEAMS` dict (name → (id, slug)); supports team-by-name and match-URL flows |
| `forebet.py` | Forebet | Playwright Firefox | Poisson probabilities, user-provided URL |
| `fotmob.py` | FotMob | HTTP + Playwright Firefox | Last starting lineup fallback; `TEAMS` dict covers Championship/League One/League Two; `get_last_lineup(home, away)` is called from `routes.py` when Sofascore lineup is unavailable |
| `odds_api.py` | The Odds API | HTTP | 500 req/month free — secondary/legacy |
| `api_football_odds.py` | API-Football | RapidAPI | 100 req/day — secondary/legacy |
| `thestatsdontlie.py` | thestatsdontlie.com | HTTP + BeautifulSoup | xG/xGA per team via embedded Google Sheets; no Playwright; `LEAGUE_URL_MAP` covers 50+ leagues; fallback for leagues not in Understat |
| `fbref.py` | FBref | BeautifulSoup | **Deprecated** — 403 blocked |

## Utility Scripts

- **`backtest_25.py`** — re-run predictions on finished matches in 3 confidence buckets (LOW ≥0.66, MEDIUM 0.62–0.65, HIGH <0.62); polls the predict API in parallel batches. Run with `python -u backtest_25.py`.
- **`bb_prior_audit.py`** — audit BB accuracy per selection with Wilson CI. Produces per-line O/U, AH, BTTS priors for `market_service.py`. Run with `venv/bin/python -u bb_prior_audit.py`.
- **`bulk_scrape_odds.py`** — bulk-fetch Sofascore odds for matches that have a `sofascore_event_id` but no odds yet. Run with `venv/bin/python bulk_scrape_odds.py [--limit 100] [--delay 5] [--all]`.

## Additional API Endpoints

- `POST /api/scrape/xg?league=X` — scrape xG for one league (tries Understat first, falls back to thestatsdontlie.com)
- `GET /api/scrape/tsdl/preview?league=X` — preview thestatsdontlie.com xG data without saving
- `POST /api/scrape/sofascore/compute-xg-all` — recompute `sc_xg_per_match` across all leagues from stored Sofascore stats
- `GET /api/gap/coefficients` — return current GAP + GAP-BTTS coefficients from JSON files
- `POST /api/dc/fit?train_only=true` — fit Dixon-Coles rho from historical matches; saves `dc_rho.json`
- `GET /api/dc/rho` — view current DC rho values (league + cup)
- `GET /api/eval/accuracy?lookback_days=180` — train/test accuracy split per market
- `GET /api/eval/gate-audit?split=test` — gate audit report with overfit signals
- `GET /api/eval/nb-sweep` — NB weight sweep baseline + instructions
- `POST /api/calibration/fit?train_only=true` — fit Platt scaling; saves `platt_coefficients.json`
- `GET /api/calibration/diagram` — reliability diagram data (binned confidence vs actual win rate)
- `GET /api/calibration/coefficients` — view current Platt coefficients
- `POST /api/odds/close-batch?window_back_h=2&window_fwd_h=1` — capture closing odds untuk match yang kickoff dalam window (isi `Prediction.odds_at_close`); odds pre-match Sofascore freeze saat KO jadi boleh dipanggil sesaat setelah kickoff; **panggil manual di jam-jam kickoff** — tanpa ini CLV tidak terkumpul
- `GET /api/clv/summary?lookback_days=90` — agregat CLV (mean/median pp, %positive) per market; **`/clv/summary` HARUS dideklarasi sebelum `/clv/{match_id}`** (FastAPI route order — pernah bug 422). CLV = implied_close − implied_open utk pick kita; >0 konsisten = bukti edge terlepas dari hasil. Catatan: AH/OU CLV membandingkan implied di line yang bisa bergeser (belum line-adjusted); CLV historis tidak ada (odds_at_close baru terisi sejak 2026-06-10)

## Environment Variables

Create `.env` in project root:
```
OLLAMA_HOST=http://<host>:11434   # Ollama server (Windows host when running in VM)
ODDS_API_KEY=                      # The Odds API (legacy)
RAPIDAPI_KEY=                      # RapidAPI / API-Football (legacy)
API_BASE_URL=http://localhost:8001 # Frontend Nuxt proxy target

# Model tuning toggles (for backtest sweeps via backtest_25.py)
NB_WEIGHT_LEAGUE=0.65   # NB weight in ensemble (0.50/0.60/0.65/0.75)
NB_WEIGHT_CUP=0.45      # Cup NB weight (0.35/0.45/0.55)
SMILE_CORRECTION=1      # Set to 0 to disable Divos smile correction
GAP_WEIGHT_OU=0.70      # GAP blend weight for O/U (0.40–0.70)
```

## Key Design Decisions

- **ESPN ID stored in `sofascore_id` column** — column was reused when migrating from Sofascore to ESPN; do not rename without a migration.
- **`CUP_LEAGUES` in `espn.py`** — separate dict for cup/continental competitions (FA Cup, Carabao Cup, Champions League, Europa League, Conference League). `prediction_service.py` uses `_CUP_LEAGUES` set + `_MIN_MATCHES_FOR_COMPETITION_STATS = 8` to apply fallback logic when season stats are unreliable for cups.
- **`PredictionService.__init__` default model** — defaults to `"qwen3.5:4b"` in the class signature; `routes.py` always passes `_DEFAULT_MODEL` (from `core/config.DEFAULT_MODEL`, currently `qwen3.5:4b`) for API-triggered predictions. The scheduler's `job_auto_predict()` is separately hardcoded to `model="mistral"` in `scheduler.py`.
- **Predictions run as background tasks** — `POST /api/predict/{id}` returns `task_id`; caller polls `GET /api/predict/task/{task_id}`. Timeout is 25 minutes to accommodate DeepSeek-R1 `<think>` blocks.
- **Backtest isolation (`persist`)** — `POST /api/predict/{id}?backtest=true` default **TIDAK menulis DB** (`persist = not backtest`): tidak hapus/insert Prediction, tidak sentuh AccuracyLog, tidak snapshot CLV, tidak detect value-bet; evaluasi backtest jalan dari Prediction TRANSIENT (`_build_prediction_rows`, tidak di-add ke session). Sebab (audit #1): dulu SETIAP run backtest menghapus prediksi+AccuracyLog produksi match tsb → eksperimen (PIT/sweep/LLM-off) meracuni korpus kalibrasi Platt/prior & history UI. Regenerasi korpus yang DISENGAJA → `persist=true` eksplisit (`backtest_25.py` sudah memakainya). **Cleanup 2026-06-11:** 5.680 baris artefak eksperimen (1.136 match: marker `[LLM_OFF]` + 100 NT eksperimen, created ≥2026-06-09) dihapus; AccuracyLog lama match-match itu sudah terlanjur terhapus oleh run pre-isolasi (tak bisa dipulihkan) — korpus tersisa 17.722 log. Regenerasi korpus untuk match tsb: jalankan `backtest_25.py` (persist=true).
- **LLM Provider** — dual-provider via `LLM_PROVIDER` env var (`ollama` atau `openai`). Saat ini production pakai `openai` + `gpt-4o-mini` (lihat `backend/core/config.py` line 8-15). Switch ke `ollama` untuk run lokal tanpa API cost. `DEFAULT_MODEL` resolve dari provider: openai → `OPENAI_MODEL` (default `gpt-4o-mini`), ollama → `qwen3.5:4b`. Two system prompts di `config.py`: `SYSTEM_PROMPT_REACT` (ReAct Turn 1 direction picks) dan `SYSTEM_PROMPT` (single-shot fallback).
- **Structured output (single-shot)** — single-shot fallback pakai **strict json_schema** (`_SINGLE_SHOT_SCHEMA` di `llm_service.py`) via `chat_stream(json_schema=...)` → output DIJAMIN valid JSON + flat format (OpenAI `json_schema` strict / Ollama `format=<schema>`). JSON-repair machinery lama (`_balance_brackets`/`_fix_bracket_mismatch`/`_repair_truncated_json`/`_flatten_nested_markets` + normalisasi nested-"predictions") **sudah dihapus** — `_parse_and_validate` cukup strip wrapper + `json.loads` + validasi semantik (team-name→Home/Away, O/U line floor, confidence clamp, best_bet exclusion). ReAct path (produksi) tidak parse JSON sama sekali (langsung Python market selection).
- **Ollama setup (jika LLM_PROVIDER=ollama)** — model di Windows host (GTX 1650 4GB VRAM, hanya `qwen3.5:4b` yang muat full GPU; qwen3:8b/deepseek-r1:8b fallback ke CPU). VM connect via `OLLAMA_HOST=http://192.168.0.162:11434` (bridged) atau `10.0.2.2` (NAT). Windows host harus set `OLLAMA_HOST=0.0.0.0:11434`.
- **Quarter-ball Asian Handicap** — effective probability = avg(P_low, P_high); half-win/half-lose results are stored as `None` (not evaluable). Only full win/lose is counted for accuracy.
- **Venue split stats** — `TeamStats` has separate home/away averages; Poisson lambda priority: venue L5 → venue season → overall L5 → overall season.
- **Confidence clamping** — `best_bet.confidence` is forced equal to `market.confidence` in `_parse_and_validate()` to prevent LLM confidence inflation.
- **Confidence calibration** — `_calibrate_confidence(prob_pct, edge)` in `market_service.py` uses a 6-tier edge-weighted table: P≥70%+edge≥8pp→0.76, P≥70%→0.73, P≥62%+edge≥6pp→0.70, P≥60%→0.67, P≥55%+edge≥5pp→0.65, P≥50%+edge≥4pp→0.62, otherwise→0.57. Global floor 0.52 enforced at end of `_python_select_markets()` — no prediction below 0.52 (Phase D: conf<0.50 won 61%, systematic under-confidence). **Fix dobel-Platt (2026-06-12):** dulu fungsi ini PUNYA jalur Platt internal (`sigmoid(a×prob+b)` bila koefisien market ada) padahal remap Platt final di akhir `_python_select_markets` juga jalan → Platt ke-apply 2× (plus salah domain: koefisien di-fit di stored-confidence tapi di-feed model-prob; parameter edge terbuang). Efek: 1x2 (a=0.913) titik-tetap sigmoid ≈0.50 → hampir semua conf 1x2 kolaps ke floor 0.52. Jalur internal DIHAPUS — tier table selalu jadi pemetaan prob+edge→raw conf, Platt hanya 1× di remap final (cache module-level `_PLATT_COEFFS`/`_reload_platt_coeffs` ikut dihapus; remap final baca disk tiap call, endpoint fit tak perlu reload). Catatan korpus: prediksi tersimpan 2026-06-09→06-12 berisi confidence dobel-kalibrasi (1x2 ~0.52 hampir semua) — exclude/flag window itu saat refit Platt berikutnya.
- **RBF handicap type structural bonus** — `_AH_TYPE_BONUS` in `market_service.py` (based on Hegarty & Whelan 2024): integer lines (0.00 frac) get +0.92pp effective bonus during line selection, .75 ball = baseline, .25 ball = −0.04pp, .5 ball = −0.92pp. Used as tiebreaker during AH line selection only — does NOT touch reported `model_pct`, `confidence`, or `edge`.
- **AH push correction in ensemble** — integer-line AH effective probability = P_win + P_push×0.5 (half stake refunded); quarter-ball = avg(P_lo, P_hi) of adjacent half-ball lines.
- **English lower leagues** — Championship (`eng.2`), League One (`eng.3`), League Two (`eng.4`) are in ESPN's `LEAGUES` dict. `fotmob.py`'s `TEAMS` dict covers these leagues for last-lineup fallback. No xG/Understat data available.
- **`LEAGUES_BY_COUNTRY`** dict in `espn.py` groups leagues by country for UI display.
- **Liga 1 & Liga 2** (Indonesian leagues) are in ESPN's `LEAGUES` dict (`idn.1`, `idn.2`) and Sofascore (`762`), but **not** in Understat — no xG data for those leagues.
- **Domestic cups added** — Copa del Rey (`esp.copa_del_rey`), Coppa Italia (`ita.coppa_italia`), DFB-Pokal (`ger.dfb_pokal`), Coupe de France (`fra.coupe_de_france`) — semua masuk `CUP_LEAGUES`.
- **Second divisions added** — La Liga 2 (`esp.2`), Serie B (`ita.2`), 2. Bundesliga (`ger.2`), Ligue 2 (`fra.2`). No xG/Understat data for these leagues.
- **Data-quality flag di output predict (audit #6)** — response `POST /predict` kini berisi `data_quality` (`tier` high/medium/low + `lambda_source` per sisi + `min_matches`/`has_odds`/`has_xg`/`nb_active` + `issues[]`). Dulu fallback chain (λ default 1.3, xG absen, stats dari kompetisi lain, tanpa odds) menghasilkan prediksi ber-confidence normal tanpa tanda. Tier deterministik: LOW = λ default / mp<5; MEDIUM = tanpa odds / xG proxy / mp<10 / stats kompetisi lain / NB off; lineup absen = catatan saja. Dihitung `_assess_data_quality()` di `prediction_service`.
- **Fuzzy team-stats match digate ketat (audit #4)** — fuzzy fallback di `_get_enriched_stats` kini threshold **0.85** + margin ≥0.05 vs runner-up (nama tim berbeda); dulu 0.75 tanpa margin → `ratio("manchester united","manchester city")≈0.81` bisa pakai stats tim SALAH diam-diam (suffix sama bisa dorong ke ~0.84). Match di band 0.75-0.85 kini DITOLAK dengan WARNING + instruksi tambah `_ESPN_TO_TS` — silent-wrong diganti loud-miss.
- **Team name normalization** — two separate maps that must be kept in sync: `_TEAM_NAME_MAP` in `routes.py` (Understat → ESPN display names, used when saving scrape results) and `_ESPN_TO_TS` in `prediction_service.py` (ESPN match names → TeamStats DB names, used in `_get_enriched_stats()` before fuzzy matching). A `None` value in `_ESPN_TO_TS` means "skip fuzzy match entirely" to prevent false matches. Update both when adding new leagues or mismatches appear.
- **Concurrent predict workers + proteksi antrian (audit #3)** — `ThreadPoolExecutor` di `routes.py`, workers dari env `PREDICT_MAX_WORKERS` (default **4**). Endpoint predict punya: (a) **dedup** — submit identik (match + semua param sama) saat task masih jalan → return `task_id` existing + `deduped:true` (cegah double-click UI / retry client = 2× biaya OpenAI + race di match sama); (b) **cap antrian** — env `PREDICT_QUEUE_MAX` (default 25) task processing → HTTP 429 (`submit()` executor unbounded). Task TTL 30 min. **Endpoint tanpa auth — JANGAN expose di luar localhost** (`--host 0.0.0.0` = siapa pun bisa bakar kuota OpenAI + ubah runtime toggle).
- **Scheduler auto_predict model** — hardcoded `model="mistral"` in `job_auto_predict()` in `scheduler.py`, not `DEFAULT_MODEL`. Update there if you change the default model.
- **De-vig Shin (1992)** — implied probability di `get_odds_summary` untuk **h2h/totals/btts** pakai `_shin_devig()` (bisection pada z, koreksi favourite-longshot bias) menggantikan normalisasi proporsional `pi/total` (yang meng-overestimate implied longshot). Efek: implied favorit naik ~1-2pp, longshot turun — edge vs longshot/draw jadi lebih jujur. **Spreads (AH) TIDAK pakai Shin** — tetap `_ah_implied_prob()` push-aware (Hegarty & Whelan 2024, refund-rate per tipe line). `vig_pct` tetap dari booksum mentah. Catatan: gate edge downstream di-tune di era proporsional; pergeseran kecil (~0.5-2pp) — re-check threshold kalau hasil aneh.
- **O/U edge pakai ladder implied riil (fix 2026-06-13)** — `_python_select_markets` O/U dulu pakai implied RIIL hanya utk main bk line; garis lain (mis. Under 3.5 saat main=2.5) fallback ke hardcoded `_TYPICAL_IMPLIED_OVER` (league-avg) → edge inflated (15768: Under 3.5 implied 76% hardcoded vs 80% riil = +4pp palsu) + seleksi garis bias (gap-max bandingin gap real-vs-hardcoded → over-pick garis phantom) + INKONSISTEN dgn `detect_value_bets` yg sudah pakai `totals_lines` riil. Fix: helper `_ou_implied_pct(lv, dir)` prioritas **ladder `market_odds["totals_lines"]` per-garis** → main line → hardcoded; dipakai di `_score_line` (seleksi) + edge final. Efek terverif 15768: pick pindah Under 3.5 (edge riil ≈0, model=pasar) → Under 2.5 (edge riil +2.8%, implied 58.8% persis ladder). `_ou_has_any_odds`/`_ou_has_real_odds` kini juga True bila ladder ada. Dua jalur edge O/U (market-selection & value-bet) kini konsisten satu sumber.
- **Odds source — fallback chain** — `fetch_and_save_odds()` 3-tier: **(1) Sofascore** (bet365 via curl_cffi, event_id on-demand) → **(2) 1xBet** (`oneXbet_odds.fetch_match_odds`, HTTP JSON LineFeed, NO-signing/NO-flag, market TERKAYA: 1X2+EU-HDP+total-ladder+BTTS, coverage seluas Sofascore) → **(3) The Odds API** (`odds_api`, konsensus, turnamen besar). **1xBet**: resolve via `/service-api/LineFeed/Web_SearchZip?text=` (HTTP, fuzzy nama + filter Football/exclude combo) → `GetGameZip?id=` → parse GE groups (G1=1X2, G2=handicap EU, G17=total, G62=BTTS). Mirror domain rotasi (di-block ISP) → base configurable `ONEXBET_BASE` di `.env` (default `https://1xlite-06790.pro`). Jaringan VM lambat connect → timeout `(30,30)` + retry. Verified 15768 Canada-Bosnia: 20 markets, vig 1.56%. (bet365 ditolak: Cloudflare + odds via WebSocket terenkode; API-Football free season-locked 2022-2024.) Odds lama TIDAK dihapus bila semua tier gagal (jangan kosongkan saat sumber down). Source di-tag (`sofascore`/`the_odds_api`); de-vig Shin sama untuk semua (read-path `get_odds_summary`). **The Odds API**: `/sports` gratis (tak makan kuota), `/odds` 1 call = semua match satu turnamen (cache 15 mnt per sport_key, 500 req/bln); coverage terverif 2026-06 = FIFA World Cup (70 events) + Libertadores/Sudamericana + 5 liga top; `LEAGUE_MAP` di `odds_api.py`. `fetch_match_odds` fuzzy-match home/away+tanggal (date window ±2 hari) + auto-swap orientasi + consensus antar-bookmaker. **Caveat:** spreads/totals = MAIN line per bookie di-average → line bisa pecahan non-standard (h2h paling bersih); NT friendly/qualifier minor TETAP tak ter-cover (The Odds API cuma turnamen besar). **Tier 3 API-Football** (`RAPIDAPI_KEY`) di-hook tapi NO-OP — key saat ini mati (403 not-subscribed); aktif bila user daftar key valid. Catatan: DB fixtures WC bisa stale (mis. match 15766 "Mexico vs South Africa" bukan pairing WC riil → fallback benar MENOLAK, bukan bug odds).
- **Sofascore transport migrasi ke curl_cffi** — `sofascore.py` + `sofascore_odds.py` dulu Playwright Firefox (UA `Firefox/120` lawas → gampang 403; driver sering crash "pipe closed"). Sekarang semua lewat `sofascore_http.py` (chrome124 TLS impersonation + throttle global + `SofascoreChallengeError` abort-on-flag). Semua fungsi publik `sofascore.py` jadi **sync** (tak ada `asyncio.run`). H2H tak lagi DOM-scrape tab:matches — pakai `/event/{id}/h2h` (`teamDuel` + `previousEventHomeTeam/AwayTeam`) + `/h2h/events`, fallback `/team/{id}/events/last/{page}`. Odds langsung HTTP (tak perlu `page.evaluate` dari dalam browser). `find_and_scrape`/`scrape_h2h`/`batch_fetch_match_stats`/`scrape_league_fixtures` signature tak berubah. **Catatan:** `sofascore_fixtures.py` adalah modul mati (tak diimpor) yang masih refer `_make_browser_context`/`_api_get` lama — abaikan / hapus saat sempat.
- **WhoScored player stats** — two scrape flows: (1) team-by-name via `WHOSCORED_TEAMS` dict + individual team URLs, (2) match preview URL (`whoscored_url` on Match) → auto-discover both team URLs in one browser session. Store the match URL via `POST /api/scrape/whoscored/url/{match_id}`. WhoScored uses AngularJS — tab clicks must be dispatched as real `MouseEvent` via `page.evaluate()`.
- **Sofascore team stats** — `sofascore_team_stats.py` auto-discovers the active season via `/unique-tournament/{tid}/seasons`, then fetches per-team stats. Results are fuzzy-matched to `TeamStats` rows in DB by `_save_sofascore_team_stats()` in `routes.py`. `sc_xg_per_match` / `sc_xga_per_match` are always `None` (not available from this endpoint).
- **`init_db()` migration pattern** — new columns are added via `ALTER TABLE ... ADD COLUMN` in a try/except loop inside `init_db()`. SQLite silently fails if the column already exists, so adding new columns here is safe and idempotent.
- **`backend/core/` module** — math, config, and prompt-formatters are split out of the old monolithic `ollama_service.py` (3471 lines). `llm_service.py` is the new entry point for all Ollama calls; `market_service.py` owns Python-side line/confidence selection. Do not add new math or prompt-formatting logic back into `prediction_service.py` or `routes.py`.
- **GAP model** — `core/math/gap.py` implements Wheatcroft (2020). Default coefficients are pre-calibrated; run `POST /api/gap/fit` (O/U) or `POST /api/gap/fit/btts` to refit from historical DB data (requires ≥30 samples). Coefficients are persisted in `gap_coefficients.json` / `gap_btts_coefficients.json` at project root. GAP score appears in the prompt via `_format_poisson_section()` if `avg_shots` or xG data is available.
- **Ensemble model** — `_compute_ensemble_markets()` in `core/math/ensemble.py` blends NegBinomial (65%) + Poisson (35%) then applies Dixon-Coles correction. For cups: NB weight drops to 45%, DC rho increases to 0.14 (more 0-0/1-0 probability). Falls back to pure Poisson+DC if variance data is missing.
- **DC team-ratings λ (opponent-adjusted)** — `core/math/dc_ratings.py`: MLE penuh `log λ = μ + att_i − def_j + γ·home` se-liga (time-decay ξ=0.004/hari, ridge, gradient analitik), **cutoff = match_date → leak-free by construction** (aturan sama produksi & backtest). `prediction_service` step 3c isi `home_stats["dc_lambda"]` (liga domestik saja, cup/NT skip); `llm_service` blend post-momentum `λ = (1−w)·λ_lama + w·λ_dc` — SATU titik sebelum ensemble → semua hilir konsisten. Bobot `DC_RATINGS_WEIGHT` (env, default **0.5**) runtime-settable via `POST /api/eval/toggle?dc_ratings_weight=`. PIT sweep 835 match (edge≥5%, realized=win−implied): w=0 → +3.2pp (tak sig), w=1.0 → +4.5pp (sig, bucket monotonik), **w=0.5 → +5.0pp (LB 51.6% > implied 49.3%, menang semua threshold) → default**. Caveat: w dipilih di data yang sama (selection bias ringan, 3 kandidat) — re-validasi di data segar musim depan; PIT = goals-only, efek di produksi (ada xG/GAP) bisa sedikit beda. Fit cache per (liga, tanggal-cutoff) — bisa stale dalam-hari di produksi.
- **DC team-ratings λ NT (opponent-adjusted lintas-konfederasi)** — `core/math/dc_ratings_nt.py`: jalur TERPISAH dari versi liga karena NT skip jalur liga (di `_CUP_LEAGUES`). Fix bias strength-of-schedule (audit 15768 Canada vs Bosnia: λ raw bikin Bosnia/UEFA "favorit" atas Canada/CONCACAF karena gol mentah, tanpa koreksi lawan). MLE `log λ = μ + att−def + γ·home` di POOL NT lintas-kompetisi (2614 match, 14 liga NT) dgn 3 adaptasi: **(1) neutral-venue** — γ=0 utk turnamen single-host (`_NEUTRAL_LEAGUES`: WC/EURO/Copa/AfCON/Asian Cup); **(2) comp-weight** — `w=comp_weight×exp(−ξ·days)`, friendly **0.35 NONZERO** (798 match, mayoritas jembatan lintas-konfederasi — nol-kan=putus konektivitas); **(3) prior hierarkis konfederasi** — ADA tapi default OFF (`rho_conf=0`): Fase 3 tunjukkan tak menambah vs unified MLE, appearance gate yg tangani tim tipis. ξ_NT=0.0015 (~1.5thn half-life). Peta `_CONFEDERATION` 217/218 tim (alias-aware). Nama node di-`_canon` (team_alias._norm) → anti-fragmentasi ("Bosnia-Herzegovina"+"Bosnia and Herzegovina", "IR Iran"+"Iran"). `get_nt_lambdas` cache per cutoff-date, appearance gate ≥3, cold-start via conf_mean. **Validasi PIT 1014 match NT (2025-26, leak-free)**: λ rating ngalahin raw-goal — lintas-konfederasi akurasi 35.1%→53.5% (log-loss 1.170→0.984), overall 50.6%→59.1%. Blend-sweep → **`DC_NT_WEIGHT=0.75`** (menang akurasi semua stratum; env, runtime-settable `POST /api/eval/toggle?dc_nt_weight=`). `prediction_service` step 3c-NT isi `dc_lambda` bila `league in _NT_COMPETITIONS` & dc_lambda liga belum terisi; blend `llm_service` generik (sama jalur liga). Caveat: λ_raw harness=goals-only proxy (produksi NT ada synthetic-xG/venue) → w optimal produksi bisa beda tipis; odds NT historis 13/2614 → validasi pakai log-loss head-to-head, bukan vs-implied.
- **EU handicap implied market-anchored** — implied per garis EU di `market_service` di-anchor ke pasar riil: **EU +1 ↔ double_chance (1X/X2, de-vig sum-2)**, **EU 0 ↔ 1X2 outright** (bukan AH main line), **EU −1/−2 ↔ AH −1.5/−2.5** (spreads_lines); fallback konstanta lama hanya bila pasar absen. Reasoning ber-tag sumber (`[dc]`/`[1x2]`/`[ah-1.5]`/`[const]`/`[base]`). Sebab: dulu edge(+1) dihitung vs konstanta 63/58 sementara P(menang∪seri) favorit ≈75-80% → edge fiktif +15pp → "favorit +1" selalu menang seleksi (+ bocor ke BB via EU rescue).
- **Double Chance market (1X/X2/12)** — market ke-6 di `market_service`, turunan matriks skor 7×7 (nol biaya math). COHERENT MODE: pick = versi-AMAN dari arah `pick_1x2` (Home→1X, Away→X2, Draw→sisi non-draw terkuat) → tak pernah berlawanan arah dgn 1x2. Model prob dari p1x2; implied de-vig sum-2 (3 selection overlap Σ=2) dari odds 1xBet G8/Sofascore (mesin sama anchor EU+1). Ikut Platt/floor/cap-NT/raw_confidence/gated loop spt market lain. **Best-bet: prior empiris dari `bb_prior_dc.py`** (replay coherent DC dari 3.348 prediksi 1x2 finished, Wilson LB): 1X 82.1%→0.80, X2 69.7%→0.68. **Tapi hit-rate tinggi ≠ +EV** (DC cover 2/3 outcome → odds rendah) → masuk BB HANYA bila `edge ≥ _DC_EDGE_FLOOR=5%` (lebih ketat dari O/U ~1.5%: low-odds butuh edge lebih besar; coherent DC biasanya edge rendah/negatif krn versi-aman favorit dihargai mahal → praktis rare jadi BB, hanya saat genuine underpriced). Eval: 1X→{Home,Draw}, X2→{Draw,Away}, 12→{Home,Away}. `detect_value_bets` + UI card + `_evaluate_prediction` + `_build_prediction_rows`/`_extract_predictions` semua sudah handle. Asian Total / Correct Score / DC+BTTS combo SENGAJA tidak dibangun (lihat catatan: Asian Total no native quarter odds → value eksploitabel nol, sisanya phantom-edge/variance tinggi).
- **Odds orientation flip** — fuzzy matcher event Sofascore menerima home/away TERBALIK (`max(normal, swapped)` — NT friendlies sering beda listing) tapi odds dulu disimpan apa adanya → semua odds match tsb terbalik (mis. Azerbaijan 19.0 vs San Marino 1.14). `odds_service._orientation_swapped()` (cek nama tim event vs Match, margin 0.1) + `_flip_market_orientation()` (home↔away utk market side-dependent {h2h, h2h_ht, spreads, dnb, double_chance, first_to_score}; garis AH dinegasikan; totals/btts untouched) di `fetch_and_save_odds` + `fetch_closing_odds`. Graceful: gagal cek (challenge) → simpan apa adanya. **Audit historis (2026-06-10, `audit_odds_orientation.py`):** 150 match dicek (50 NT/cup penuh + 100 sampel liga) → **1 terbalik** (22704 Azerbaijan–San Marino, NT friendly) → odds + snapshot CLV sudah di-flip; liga 0/100 → risiko liga negligible (95% CI upper ~3%). **Jalur lineup/stats juga sudah difix (audit #5):** `_is_swapped()` + `_flip_lineups/_flip_statistics/_flip_h2h/_flip_incidents` di `sofascore.py` — `find_and_scrape` flip semua artefak side-dependent sebelum return (caller tak perlu tahu), `batch_fetch_match_stats` flip stats per match (xG ketuker akan meracuni agregat venue-xG), `scrape_h2h(event_id, home_team=, away_team=)` flip record/form bila nama diberikan (routes `_run_h2h_scrape` mengirimnya). Entri H2H events berisi nama tim absolut → tidak diubah. Verified offline (kasus riil Azerbaijan–San Marino); E2E live menunggu IP pulih.
- **Dixon-Coles rho fitting** — `core/math/dc_fit.py` fits rho via MLE using `scipy.optimize.minimize_scalar`. Requires ≥50 finished matches. League and cup rho are fitted separately; cup falls back to `rho_league + 0.06` if cup data is insufficient. Persisted to `dc_rho.json`; refit via `POST /api/dc/fit?train_only=true` (train set only prevents data leakage). Default fallback constants `DC_RHO_DEFAULT` / `DC_RHO_CUP_DEFAULT` live in `core/config.py`.
- **Platt scaling calibration** — `core/eval/calibration.py` fits per-market logistic regression (`P(correct) = sigmoid(a × conf + b)`) on AccuracyLog. Requires ≥30 samples per market. Persisted to `platt_coefficients.json` (di project root — path `parents[3]`, sempat bug `parents[4]` → ke-tulis di luar project, sudah difix). **WIRED ke `market_service.py`** (2026-06-09): di-apply sebagai langkah TERAKHIR di `_python_select_markets` (tepat sebelum "Re-enforce hard caps"), SETELAH best_bet dipilih di raw conf × prior → **tidak mengubah pick atau market best_bet**, hanya me-remap confidence yang dilaporkan jadi terkalibrasi. No-op per market bila coeffs belum ada (fallback `apply_platt`). Validasi OOS (train<2026-01-21 / test): reliability membaik 4/5 market (AH/EU/OU/1x2 turun, BTTS ~flat). **Circularity FIXED (2026-06-12):** kolom baru `Prediction.raw_confidence` menyimpan conf PRE-Platt (di-stash `market_service` tepat sebelum remap final; `_apply_unreliable_league_policy` mirror block/warn ke raw juga; None utk jalur single-shot). `fit_platt_scaling` kini fit di `coalesce(raw_confidence, confidence)` dengan guard: baris tanpa raw hanya dipakai bila `created_at < 2026-06-09` (era pre-Platt, `confidence`=raw) — **window tercemar 2026-06-09→06-12 (terkalibrasi/dobel-Platt tanpa raw, 125 baris) otomatis ter-exclude**. Coeffs saat ini fit di 4548 prediksi pre-Platt.
- **Eval module** — `core/eval/` contains `split.py` (train/test boundary), `calibration.py` (Platt), and `gate_audit.py` (gate risk catalogue + overfit detection). All eval endpoints use train-only data by default (`train_only=True`) to avoid test set contamination. Gate audit cannot replay full pipeline — use `backtest_25.py` with env-var toggles for actual gate-impact measurement.
- **LLM-Primary 1x2 Direction (Framework B)** — backtest 1228 matches (14 leagues) showed LLM (qwen3.5:4b) = 60.9% vs Poisson = 56.4% for 1x2 direction. Information theory: Poisson unique info = 0.016 bits (6.4%), LLM unique = 0.141 bits (55.7%). Implementation in `market_service.py`: (1) LLM is primary direction source when `_llm_valid=True`; (2) Agreement (LLM+Poisson same pick, 69.7% of cases, 69.2% accuracy) → confidence boost +0.03; (3) Disagreement → confidence penalty -0.03, but LLM direction trusted (LLM wins 156:100 in disagree cases); (4) Scenario D (LLM=Draw + Poisson=Away) → only case Poisson wins → override to Away; (5) Draw safety net at pd_<20% (was 28%); (6) Home skeptic gate skipped when LLM+Poisson agree. Backtest mode (`_llm_valid=False`) falls back to identical Poisson-only logic. Reasoning string includes `[AGREE/DISAGREE/SCENARIO_D/LLM_OFF]` tag.
- **Framework B RE-VALIDATED di gpt-4o-mini (2026-06-13, `validate_fwb_gpt.py`, n=231 korpus tersimpan) → TRANSFER, no teardown.** Production `gpt-4o-mini`: LLM solo 55.4% > Poisson solo 47.2%; **DISAGREE: LLM 50.9% vs raw-Poisson 17.5%** (gap 2.9× — klaim inti "trust LLM saat beda" LEBIH kuat dari qwen). Home-bias (LLM=Home & Poi=Away, n=21): LLM 48% vs Poi 19% — bias ADA tapi LLM tetap unggul → **bukan bug**, kekhawatiran lama (live 31-match: LLM solo 53%, home-bias 6/9@33%) ternyata artefak sampel kecil. Gate-gate (Home skeptic skip, Scenario D, boost ±0.03, disagree penalty) directionally benar utk gpt-4o-mini → **TIDAK diubah** (sampel modest + baseline Poisson lagi berubah krn DC-ratings baru wired → tuning sekarang = overfit). Konsisten dgn NT x-confed override (di situ Poisson=opponent-adjusted DC-NT, di sini raw-ensemble → exception sempit). **Kapan revisit:** saat korpus era-DC-ratings numpuk — Poisson opponent-adjusted akan geser balance LLM-vs-Poisson, di situ disagree-logic mungkin perlu re-tune. (Catatan lama: Sprint 2 GPT Draw=91% n=11; angka qwen baseline = LLM 60.9% vs Poi 56.4%.)
- **JSON config files at project root** — `gap_coefficients.json`, `gap_btts_coefficients.json`, `dc_rho.json`, `platt_coefficients.json` — all auto-generated by fit endpoints; safe to delete to reset to defaults.
- **Season versioning — `TeamStats` di-key by `(team_name, league, season)`.** Tiap musim disimpan sebagai baris terpisah; scrape musim baru meng-INSERT baris baru, **tidak menimpa** musim lama. Mekanismenya:
  - **Canonical season** — `canonical_season(league)` di `scraper/espn.py` adalah SATU sumber kebenaran format season. Liga Eropa → `"YYYY-YYYY"` (split Jul–Jun), liga kalender → `"YYYY"`. `_CALENDAR_YEAR_LEAGUES` di `espn.py` menentukan klasifikasi (sudah termasuk nama display alternatif: `J1 League`, `Brasileirão Série A/B`, `K League 1`, dll.). SEMUA writer TeamStats meng-override season scraper dengan nilai canonical ini agar konsisten lintas sumber (Understat/FotMob/Sofascore/TSDL) — kalau tidak, satu musim pecah jadi baris ganda.
  - **Writers** (semua di `routes.py` kecuali disebut): `_save_team_stats` (FotMob + Understat/TSDL merge), `scrape_xg_only`, `_save_sofascore_team_stats`, `_save_uefa_feeder_stats`, `_compute_venue_xg_from_stats` (compute-xg) — semua upsert by `(team, league, season)`. `understat.py` tidak lagi hardcode season.
  - **`_compute_venue_xg_from_stats`** memfilter Match ke window musim via `season_date_bounds(season)` (Eropa Jul–Jun, kalender Jan–Des) sebelum agregasi xG/var — mencegah pencampuran antar-musim (dulu liga kalender meng-agregasi 2–3 musim sekaligus). Param `season` opsional (default musim berjalan); endpoint `POST /api/scrape/sofascore/compute-xg-all?season=`.
  - **Read path** (`prediction_service.py`): `_resolve_season(league)` + `_query_team_stats()` — prefer season yang di-resolve (produksi = musim berjalan canonical; backtest = `read_season`), **fallback ke season terbaru** kalau tidak ada (mis. 26/27 belum di-scrape saat cutover Juli). Liga NT dikecualikan (sentinel sendiri). `PredictionService(read_season=...)` + `POST /api/predict/{id}?season=2025-2026`.
  - **Model fitting** (`gap.py`, `dc_fit.py`): `fit_gap_model`/`fit_gap_btts_model`/`fit_dc_rho` punya param `season` (default canonical per match, fallback `order_by(matches_played)`); endpoint `?season=`.
  - **Display** `GET /api/stats?season=` (default musim berjalan per liga + sentinel NT). `GET /api/seasons?league=X` → list musim untuk dropdown UI (frontend match detail punya dropdown "Musim data", default musim terbaru).
  - **Migrasi sekali-jalan** — `migrate_season_keys.py` menormalisasi `TeamStats.season` lama (format campur `"2025/26"`, `"Liga X 25/26"`, `None`) → canonical. NT (`league in NT_COMPETITIONS` atau `season=="NT"`) dibiarkan. **Time-sensitive** (canonical tergantung tanggal) — sengaja TIDAK di `init_db()`; jalankan sekali saat rollover. Sudah dijalankan untuk 25/26.
- **National team (NT) data** — `_NT_COMPETITIONS` di `scraper/espn.py` (WC, qualifiers per-konfederasi, Nations League, Friendlies, kontinental). NT **dikecualikan dari season versioning** (agregat lintas tahun by design, sentinel `season="NT"` / `None`). `services/nt_service.py` → `recompute_nt_stats()` agregasi dari Match log dengan bobot kompetisi (Friendlies=0, Nations League=0.75, sisanya 1.0) + synthetic xG dari shots Sofascore. `POST /api/scrape/nt/all` (dipanggil otomatis oleh `/scrape/espn/all`): fixtures + Sofascore stats + recompute, per kompetisi. `_PLACEHOLDER_RE` di `routes.py` me-resolve nama placeholder WC ("Winner Playoff Path X") jadi nama tim asli saat ESPN sudah mengisi. `_NT_NAME_MAP` (ESPN→Sofascore search names) hanya untuk kasus yang exact+partial match gagal di Sofascore.
