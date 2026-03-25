# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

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

### Frontend
```bash
cd frontend
npm install
npm run dev      # Dev server at http://localhost:5173
npm run build    # Production build
npm run lint     # ESLint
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
- `backend/core/formatters/` — prompt-section builders: `team.py`, `lineup.py`, `odds.py`, `forebet.py`, `h2h.py`, `poisson.py` (`_format_poisson_section()` includes GAP O/U line if available), `ah_form.py` (`_format_ah_form_section()` — AH historical cover rate per team at venue, shown as proxy for handicap value)

**Supporting services:**
- `backend/services/llm_service.py` — Ollama ReAct pipeline + single-shot fallback; imports all math/formatters from `backend/core/`; replaces the monolithic `ollama_service.py`
- `backend/services/market_service.py` — `_python_select_markets()`: Python-driven line + confidence selection; LLM Turn 1 provides direction picks, Python handles all line/edge/confidence math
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

### Frontend (React + Vite + Tailwind)

**API client:** `frontend/src/api/client.js` — Axios with baseURL `/api`, proxied to `http://localhost:8001` by Vite.

**Pages:** Dashboard (upcoming matches) → MatchDetail (predictions + lineup + Forebet + odds) → Standings → Accuracy → Backtest.

**Real-time polling:** MatchDetail polls `GET /api/predict/task/{task_id}` after triggering prediction.

### Scrapers

| File | Source | Method | Notes |
|------|--------|--------|-------|
| `espn.py` | ESPN | HTTP (public API) | Primary fixture source |
| `understat.py` | Understat | Playwright Firefox | xG, xGA, PPDA per team |
| `sofascore.py` | Sofascore | Playwright `context.request` | Lineups, H2H, match stats; ~1h before kickoff |
| `sofascore_odds.py` | Sofascore/bet365 | Playwright `page.evaluate()` | Pre-match odds; requires `sofascore_event_id` from lineup first; CF blocks direct API calls so fetch runs inside browser context |
| `sofascore_team_stats.py` | Sofascore | Playwright `context.request` | Season-level team stats (possession, shots, big chances, etc.); uses `_make_browser_context` + `_api_get` from `sofascore.py` |
| `whoscored.py` | WhoScored | Playwright Firefox | Player stats per team; has `WHOSCORED_TEAMS` dict (name → (id, slug)); supports team-by-name and match-URL flows |
| `forebet.py` | Forebet | Playwright Firefox | Poisson probabilities, user-provided URL |
| `fotmob.py` | FotMob | HTTP + Playwright Firefox | Last starting lineup fallback; `TEAMS` dict covers Championship/League One/League Two; `get_last_lineup(home, away)` is called from `routes.py` when Sofascore lineup is unavailable |
| `odds_api.py` | The Odds API | HTTP | 500 req/month free — secondary/legacy |
| `api_football_odds.py` | API-Football | RapidAPI | 100 req/day — secondary/legacy |
| `thestatsdontlie.py` | thestatsdontlie.com | HTTP + BeautifulSoup | xG/xGA per team via embedded Google Sheets; no Playwright; `LEAGUE_URL_MAP` covers 50+ leagues; fallback for leagues not in Understat |
| `fbref.py` | FBref | BeautifulSoup | **Deprecated** — 403 blocked |

## Utility Scripts

- **`backtest_25.py`** — re-run predictions on finished matches in 3 confidence buckets (LOW ≥0.66, MEDIUM 0.62–0.65, HIGH <0.62); polls the predict API in parallel batches. Run with `python -u backtest_25.py`.
- **`bulk_scrape_odds.py`** — bulk-fetch Sofascore odds for matches that have a `sofascore_event_id` but no odds yet. Run with `venv/bin/python bulk_scrape_odds.py [--limit 100] [--delay 5] [--all]`.

## Additional API Endpoints

- `POST /api/scrape/xg?league=X` — scrape xG for one league (tries Understat first, falls back to thestatsdontlie.com)
- `GET /api/scrape/tsdl/preview?league=X` — preview thestatsdontlie.com xG data without saving
- `POST /api/scrape/sofascore/compute-xg-all` — recompute `sc_xg_per_match` across all leagues from stored Sofascore stats
- `GET /api/gap/coefficients` — return current GAP + GAP-BTTS coefficients from JSON files

## Environment Variables

Create `.env` in project root:
```
OLLAMA_HOST=http://<host>:11434   # Ollama server (Windows host when running in VM)
ODDS_API_KEY=                      # The Odds API (legacy)
RAPIDAPI_KEY=                      # RapidAPI / API-Football (legacy)
```

## Key Design Decisions

- **ESPN ID stored in `sofascore_id` column** — column was reused when migrating from Sofascore to ESPN; do not rename without a migration.
- **`CUP_LEAGUES` in `espn.py`** — separate dict for cup/continental competitions (FA Cup, Carabao Cup, Champions League, Europa League, Conference League). `prediction_service.py` uses `_CUP_LEAGUES` set + `_MIN_MATCHES_FOR_COMPETITION_STATS = 8` to apply fallback logic when season stats are unreliable for cups.
- **`PredictionService.__init__` default model** — defaults to `"qwen3.5:4b"` in the class signature; `routes.py` always passes `_DEFAULT_MODEL` (from `core/config.DEFAULT_MODEL`, currently `qwen3.5:4b`) for API-triggered predictions. The scheduler's `job_auto_predict()` is separately hardcoded to `model="mistral"` in `scheduler.py`.
- **Predictions run as background tasks** — `POST /api/predict/{id}` returns `task_id`; caller polls `GET /api/predict/task/{task_id}`. Timeout is 25 minutes to accommodate DeepSeek-R1 `<think>` blocks.
- **Default Ollama model** — `qwen3.5:4b` (`DEFAULT_MODEL` in `core/config.py`). Override via `model` param on `PredictionService`. Two system prompts in `config.py`: `SYSTEM_PROMPT_REACT` (ReAct Turn 1 direction picks) and `SYSTEM_PROMPT` (single-shot fallback).
- **Ollama on Windows host** — when running backend in a Linux VM, set `OLLAMA_HOST` to the Windows host IP (NAT: `10.0.2.2`, bridged: `192.168.0.162`). Windows must set `OLLAMA_HOST=0.0.0.0:11434`.
- **Quarter-ball Asian Handicap** — effective probability = avg(P_low, P_high); half-win/half-lose results are stored as `None` (not evaluable). Only full win/lose is counted for accuracy.
- **Venue split stats** — `TeamStats` has separate home/away averages; Poisson lambda priority: venue L5 → venue season → overall L5 → overall season.
- **Confidence clamping** — `best_bet.confidence` is forced equal to `market.confidence` in `_parse_and_validate()` to prevent LLM confidence inflation.
- **Confidence calibration** — `_calibrate_confidence(prob_pct, edge)` in `market_service.py` uses a 6-tier edge-weighted table: P≥70%+edge≥8pp→0.76, P≥70%→0.73, P≥62%+edge≥6pp→0.70, P≥60%→0.67, P≥55%+edge≥5pp→0.65, P≥50%+edge≥4pp→0.62, otherwise→0.55.
- **RBF handicap type structural bonus** — `_AH_TYPE_BONUS` in `market_service.py` (based on Hegarty & Whelan 2024): integer lines (0.00 frac) get +0.92pp effective bonus during line selection, .75 ball = baseline, .25 ball = −0.04pp, .5 ball = −0.92pp. Used as tiebreaker during AH line selection only — does NOT touch reported `model_pct`, `confidence`, or `edge`.
- **AH push correction in ensemble** — integer-line AH effective probability = P_win + P_push×0.5 (half stake refunded); quarter-ball = avg(P_lo, P_hi) of adjacent half-ball lines.
- **English lower leagues** — Championship (`eng.2`), League One (`eng.3`), League Two (`eng.4`) are in ESPN's `LEAGUES` dict. `fotmob.py`'s `TEAMS` dict covers these leagues for last-lineup fallback. No xG/Understat data available.
- **`LEAGUES_BY_COUNTRY`** dict in `espn.py` groups leagues by country for UI display.
- **Liga 1 & Liga 2** (Indonesian leagues) are in ESPN's `LEAGUES` dict (`idn.1`, `idn.2`) and Sofascore (`762`), but **not** in Understat — no xG data for those leagues.
- **Domestic cups added** — Copa del Rey (`esp.copa_del_rey`), Coppa Italia (`ita.coppa_italia`), DFB-Pokal (`ger.dfb_pokal`), Coupe de France (`fra.coupe_de_france`) — semua masuk `CUP_LEAGUES`.
- **Second divisions added** — La Liga 2 (`esp.2`), Serie B (`ita.2`), 2. Bundesliga (`ger.2`), Ligue 2 (`fra.2`). No xG/Understat data for these leagues.
- **Team name normalization** — two separate maps that must be kept in sync: `_TEAM_NAME_MAP` in `routes.py` (Understat → ESPN display names, used when saving scrape results) and `_ESPN_TO_TS` in `prediction_service.py` (ESPN match names → TeamStats DB names, used in `_get_enriched_stats()` before fuzzy matching). A `None` value in `_ESPN_TO_TS` means "skip fuzzy match entirely" to prevent false matches. Update both when adding new leagues or mismatches appear.
- **Concurrent predict workers** — `ThreadPoolExecutor(max_workers=2)` in `routes.py`; at most 2 predictions run simultaneously. Task TTL is 30 min after completion.
- **Scheduler auto_predict model** — hardcoded `model="mistral"` in `job_auto_predict()` in `scheduler.py`, not `DEFAULT_MODEL`. Update there if you change the default model.
- **Odds source** — now exclusively `sofascore_odds.py` (bet365 via Sofascore). `fetch_and_save_odds()` requires a `MatchLineup` row with a valid `sofascore_event_id` — scrape lineup first or odds fetch returns 0. The Odds API / API-Football scrapers still exist but are no longer called by default.
- **WhoScored player stats** — two scrape flows: (1) team-by-name via `WHOSCORED_TEAMS` dict + individual team URLs, (2) match preview URL (`whoscored_url` on Match) → auto-discover both team URLs in one browser session. Store the match URL via `POST /api/scrape/whoscored/url/{match_id}`. WhoScored uses AngularJS — tab clicks must be dispatched as real `MouseEvent` via `page.evaluate()`.
- **Sofascore team stats** — `sofascore_team_stats.py` auto-discovers the active season via `/unique-tournament/{tid}/seasons`, then fetches per-team stats. Results are fuzzy-matched to `TeamStats` rows in DB by `_save_sofascore_team_stats()` in `routes.py`. `sc_xg_per_match` / `sc_xga_per_match` are always `None` (not available from this endpoint).
- **`init_db()` migration pattern** — new columns are added via `ALTER TABLE ... ADD COLUMN` in a try/except loop inside `init_db()`. SQLite silently fails if the column already exists, so adding new columns here is safe and idempotent.
- **`backend/core/` module** — math, config, and prompt-formatters are split out of the old monolithic `ollama_service.py` (3471 lines). `llm_service.py` is the new entry point for all Ollama calls; `market_service.py` owns Python-side line/confidence selection. Do not add new math or prompt-formatting logic back into `prediction_service.py` or `routes.py`.
- **GAP model** — `core/math/gap.py` implements Wheatcroft (2020). Default coefficients are pre-calibrated; run `POST /api/gap/fit` (O/U) or `POST /api/gap/fit/btts` to refit from historical DB data (requires ≥30 samples). Coefficients are persisted in `gap_coefficients.json` / `gap_btts_coefficients.json` at project root. GAP score appears in the prompt via `_format_poisson_section()` if `avg_shots` or xG data is available.
- **Ensemble model** — `_compute_ensemble_markets()` in `core/math/ensemble.py` blends NegBinomial (65%) + Poisson (35%) then applies Dixon-Coles correction. For cups: NB weight drops to 45%, DC rho increases to 0.14 (more 0-0/1-0 probability). Falls back to pure Poisson+DC if variance data is missing.
