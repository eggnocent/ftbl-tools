# Research: ESPN soccer scraping adapter

_Observed 2026-09-15. This report uses the project's source and ESPN-owned API responses only._

## What the adapter uses

The ESPN adapter retrieves fixtures and results from the site API scoreboard:

```
GET https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard
    ?dates=YYYYMMDD-YYYYMMDD&limit=500
```

For example, [this Premier League request](https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates=20250801-20250831&limit=500) returned `provider`, `leagues`, and 30 `events` when checked.  Its `leagues[0]` identifies the slug and the current provider season; each event identifies its own season.  Therefore, the event season is the appropriate value for historical data, rather than the response's league season.

The adapter retrieves tables from a different API base:

```
GET https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings
```

The [current Premier League table](https://site.api.espn.com/apis/v2/sports/soccer/eng.1/standings) contains `children[].standings.entries[]`.  A simple competition has `standings.entries[]` directly instead; the adapter supports both shapes.  Each entry supplies a stable `team.id`, and its `stats[]` uses named values such as `gamesPlayed`, `wins`, `ties`, `losses`, `pointsFor`, `pointsAgainst`, `pointDifferential`, `points`, and `rank`.

ESPN's core API provides a discovery path:

```
GET https://sports.core.api.espn.com/v2/sports/soccer/leagues?limit=500
GET https://sports.core.api.espn.com/v2/sports/soccer/leagues/{slug}?lang=en&region=us
```

The [league collection](https://sports.core.api.espn.com/v2/sports/soccer/leagues?limit=500) returned `count`, `items`, `pageCount`, `pageIndex`, and `pageSize`; its items are `$ref` links.  The [eng.1 resource](https://sports.core.api.espn.com/v2/sports/soccer/leagues/eng.1?lang=en&region=us) resolves the slug to ESPN's numeric league ID and supplies season/group references.  This is suitable for auditing or discovering slugs, but it is not the runtime fixture endpoint.

## Mapping and parsing rules in this project

The static mapping from canonical competition name to ESPN slug lives in [`backend/scraper/espn.py`](../../backend/scraper/espn.py).  The provider-neutral competition registry owns the overlapping domestic mappings in [`domestic_competitions.py`](../../domestic_competitions.py), while [`league_seasons.py`](../../league_seasons.py) decides whether a competition has a calendar or split-year season.

The parsed fixture preserves `event.id`, home and away `team.id`, event timestamp, event season, scores, and competition metadata.  It finds the teams through `competitors[].homeAway`, rather than relying on their array order.  Completion is based on `competitions[0].status.type.completed`; a `state: "post"` event is only a finished match when that boolean is true.  This prevents postponed or cancelled fixtures that happen to carry an ESPN `0` score from being written as 0-0 results.  See [`_parse_event`](../../backend/scraper/espn.py) and [`_event_competition_observation`](../../backend/scraper/espn.py).

The live scoreboard response confirms the relevant raw shape: `event.id`, `event.date`, `event.season`, `competitions[0].status`, `competitions[0].competitors`, `venue`, `notes`, and competitor `team.id` / `team.displayName` are present in the [sample response](https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates=20250801-20250831&limit=500).

## Transport and failure behaviour

The adapter has one long-lived `curl_cffi` session and requests the Chrome 124 TLS/HTTP2 fingerprint.  Its source records that plain `requests` received Akamai 403 responses in this environment, so changing only HTTP headers was insufficient.  This is an implementation observation recorded in [`espn.py`](../../backend/scraper/espn.py), not a general claim about all ESPN clients.

`_get` adds a 0.5-second delay after each successful response.  It retries connection/parse exceptions and HTTP 429, 500, 502, 503, and 504 up to four attempts, with 1, 2, and 4 second waits before retries.  It immediately stops for 403 and other 4xx responses; in particular, an invalid scoreboard slug returned HTTP 400 during this research.  The live valid scoreboard, standings, and core league endpoints each returned HTTP 200.  See [`_get`](../../backend/scraper/espn.py).

The adapter also maintains an explicit set of slugs known to return a permanent 400, skips them before making the request, and keeps those entries in the broader desired-competition mapping.  This separates provider availability from product coverage.  See [`_ESPN_DEAD_SLUGS`](../../backend/scraper/espn.py).

## Lessons for WhoScored Tier A

1. Keep the provider transport isolated. ESPN needs a TLS impersonating HTTP client; WhoScored currently needs browser warm-up and an optional proxy. The shared policy should be the outcome classification (success, rate limit/transient failure, provider denial, permanent invalid request), not the same client or retry count.
2. Persist provider identifiers and provider season/stage data before matching by display name. ESPN's event/team IDs and WhoScored's competition/season/stage/team IDs solve the same identity problem; names are useful aliases, never the final key.
3. Treat a stage/group as part of the dataset key. ESPN standings can be grouped under `children`; the analogous WhoScored statistics endpoint is stage-scoped. Aggregating either one without preserving the group/stage would silently mix distinct tables.
4. Use bounded windows and one bulk request where the provider supports it. ESPN's date range plus high limit retrieves a fixture batch in one call. Do not mechanically apply the URL or parameters to WhoScored: its statistics feed has a different contract.
5. Keep a negative capability registry with evidence. A reproducible permanent 400 merits an upstream skip; a 403/429 or connection failure must remain observable and retryable according to its class. Revalidate provider availability periodically because it can change.
6. ESPN cannot replace WhoScored Tier A statistics. The examined scoreboard and standings shapes contain fixtures, scores, table fields, and provider metadata; they do not expose the WhoScored team xG/xGA field set needed by Tier A. ESPN is a useful fixture and identity source, while WhoScored remains the statistics source.

## Update 2026-09-20: scoreboard date ranges are no longer accepted

The range form documented above (`?dates=YYYYMMDD-YYYYMMDD`) now returns HTTP 400 `{"code":400,"message":"Failed to get events endpoint."}`. The failure is not slug-specific: every slug tested failed, including leagues whose standings serve normally (`eng.1`, `eng.2`, `eng.3`, `eng.4`, `esp.1`, `ita.1`). Standings (`/standings`, no parameters) still returned 200, which is why the breakage showed up on the fixture/results path only.

Two forms still work: a single day (`?dates=YYYYMMDD`) and a calendar year (`?dates=YYYY`) — the latter returns a whole year of events in one response (`eng.1`/2026 = 374 events spanning 1 Jan–30 Dec, unplayed fixtures included). `limit` is honoured and `page` is ignored, so `limit` must exceed the busiest measured year (`eng.2`/2026 = 559 events); a lower limit truncates from the start of the year rather than filtering. The adapter now translates every window into one request per calendar year and filters locally. See [`_scoreboard_events`](../../backend/scraper/espn.py).
