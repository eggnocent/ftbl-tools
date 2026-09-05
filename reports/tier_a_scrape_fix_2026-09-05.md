# Tier A WhoScored scrape diagnosis — 2026-09-05

## Reported failure

Dashboard Tools → Tier A produced nine `TEAM_PERSIST_COUNT_MISMATCH` failures and one `TARGET_SEASON_UNAVAILABLE` failure (Championship). The original job was **1738**. The target season was **2026-2027**.

## Confirmed causes and fixes

1. **Missing current-season compatibility rows.** The WhoScored writer updated existing `TeamStats` only, then the Tier A runner required its saved count to equal the provider roster. Premier League, Serie A, Bundesliga and Ligue 1 had no current-season rows; La Liga had 12 of 20. The validated Tier A path now explicitly permits creating missing season rows. It fills WhoScored-owned xG/xGA fields and the provider appearance count. Unknown goals, results and generic xG remain SQL NULL. Other callers retain update-only behavior by default.
2. **Verified identity ignored during matching.** Matching started from names even when the provider team ID already had a verified canonical mapping. The writer now checks that mapping and its exact known aliases before fuzzy matching. An isolated replay of the same provider rosters demonstrated League Two 23→24, 2. Bundesliga 17→18, Pro League 17→18 and Russian Premier League 15→16 saved teams. Examples were York/York City, Hertha Berlin/Hertha BSC, Sporting Charleroi/Royal Charleroi SC and Krylya Sovetov Samara/Krylia Sovetov.
3. **Championship excluded by stage-name regex.** A bare `championship` token was classified as a non-regular stage. The filter now excludes Championship Round/Group and playoffs while accepting the league itself. Live provider discovery confirmed season 2026-2027, season ID 11184, regular stage 25588.

Exact-season validation, identity-conflict rejection, duplicate-target rejection and atomic rollback remain enforced. A count mismatch still fails the league; the fix does not weaken that guard.

## Regression evidence

Before implementation, focused tests reproduced the missing-row count mismatch, verified-ID alias mismatch and Championship stage rejection. Each test exercised the production service seam.

- Runner, stage discovery, route safety, executor, jobs and coverage suite: **49 passed**.
- After adding duplicate-target rejection and explicit Championship Group/Round fixtures, the three affected test files were rerun: **35 passed**.
- The tests cover repeated ingestion without duplicate rows, nullable unknown statistics, identity conflicts, incomplete provider payloads and rollback of newly created rows when snapshot persistence fails.

Commands used:

```sh
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_tier_a_team_stats_runner.py tests/test_tier_a_whoscored_service.py tests/test_team_stat_route_safety.py tests/test_tier_a_scrape_executor.py tests/test_tier_a_scrape_jobs.py tests/test_tier_a_coverage_api.py --tb=short

PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B -m pytest -q -p no:cacheprovider tests/test_tier_a_team_stats_runner.py tests/test_tier_a_whoscored_service.py tests/test_team_stat_route_safety.py --tb=short
```

The identity-only before/after replay used an isolated in-memory database with placeholder metrics solely to test roster matching. Those metrics were never persisted to the application database. The live retry uses actual provider responses.

## Live validation

Retry job **1783** was submitted to the running local dashboard backend through `POST /api/scrape/whoscored/team-stats/jobs` for the ten reported leagues. It finished **SUCCESS: 10/10 leagues, 196/196 teams, 568 snapshots**, on 2026-09-05 at 06:11:57 UTC (13:11:57 WIB). Neither reported error recurred.

| League | Teams saved | Snapshots | Coverage status |
| --- | ---: | ---: | --- |
| Premier League | 20/20 | 60 | ready |
| Championship | 24/24 | 72 | ready |
| League Two | 24/24 | 72 | ready |
| La Liga | 20/20 | 59 | ready |
| Serie A | 20/20 | 58 | ready |
| Bundesliga | 18/18 | 38 | ready |
| 2. Bundesliga | 18/18 | 54 | partial: canonical conflict |
| Ligue 1 | 18/18 | 53 | ready |
| Pro League | 18/18 | 54 | ready |
| Russian Premier League | 16/16 | 48 | partial: canonical conflicts |

The dashboard coverage endpoint and read-only database checks confirmed 100% overall WhoScored xG/xGA coverage for these 196 teams, zero unmapped identities and zero duplicate logical season rows. Snapshot counts equal the provider records accepted by the runner; some venue scopes are absent from the response. Of the 568 snapshots, 396 are `ELIGIBLE` and 172 are `INSUFFICIENT_SAMPLE`. Ingestion success and populated xG fields do not override sample-quality rules.

### Remaining data-quality finding

Update: these four conflicts were subsequently resolved in the [cross-provider identity repair](tier_a_provider_conflicts_2026-09-05.md). The findings below preserve the state immediately after scrape job 1783.

Eight leagues are `ready`. Two remain `partial` because four clubs already have separate ACTIVE canonical records for the same club across WhoScored and Sofascore. The compatibility writer follows the verified WhoScored mapping; coverage correctly exposes the cross-provider disagreement:

| Club | WhoScored canonical ID | Sofascore canonical ID |
| --- | ---: | ---: |
| Eintracht Braunschweig | 1604 | 641 |
| Akron Togliatti | 1705 | 300 |
| FC Rostov | 1703 | 699 |
| FC Krasnodar | 1702 | 688 |

These duplicate canonical records and divergent provider mappings predate the retry. They do not reproduce either reported scraping error. Their cross-provider reconciliation is a separate data repair: it should use audited canonical redirects/merges, preserving append-only evidence, rather than suppressing the coverage conflict or remapping IDs inside the scraper. No canonical merge was performed in this fix.

Full job output, coverage results, per-scope snapshot counts and the four conflicting compatibility rows are in [the JSON evidence](tier_a_scrape_fix_2026-09-05.json).

This validates the backend running in this workspace. It does not establish deployment to a separate remote production server.

## Prevention

The regression fixtures now include an empty target season, a partially populated season, verified provider aliases, ambiguous duplicate targets and a league whose name contains Championship. These cases expose the previous hidden dependency on another provider having already populated the current season.
