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
- `Match` — ESPN fixtures (ID stored in `sofascore_id` column — legacy naming); also holds `forebet_url`/`forebet_data` (JSON) and `best_bet` (JSON)
- `TeamStats` — xG, xGA, form, goals, PPDA + venue-split stats (`*_home_pm`, `*_away_pm`, `*_last5`) + variance columns (`var_goals_home/away/overall`) for Negative Binomial
- `Prediction` — one row per market per match (1x2, asian_handicap, over_under, btts, eu_handicap)
- `MatchLineup` — Sofascore lineups; `sofascore_event_id` is the actual Sofascore ID
- `MatchOdds` — bookmaker odds; `is_value_bet`/`value_bet_edge` on Prediction rows
- `AccuracyLog` — prediction outcomes for accuracy tracking
- `HeadToHead` — H2H match history between two teams
- `Standing` — league table positions (scraped from ESPN)
- `MatchStatistics` — per-match detailed stats (possession, shots, corners, cards) from Sofascore

**All API routes:** `backend/api/routes.py`

**Supporting services:**
- `backend/services/form_calculator.py` — `calculate_form()`, `calculate_record()`, `calculate_goal_streaks()` from `matches` table history
- `backend/services/odds_service.py` — fetch + save odds, value bet detection (≥7% edge vs implied probability)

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

**Scheduler** (`backend/services/scheduler.py`) — APScheduler cron jobs:
| Job ID | Function | Schedule |
|--------|----------|----------|
| `scrape_fixtures` | ESPN fixtures + past results, all leagues | daily 06:00 UTC (+ calls `check_accuracy` after) |
| `scrape_standings` | ESPN standings, all leagues | daily 06:10 UTC |
| `scrape_fbref_stats` | Understat team stats (job ID is legacy; actually Understat) | every Monday 07:00 UTC |
| `auto_predict` | Batch predict next 2 days | daily 08:00 UTC |
| `check_accuracy` | Evaluate predictions vs results | every 3h |

Manual trigger: `POST /api/scheduler/run/{job_id}` with valid job IDs above.

### Frontend (React + Vite + Tailwind)

**API client:** `frontend/src/api/client.js` — Axios with baseURL `/api`, proxied to `http://localhost:8001` by Vite.

**Pages:** Dashboard (upcoming matches) → MatchDetail (predictions + lineup + Forebet + odds) → Standings → Accuracy → Backtest.

**Real-time polling:** MatchDetail polls `GET /api/predict/task/{task_id}` after triggering prediction.

### Scrapers

| File | Source | Method | Notes |
|------|--------|--------|-------|
| `espn.py` | ESPN | HTTP (public API) | Primary fixture source |
| `understat.py` | Understat | Playwright Firefox | xG, xGA, PPDA per team |
| `sofascore.py` | Sofascore | Playwright `context.request` | Lineups, ~1h before kickoff |
| `forebet.py` | Forebet | Playwright Firefox | Poisson probabilities, user-provided URL |
| `odds_api.py` | The Odds API | HTTP | 500 req/month free |
| `api_football_odds.py` | API-Football | RapidAPI | 100 req/day |
| `fbref.py` | FBref | BeautifulSoup | **Deprecated** — 403 blocked |

## Environment Variables

Create `.env` in project root:
```
OLLAMA_HOST=http://<host>:11434   # Ollama server (Windows host when running in VM)
ODDS_API_KEY=                      # The Odds API
RAPIDAPI_KEY=                      # RapidAPI (API-Football)
```

## Key Design Decisions

- **ESPN ID stored in `sofascore_id` column** — column was reused when migrating from Sofascore to ESPN; do not rename without a migration.
- **Predictions run as background tasks** — `POST /api/predict/{id}` returns `task_id`; caller polls `GET /api/predict/task/{task_id}`. Timeout is 25 minutes to accommodate DeepSeek-R1 `<think>` blocks.
- **Default Ollama model** — `qwen3.5:4b` (`DEFAULT_MODEL` in `ollama_service.py`). Override via `model` param on `PredictionService`. `ollama_service.py` has two system prompts: `SYSTEM_PROMPT_REACT` (ReAct pipeline) and `SYSTEM_PROMPT` (single-shot fallback).
- **Ollama on Windows host** — when running backend in a Linux VM, set `OLLAMA_HOST` to the Windows host IP (NAT: `10.0.2.2`, bridged: `192.168.0.162`). Windows must set `OLLAMA_HOST=0.0.0.0:11434`.
- **Quarter-ball Asian Handicap** — effective probability = avg(P_low, P_high); half-win/half-lose results are stored as `None` (not evaluable). Only full win/lose is counted for accuracy.
- **Venue split stats** — `TeamStats` has separate home/away averages; Poisson lambda priority: venue L5 → venue season → overall L5 → overall season.
- **Confidence clamping** — `best_bet.confidence` is forced equal to `market.confidence` in `_parse_and_validate()` to prevent LLM confidence inflation.
- **Liga 1 & Liga 2** (Indonesian leagues) are in ESPN's `LEAGUES` dict (`idn.1`, `idn.2`) and Sofascore (`762`), but **not** in Understat — no xG data for those leagues.
- **Team name normalization** — `_TEAM_NAME_MAP` in `routes.py` maps Understat names → ESPN display names (e.g. `"Tottenham"` → `"Tottenham Hotspur"`). Update this map when adding new leagues or mismatches appear.
- **Concurrent predict workers** — `ThreadPoolExecutor(max_workers=2)` in `routes.py`; at most 2 predictions run simultaneously. Task TTL is 30 min after completion.
- **Scheduler auto_predict model** — hardcoded `model="mistral"` in `job_auto_predict()` in `scheduler.py`, not `DEFAULT_MODEL`. Update there if you change the default model.
