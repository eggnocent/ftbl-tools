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

**Supporting services:**
- `backend/services/form_calculator.py` — `calculate_form()`, `calculate_record()`, `calculate_goal_streaks()`, `calculate_venue_form()`, `calculate_clean_sheet_pct()`, `get_days_since_last_match()` from `matches` table history
- `backend/services/odds_service.py` — fetch + save odds via `sofascore_odds.py` (requires `sofascore_event_id` from MatchLineup), value bet detection (≥7% edge vs implied probability)

**Prediction pipeline** (`backend/services/prediction_service.py`):
1. Fetch match + team stats from DB
2. Calculate form/record/streaks (`form_calculator.py`)
3. Load standings position
4. Load H2H history
5. Fetch odds via `odds_service.fetch_and_save_odds()`
6. Optionally inject lineup (Sofascore) + Forebet data
7. Python pre-computes 7×7 Poisson matrix (+ Negative Binomial if variance data available) before LLM call
8. Call Ollama (`backend/services/ollama_service.py`) — tries ReAct pipeline first, falls back to single-shot on `OllamaReActError`; strips `<think>…</think>` blocks, returns JSON with markets
9. `_parse_and_validate()` clamps `best_bet.confidence` to market value
10. Save predictions + evaluate accuracy if match is finished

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
| `fbref.py` | FBref | BeautifulSoup | **Deprecated** — 403 blocked |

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
- **`PredictionService.__init__` default model** — defaults to `"qwen3.5:4b"` in the class signature, but `routes.py` always passes `_DEFAULT_MODEL` (from `ollama_service.DEFAULT_MODEL`, currently `qwen3:8b`) when creating the service for API-triggered predictions. The scheduler's `job_auto_predict()` is separately hardcoded to `model="mistral"` in `scheduler.py`.
- **Predictions run as background tasks** — `POST /api/predict/{id}` returns `task_id`; caller polls `GET /api/predict/task/{task_id}`. Timeout is 25 minutes to accommodate DeepSeek-R1 `<think>` blocks.
- **Default Ollama model** — `qwen3:8b` (`DEFAULT_MODEL` in `ollama_service.py`). Override via `model` param on `PredictionService`. `ollama_service.py` has two system prompts: `SYSTEM_PROMPT_REACT` (ReAct pipeline) and `SYSTEM_PROMPT` (single-shot fallback).
- **Ollama on Windows host** — when running backend in a Linux VM, set `OLLAMA_HOST` to the Windows host IP (NAT: `10.0.2.2`, bridged: `192.168.0.162`). Windows must set `OLLAMA_HOST=0.0.0.0:11434`.
- **Quarter-ball Asian Handicap** — effective probability = avg(P_low, P_high); half-win/half-lose results are stored as `None` (not evaluable). Only full win/lose is counted for accuracy.
- **Venue split stats** — `TeamStats` has separate home/away averages; Poisson lambda priority: venue L5 → venue season → overall L5 → overall season.
- **Confidence clamping** — `best_bet.confidence` is forced equal to `market.confidence` in `_parse_and_validate()` to prevent LLM confidence inflation.
- **English lower leagues** — Championship (`eng.2`), League One (`eng.3`), League Two (`eng.4`) are in ESPN's `LEAGUES` dict. `fotmob.py`'s `TEAMS` dict covers these leagues for last-lineup fallback. No xG/Understat data available.
- **`LEAGUES_BY_COUNTRY`** dict in `espn.py` groups leagues by country for UI display.
- **Liga 1 & Liga 2** (Indonesian leagues) are in ESPN's `LEAGUES` dict (`idn.1`, `idn.2`) and Sofascore (`762`), but **not** in Understat — no xG data for those leagues.
- **Domestic cups added** — Copa del Rey (`esp.copa_del_rey`), Coppa Italia (`ita.coppa_italia`), DFB-Pokal (`ger.dfb_pokal`), Coupe de France (`fra.coupe_de_france`) — semua masuk `CUP_LEAGUES`.
- **Second divisions added** — La Liga 2 (`esp.2`), Serie B (`ita.2`), 2. Bundesliga (`ger.2`), Ligue 2 (`fra.2`). No xG/Understat data for these leagues.
- **Team name normalization** — `_TEAM_NAME_MAP` in `routes.py` maps Understat names → ESPN display names (e.g. `"Tottenham"` → `"Tottenham Hotspur"`). Update this map when adding new leagues or mismatches appear.
- **Concurrent predict workers** — `ThreadPoolExecutor(max_workers=2)` in `routes.py`; at most 2 predictions run simultaneously. Task TTL is 30 min after completion.
- **Scheduler auto_predict model** — hardcoded `model="mistral"` in `job_auto_predict()` in `scheduler.py`, not `DEFAULT_MODEL`. Update there if you change the default model.
- **Odds source** — now exclusively `sofascore_odds.py` (bet365 via Sofascore). `fetch_and_save_odds()` requires a `MatchLineup` row with a valid `sofascore_event_id` — scrape lineup first or odds fetch returns 0. The Odds API / API-Football scrapers still exist but are no longer called by default.
- **WhoScored player stats** — two scrape flows: (1) team-by-name via `WHOSCORED_TEAMS` dict + individual team URLs, (2) match preview URL (`whoscored_url` on Match) → auto-discover both team URLs in one browser session. Store the match URL via `POST /api/scrape/whoscored/url/{match_id}`. WhoScored uses AngularJS — tab clicks must be dispatched as real `MouseEvent` via `page.evaluate()`.
- **Sofascore team stats** — `sofascore_team_stats.py` auto-discovers the active season via `/unique-tournament/{tid}/seasons`, then fetches per-team stats. Results are fuzzy-matched to `TeamStats` rows in DB by `_save_sofascore_team_stats()` in `routes.py`. `sc_xg_per_match` / `sc_xga_per_match` are always `None` (not available from this endpoint).
- **`init_db()` migration pattern** — new columns are added via `ALTER TABLE ... ADD COLUMN` in a try/except loop inside `init_db()`. SQLite silently fails if the column already exists, so adding new columns here is safe and idempotent.
