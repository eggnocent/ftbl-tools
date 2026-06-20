# Odds Refresh Readiness E2E Verification

Date: 2026-06-20
API base: http://127.0.0.1:8011/api

Scope:
- Real HTTP E2E against FastAPI app.
- Real 1xBet refresh endpoint: POST /api/scrape/match/{match_id}/odds.
- No mocked scraper or route calls.
- No prediction persist requested.

Evidence of real 1xBet scraper:
- 15789 log: backend.scraper.oneXbet_odds "[1xBet] match tak ketemu 'Uzbekistan vs Colombia' (best=0.00)"
- 15786 log: backend.scraper.oneXbet_odds "[1xBet] match tak ketemu 'Portugal vs Congo DR' (best=0.00)"
- 15787 log: backend.scraper.oneXbet_odds "[1xBet] match tak ketemu 'England vs Croatia' (best=1.45)"

## 15789 Uzbekistan vs Colombia

Before readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: ODDS_1XBET_STALE, DRY_RUN
- actions: REFRESH_1XBET_ODDS

Refresh response:
- status: FAILED
- bookmaker: 1xBet
- reason: ODDS_NOT_FOUND
- rows_inserted: 0
- latest_snapshot_at: 2026-06-18T01:01:32.991128
- markets: 1X2, OVER_UNDER, BTTS, AH, DC

After readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: ODDS_1XBET_STALE, DRY_RUN
- actions: REFRESH_1XBET_ODDS
- transition: not resolved; real refresh found no new 1xBet snapshot.

Dry-run:
- final_1x2: Away
- best_bet: null
- value_bets: []
- predictions_saved: []

## 15786 Portugal vs Congo DR

Before readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: PLAYER_POST_KICKOFF_BLOCKED, ODDS_1XBET_MISSING, DRY_RUN
- actions: REFRESH_1XBET_ODDS

Refresh response:
- status: FAILED
- bookmaker: 1xBet
- reason: ODDS_NOT_FOUND
- rows_inserted: 0
- latest_snapshot_at: null
- markets: none

After readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: PLAYER_POST_KICKOFF_BLOCKED, ODDS_1XBET_MISSING, DRY_RUN
- actions: REFRESH_1XBET_ODDS
- transition: not resolved; real refresh found no 1xBet odds.

Dry-run:
- final_1x2: Home
- best_bet: null
- value_bets: []
- predictions_saved: []

## 15787 England vs Croatia

Before readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: ODDS_1XBET_MISSING, DRY_RUN
- actions: REFRESH_1XBET_ODDS

Refresh response:
- status: FAILED
- bookmaker: 1xBet
- reason: ODDS_NOT_FOUND
- rows_inserted: 0
- latest_snapshot_at: null
- markets: none

After readiness:
- probability: true
- market: false
- value: false
- persist: false
- reasons: ODDS_1XBET_MISSING, DRY_RUN
- actions: REFRESH_1XBET_ODDS
- transition: not resolved; real refresh found no 1xBet odds.

Dry-run:
- final_1x2: Home
- best_bet: null
- value_bets: []
- predictions_saved: []

Conclusion:
- Required action detection works before refresh.
- Refresh endpoint executes real 1xBet scraper.
- When refresh fails with ODDS_NOT_FOUND, readiness remains blocked and action remains present.
- Market/value gates correctly keep best_bet null and value_bets empty.
- No prediction rows were persisted in dry-run.
- 1xBet remains the only odds provider used in this workflow.
