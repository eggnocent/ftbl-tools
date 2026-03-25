"""
Sofascore scraper via Playwright.
Menggunakan browser context untuk bypass Cloudflare, lalu ambil data dari
api.sofascore.com menggunakan context.request (cookies dibagi dengan browser).
"""

import asyncio
import json
import logging
from datetime import datetime, date, timedelta
from difflib import SequenceMatcher
from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

# Sofascore tournament IDs
LEAGUES = {
    # England
    "Premier League":   17,
    "Championship":     18,
    "League One":       24,
    "League Two":       25,
    "FA Cup":           19,
    "Carabao Cup":      21,
    # Spain
    "La Liga":          8,
    "La Liga 2":        54,
    "Copa del Rey":     329,
    # Italy
    "Serie A":          23,
    "Serie B":          53,
    "Coppa Italia":     328,
    # Germany
    "Bundesliga":       35,
    "2. Bundesliga":    44,
    "3. Liga":          491,
    "DFB-Pokal":        217,
    # France
    "Ligue 1":          34,
    "Ligue 2":          182,
    "Coupe de France":  335,
    # Netherlands
    "Eredivisie":           37,
    "Eerste Divisie":       131,
    "KNVB Cup":             330,
    # Portugal
    "Primeira Liga":        238,
    "Liga Portugal 2":      239,
    "Taça de Portugal":     336,
    # Turkey
    "Süper Lig":            52,
    "TFF First League":     98,
    "Turkish Cup":          96,
    # Scotland
    "Scottish Premiership": 36,
    "Scottish Championship":206,
    "Scottish Cup":         347,
    "Scottish League Cup":  332,
    # Belgium
    "Pro League":           38,
    "Challenger Pro League":9,
    "Belgian Cup":          326,
    # Russia
    "Russian Premier League":   203,
    "Russian National League":  204,
    "Russian Cup":              91,
    # Greece
    "Super League":             185,
    "Super League 2":           186,
    "Greek Cup":                375,
    # Austria
    "Austrian Bundesliga":      45,
    "Austrian 2. Liga":         135,
    "ÖFB Cup":                  445,
    # Switzerland
    "Swiss Super League":       215,
    "Swiss Challenge League":   216,
    "Swiss Cup":                399,
    # Croatia
    "HNL":                      170,
    "Croatian 1. NL":           724,
    "Croatian Cup":             307,
    # Hungary
    "Hungarian NB I":           187,
    # Brazil
    "Brasileirão Série A":  325,
    "Brasileirão Série B":  390,
    "Copa do Brasil":       373,
    # Argentina
    "Liga Profesional":     155,
    "Primera Nacional":     703,
    "Copa Argentina":       1024,
    # USA
    "MLS":                  242,
    "USL Championship":     13363,
    "US Open Cup":          495,
    # Mexico
    "Liga MX":              352,
    "Liga de Expansión MX": 697,
    # Japan
    "J1 League":            196,
    "J2 League":            402,
    "Emperor's Cup":        323,
    # South Korea
    "K League 1":           410,
    "K League 2":           777,
    "Korean FA Cup":        615,
    # Saudi Arabia
    "Saudi Pro League":     955,
    "Saudi First Division": 2120,
    "King's Cup":           2058,
    # Scandinavia — Denmark
    "Danish Superliga":     39,
    "Danish 1st Division":  47,
    "Danish Cup":           134,
    # Scandinavia — Sweden
    "Allsvenskan":          40,
    "Superettan":           46,
    "Swedish Cup":          80,
    # Scandinavia — Norway
    "Eliteserien":          20,
    "Norwegian 1st Division": 22,
    "Norwegian Cup":        29,
    # Eastern Europe — Poland
    "Ekstraklasa":          202,
    "I Liga":               229,
    "Polish Cup":           281,
    # Eastern Europe — Czech Republic
    "Fortuna Liga":         172,
    "Czech FNL":            205,
    "Czech Cup":            282,
    # Eastern Europe — Romania
    "Romanian Superliga":   152,
    "Liga II":              562,
    "Romanian Cup":         355,
    # Eastern Europe — Serbia
    "SuperLiga":            210,
    "Serbian First League": 721,
    "Serbian Cup":          314,
    # Middle East — UAE
    "Arabian Gulf League":  971,
    "UAE First Division":   10665,
    "UAE League Cup":       1369,
    # Middle East — Qatar
    "Qatar Stars League":   825,
    "Qatar League 2":       20052,
    "Amir Cup":             22412,
    # Middle East — Iran
    "Persian Gulf Pro League": 915,
    "Azadegan League":      11338,
    "Hazfi Cup":            11497,
    # Middle East — Israel
    "Israeli Premier League":   266,
    # China
    "Chinese Super League": 649,
    "China League One":     782,
    "China League Two":     10381,
    "Chinese FA Cup":       882,
    # Australia
    "A-League Men":         136,
    "Australia Cup":        1786,
    # India
    "ISL":                  1900,
    "I-League":             848,
    # Thailand
    "Thai League 1":        1032,
    "Thai League 2":        10511,
    "Thai League 3":        24333,
    "Thai League Cup":      23798,
    # Malaysia & Singapore
    "Malaysian Super League":     1000,
    "Singaporean Premier League": 634,
    # South America — Colombia
    "Liga BetPlay":         11539,
    "Colombian Primera B":  1238,
    "Copa Colombia":        1335,
    # South America — Chile
    "Chilean Primera División": 11653,
    "Chilean Primera B":    1240,
    "Copa Chile":           1221,
    # South America — Uruguay
    "Uruguayan Primera":    278,
    "Uruguayan Segunda":    1908,
    "Copa Uruguay":         18877,
    # South America — Peru
    "Liga 1 Peru":          406,
    "Liga 2 Peru":          10297,
    # South America — Venezuela, Ecuador, Bolivia, Paraguay
    "Venezuelan Primera División":  231,
    "LigaPro Ecuador":              240,
    "Bolivian Liga Profesional":    16368,
    "Paraguayan Primera División":  385,
    # Africa — Egypt
    "Egyptian Premier League": 808,
    "Egypt Cup":            2305,
    # Africa — Morocco
    "Botola Pro":           937,
    "Botola Pro 2":         10554,
    "Throne Cup":           1434,
    # Indonesia
    "Liga 1":           1015,
    "Liga 2":           23229,
    # CONCACAF
    "Concacaf Champions Cup":   1282,
    "Concacaf League":          683,
    # AFC
    "AFC Champions League Elite": 2076,
    # CONMEBOL
    "CONMEBOL Libertadores":    384,
    "CONMEBOL Sudamericana":    480,
    # UEFA Club Competitions
    "Champions League": 7,
    "Europa League":    679,
    "Conference League":17015,
}
REVERSE_LEAGUES = {v: k for k, v in LEAGUES.items()}

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
)
API_BASE = "https://api.sofascore.com/api/v1"


# ─── Playwright helpers ────────────────────────────────────────────────────────

async def _make_browser_context(playwright, warmup_url: str = "https://www.sofascore.com/"):
    """Launch Firefox dan visit sofascore.com untuk dapat CF clearance cookies."""
    browser = await playwright.firefox.launch(headless=True)
    context = await browser.new_context(
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 720},
        locale="en-US",
    )
    page = await context.new_page()
    try:
        await page.goto(warmup_url, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3)  # beri waktu CF cookies settle
    except Exception as e:
        logger.warning(f"Homepage load timeout (non-critical): {e}")
        # Fallback: coba visit halaman lebih ringan
        if warmup_url == "https://www.sofascore.com/":
            try:
                await page.goto("https://www.sofascore.com/football/", wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2)
            except Exception:
                pass
    finally:
        await page.close()
    return browser, context


async def _api_get(context, path: str, retries: int = 3, base_delay: float = 6.0) -> dict | None:
    """API request via Playwright context.request (CF cookies sudah ada). Retry on ECONNRESET."""
    url = f"{API_BASE}{path}"
    for attempt in range(retries):
        try:
            if attempt > 0:
                wait = base_delay * (2 ** (attempt - 1))  # 4s, 8s, 16s
                logger.info(f"[Sofascore] Retry {attempt}/{retries-1} untuk {path} (delay {wait}s)")
                await asyncio.sleep(wait)
            resp = await context.request.get(
                url,
                headers={
                    "Referer": "https://www.sofascore.com/",
                    "Accept": "application/json, text/plain, */*",
                    "Origin": "https://www.sofascore.com",
                },
                timeout=30000,
            )
            if resp.status == 200:
                return await resp.json()
            logger.warning(f"Sofascore API {path} → {resp.status}")
            return None  # non-200 tidak perlu retry
        except Exception as e:
            logger.warning(f"Sofascore API request failed [{path}] attempt {attempt+1}: {e}")
    return None


def _fuzzy(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    ratio = SequenceMatcher(None, a, b).ratio()
    # Bonus jika salah satu mengandung yang lain sebagai substring
    if a in b or b in a:
        ratio = max(ratio, 0.85)
    return ratio


def _match_score(home_team: str, away_team: str, event: dict) -> float:
    h = event.get("homeTeam", {}).get("name", "")
    a = event.get("awayTeam", {}).get("name", "")
    # Coba kedua urutan (ESPN dan Sofascore kadang beda home/away)
    normal  = (_fuzzy(home_team, h) + _fuzzy(away_team, a)) / 2
    swapped = (_fuzzy(away_team, h) + _fuzzy(home_team, a)) / 2
    return max(normal, swapped)


# ─── Event ID Finder ──────────────────────────────────────────────────────────

async def _find_event_id_async(home_team: str, away_team: str, match_date: datetime) -> int | None:
    """Cari Sofascore event ID berdasarkan nama tim + tanggal.
    Coba tanggal utama, lalu hari sebelum/sesudah (timezone offset ESPN vs Sofascore).
    """
    from datetime import timedelta
    from playwright.async_api import async_playwright

    dates_to_try = [
        match_date,
        match_date - timedelta(days=1),
        match_date + timedelta(days=1),
    ]

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            best_score = 0.0
            best_id = None
            best_date = None

            for dt in dates_to_try:
                date_str = dt.strftime("%Y-%m-%d")
                data = await _api_get(context, f"/sport/football/scheduled-events/{date_str}")
                if not data:
                    logger.warning(f"[Sofascore] Tidak dapat data scheduled events untuk {date_str}")
                    continue

                candidates = []
                for event in data.get("events", []):
                    score = _match_score(home_team, away_team, event)
                    h = event.get("homeTeam", {}).get("name", "")
                    a = event.get("awayTeam", {}).get("name", "")
                    candidates.append((score, event.get("id"), h, a))
                    if score > best_score:
                        best_score = score
                        best_id = event.get("id")
                        best_date = date_str

                # Log top 3 kandidat untuk debugging
                top3 = sorted(candidates, reverse=True)[:3]
                logger.info(f"[Sofascore] Top 3 kandidat untuk {date_str}: {[(f'{s:.2f}', h, a) for s, _, h, a in top3]}")

                if best_score >= 0.65:
                    break  # sudah cukup bagus, stop cari tanggal lain

                await asyncio.sleep(1)  # jeda antar request tanggal
        finally:
            await browser.close()

    if best_score >= 0.65 and best_id:
        logger.info(f"[Sofascore] Match ditemukan (score={best_score:.2f}, date={best_date}): event_id={best_id}")
        return best_id

    logger.warning(
        f"[Sofascore] Match tidak ditemukan untuk {home_team} vs {away_team} "
        f"(best_score={best_score:.2f})"
    )
    return None


def find_event_id(home_team: str, away_team: str, match_date: datetime) -> int | None:
    """Sync wrapper untuk _find_event_id_async."""
    return asyncio.run(_find_event_id_async(home_team, away_team, match_date))


# ─── Batch match statistics discovery ────────────────────────────────────────

async def _process_chunk(
    p,
    chunk: list[dict],
    date_cache: dict,
    delay_between: float,
) -> list[dict]:
    """
    Proses satu chunk match dalam satu browser session baru.
    date_cache di-share antar chunk untuk hindari fetch ulang scheduled-events.
    """
    from collections import defaultdict
    from datetime import timedelta

    results = []
    browser, context = await _make_browser_context(p)
    try:
        by_date: dict[str, list] = defaultdict(list)
        for m in chunk:
            date_str = m["match_date"].strftime("%Y-%m-%d")
            by_date[date_str].append(m)

        for date_str, day_matches in sorted(by_date.items()):
            # Fetch scheduled-events untuk tanggal ini + ±1 hari jika belum di-cache
            for d_offset in [0, -1, 1]:
                dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=d_offset)
                ds = dt.strftime("%Y-%m-%d")
                if ds not in date_cache:
                    data = await _api_get(context, f"/sport/football/scheduled-events/{ds}")
                    date_cache[ds] = data.get("events", []) if data else []
                    await asyncio.sleep(delay_between)

            for match in day_matches:
                match_id  = match["match_id"]
                home_team = match["home_team"]
                away_team = match["away_team"]

                best_score = 0.0
                best_id    = None
                for d_offset in [0, -1, 1]:
                    dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=d_offset)
                    ds = dt.strftime("%Y-%m-%d")
                    for event in date_cache.get(ds, []):
                        score = _match_score(home_team, away_team, event)
                        if score > best_score:
                            best_score = score
                            best_id    = event.get("id")
                    if best_score >= 0.65:
                        break

                if best_score < 0.65 or not best_id:
                    logger.warning(
                        f"[BatchStats] event_id tidak ditemukan untuk match_id={match_id} "
                        f"({home_team} vs {away_team}, best_score={best_score:.2f})"
                    )
                    results.append({"match_id": match_id, "event_id": None,
                                    "home_xg": None, "away_xg": None})
                    continue

                logger.info(
                    f"[BatchStats] match_id={match_id} → event_id={best_id} "
                    f"(score={best_score:.2f})"
                )

                # Fetch statistics — /statistics/0 deprecated (404), pakai /statistics
                stat_data = await _api_get(context, f"/event/{best_id}/statistics")
                parsed = _parse_statistics(stat_data or {})

                results.append({
                    "match_id":  match_id,
                    "event_id":  best_id,
                    "home_xg":   parsed.get("home_xg"),
                    "away_xg":   parsed.get("away_xg"),
                    "stats":     parsed,
                })
                await asyncio.sleep(delay_between)
    finally:
        await browser.close()

    return results


async def _batch_fetch_match_stats_async(
    matches: list[dict],
    delay_between: float = 4.0,
    chunk_size: int = 20,
) -> list[dict]:
    """
    Scrape match statistics dalam chunks — restart browser setiap chunk_size match
    untuk hindari Firefox crash ("pipe closed by peer") pada batch besar.

    matches: list of {match_id, home_team, away_team, match_date (datetime)}
    """
    date_cache: dict[str, list] = {}  # shared antar chunk
    all_results = []

    chunks = [matches[i:i + chunk_size] for i in range(0, len(matches), chunk_size)]
    logger.info(f"[BatchStats] {len(matches)} matches → {len(chunks)} chunks (size={chunk_size})")

    async with async_playwright() as p:
        for idx, chunk in enumerate(chunks):
            logger.info(f"[BatchStats] Chunk {idx+1}/{len(chunks)} ({len(chunk)} matches)...")
            try:
                chunk_results = await _process_chunk(p, chunk, date_cache, delay_between)
                all_results.extend(chunk_results)
            except Exception as e:
                logger.error(f"[BatchStats] Chunk {idx+1} error: {e} — skip dan lanjut")
            # Jeda antar chunk agar browser bisa cleanup
            if idx < len(chunks) - 1:
                await asyncio.sleep(5)

    return all_results


def batch_fetch_match_stats(matches: list[dict], delay_between: float = 4.0) -> list[dict]:
    """Sync wrapper untuk _batch_fetch_match_stats_async."""
    return asyncio.run(_batch_fetch_match_stats_async(matches, delay_between))


# ─── Player stats enrichment ──────────────────────────────────────────────────

async def _get_current_season_id(context, tournament_id: int) -> int | None:
    """Ambil season ID terbaru untuk satu liga dari Sofascore."""
    data = await _api_get(context, f"/unique-tournament/{tournament_id}/seasons")
    if data and data.get("seasons"):
        return data["seasons"][0]["id"]
    return None


async def _enrich_missing_players(
    context,
    lineups: dict,
    tournament_id: int,
    season_id: int,
) -> dict:
    """
    Enrich setiap missing player dengan stats musim ini:
    goals, assists, rating, appearances.
    Dijalankan dalam browser session yang sama untuk efisiensi.
    """
    for side in ("home", "away"):
        missing = lineups.get(side, {}).get("missing", [])
        for player in missing:
            pid = player.get("player_id")
            if not pid:
                continue
            await asyncio.sleep(0.3)  # throttle agar tidak kena rate limit
            data = await _api_get(
                context,
                f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
            )
            if not data:
                continue
            s = data.get("statistics", {})
            if s.get("goals") is not None:
                player["goals"] = s["goals"]
            if s.get("goalAssist") is not None:
                player["assists"] = s["goalAssist"]
            if s.get("rating") is not None:
                try:
                    player["rating"] = round(float(s["rating"]), 1)
                except (TypeError, ValueError):
                    pass
            appearances = s.get("appearances") or s.get("matchesPlayed")
            if appearances is not None:
                player["appearances"] = appearances
            logger.info(
                f"[Sofascore] PlayerStats: {player['name']} → "
                f"G:{player.get('goals')} A:{player.get('assists')} "
                f"★{player.get('rating')} ({player.get('appearances')}ap)"
            )
    return lineups


# ─── Combined: find event ID + scrape (satu browser session) ──────────────────

async def _find_and_scrape_async(
    home_team: str,
    away_team: str,
    match_date: datetime,
    known_event_id: int | None = None,
    tournament_id: int | None = None,
) -> tuple[int | None, dict]:
    """
    Satu browser session untuk cari event ID + scrape semua data.
    Menghindari ECONNRESET yang terjadi ketika dua session terpisah
    karena CF cookies belum di-warm-up untuk api.sofascore.com.
    Jika tournament_id disediakan, missing players akan di-enrich dengan season stats.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            # 1. Selalu lakukan satu API call ke scheduled-events dulu untuk warm-up koneksi
            # ke api.sofascore.com, terlepas dari apakah event_id sudah diketahui.
            date_str = (match_date or datetime.utcnow()).strftime("%Y-%m-%d")
            sched_data = await _api_get(context, f"/sport/football/scheduled-events/{date_str}")

            event_id = known_event_id
            found_tournament_id = tournament_id
            best_event = None
            if not event_id:
                # Cari event ID — coba tanggal utama, hari sebelum, hari sesudah
                from datetime import timedelta
                dates_to_try = [match_date or datetime.utcnow()]
                if match_date:
                    dates_to_try += [match_date - timedelta(days=1), match_date + timedelta(days=1)]

                best_score = 0.0
                found_in_date = date_str

                for dt in dates_to_try:
                    dt_str = dt.strftime("%Y-%m-%d")
                    d = sched_data if dt_str == date_str else await _api_get(context, f"/sport/football/scheduled-events/{dt_str}")
                    if not d:
                        continue
                    candidates = []
                    for event in d.get("events", []):
                        h = event.get("homeTeam", {}).get("name", "")
                        a = event.get("awayTeam", {}).get("name", "")
                        score = _match_score(home_team, away_team, event)
                        candidates.append((score, h, a))
                        if score > best_score:
                            best_score = score
                            event_id = event.get("id")
                            best_event = event
                            found_in_date = dt_str
                    top3 = sorted(candidates, reverse=True)[:3]
                    logger.info(f"[Sofascore] Top 3 kandidat {dt_str}: {[(f'{s:.2f}', h, a) for s, h, a in top3]}")
                    if best_score >= 0.65:
                        break
                    await asyncio.sleep(1)

                if best_score >= 0.65 and event_id:
                    logger.info(f"[Sofascore] Match ditemukan (score={best_score:.2f}, date={found_in_date}): event_id={event_id}")
                    # Ekstrak tournament_id dari event jika belum ada
                    if not found_tournament_id and best_event:
                        found_tournament_id = (
                            best_event.get("tournament", {})
                            .get("uniqueTournament", {})
                            .get("id")
                        )
                else:
                    logger.warning(
                        f"[Sofascore] Match tidak ditemukan untuk {home_team} vs {away_team} "
                        f"(best_score={best_score:.2f})"
                    )
                    event_id = None
            elif sched_data:
                # event_id sudah diketahui — cari event di sched_data untuk team IDs + tournament_id
                for event in sched_data.get("events", []):
                    if event.get("id") == event_id:
                        best_event = event
                        if not found_tournament_id:
                            found_tournament_id = (
                                event.get("tournament", {})
                                .get("uniqueTournament", {})
                                .get("id")
                            )
                        break

            if not event_id:
                return None, {}

            # 2. Fetch event detail untuk slug/customId + team IDs (perlu untuk page navigation)
            ev_detail = await _api_get(context, f"/event/{event_id}")
            ev_obj = (ev_detail or {}).get("event") or {}
            slug      = ev_obj.get("slug") or (best_event or {}).get("slug", "match")
            custom_id = ev_obj.get("customId") or (best_event or {}).get("customId", "x")
            if not best_event:
                best_event = ev_obj if ev_obj else None
            home_team_id = (best_event or {}).get("homeTeam", {}).get("id")
            away_team_id = (best_event or {}).get("awayTeam", {}).get("id")
            if not found_tournament_id and best_event:
                found_tournament_id = (
                    best_event.get("tournament", {})
                    .get("uniqueTournament", {})
                    .get("id")
                )

            # 3. API calls for lineups, stats, incidents (paralel dalam sesi yang sama)
            lineups_raw, stats_raw, incidents_raw = await asyncio.gather(
                _api_get(context, f"/event/{event_id}/lineups"),
                _api_get(context, f"/event/{event_id}/statistics"),
                _api_get(context, f"/event/{event_id}/incidents"),
            )

            # 4. Buka page untuk H2H DOM scraping + odds fetch (dalam sesi browser yang sama)
            h2h_agg         = None
            h2h_meeting_ids: list[int] = []
            home_form_ids:   list[int] = []
            away_form_ids:   list[int] = []
            odds_markets:    list[dict] = []

            page = await context.new_page()

            async def on_h2h_response(response):
                nonlocal h2h_agg
                url = response.url
                if f"/event/{event_id}/h2h" not in url or "/events" in url or response.status != 200:
                    return
                try:
                    data = await response.json()
                    h2h_agg = data
                    logger.info(f"[Sofascore H2H] intercepted: teamDuel={data.get('teamDuel')}")
                except Exception as e:
                    logger.warning(f"[Sofascore H2H] intercept parse error: {e}")

            page.on("response", on_h2h_response)

            match_url = f"https://www.sofascore.com/football/match/{slug}/{custom_id}#id:{event_id},tab:matches"
            logger.info(f"[Sofascore] Navigasi ke {match_url}")
            try:
                await page.goto(match_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                logger.warning(f"[Sofascore] page.goto warning (non-fatal): {e}")

            await asyncio.sleep(6)
            try:
                await page.wait_for_selector("#tabpanel-left, #tabpanel-right", timeout=8000)
            except Exception:
                logger.warning("[Sofascore H2H] tabpanel tidak ditemukan dalam 8s")

            def _js_get_ids(panel_js: str, limit: int = 10) -> str:
                return f"""
                    (() => {{
                        const c = {panel_js};
                        if (!c) return [];
                        const ids = [];
                        for (const a of c.querySelectorAll('a[data-id]')) {{
                            const id = parseInt(a.getAttribute('data-id'));
                            if (id && !ids.includes(id)) ids.push(id);
                        }}
                        return ids.slice(0, {limit});
                    }})()
                """

            def _js_click_next(panel_js: str) -> str:
                return f"""
                    (() => {{
                        const c = {panel_js};
                        if (!c) return false;
                        const btns = c.querySelectorAll('button:not([disabled])');
                        if (btns.length > 0) {{ btns[btns.length - 1].click(); return true; }}
                        return false;
                    }})()
                """

            # Step 4a: H2H meetings + home form (tabpanel-left sudah visible)
            h2h_meeting_ids = await page.evaluate("""
                () => {
                    const meetingIds = [];
                    for (const c of document.querySelectorAll('.d_flex.flex-d_column')) {
                        if (c.closest('#tabpanel-left') || c.closest('#tabpanel-right')) continue;
                        for (const a of c.querySelectorAll('a[data-id]')) {
                            const id = parseInt(a.getAttribute('data-id'));
                            if (id && !meetingIds.includes(id)) meetingIds.push(id);
                        }
                        if (meetingIds.length > 0) break;
                    }
                    return meetingIds.slice(0, 10);
                }
            """)
            home_form_ids = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-left')"))
            logger.info(f"[Sofascore H2H] meetings={h2h_meeting_ids} home_form={home_form_ids}")

            next_clicked = await page.evaluate(_js_click_next("document.getElementById('tabpanel-left')"))
            if next_clicked:
                await asyncio.sleep(2)
                home_form_ids2 = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-left')"))
                home_form_ids = list(dict.fromkeys(home_form_ids + home_form_ids2))

            # Step 4b: klik tab away → ambil tabpanel-right
            tab_clicked = await page.evaluate("""
                () => {
                    const tab = document.querySelector('[aria-controls="tabpanel-right"]');
                    if (tab) { tab.click(); return 'aria-controls'; }
                    const tabs = document.querySelectorAll('[role="tab"]');
                    if (tabs.length >= 2) { tabs[1].click(); return 'role-tab-1'; }
                    return null;
                }
            """)
            if tab_clicked:
                await asyncio.sleep(3)
            away_form_ids = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-right')"))
            next_clicked = await page.evaluate(_js_click_next("document.getElementById('tabpanel-right')"))
            if next_clicked:
                await asyncio.sleep(2)
                away_form_ids2 = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-right')"))
                away_form_ids = list(dict.fromkeys(away_form_ids + away_form_ids2))
            logger.info(f"[Sofascore H2H] away_form={away_form_ids}")

            # Step 4c: Fetch odds via page.evaluate (CF bypass — fetch dari dalam browser)
            odds_url = f"https://www.sofascore.com/api/v1/event/{event_id}/odds/1/all"
            try:
                odds_data = await page.evaluate(f"""
                    async () => {{
                        try {{
                            const r = await fetch("{odds_url}", {{
                                headers: {{ "Accept": "application/json" }},
                                credentials: "include"
                            }});
                            if (!r.ok) return {{ _status: r.status }};
                            return await r.json();
                        }} catch(e) {{
                            return {{ _error: e.message }};
                        }}
                    }}
                """)
                if odds_data and "_status" not in odds_data and "_error" not in odds_data:
                    from backend.scraper.sofascore_odds import _parse_markets
                    odds_markets = _parse_markets(odds_data, event_id)
                    logger.info(f"[Sofascore] Odds fetched: {len(odds_markets)} markets")
                else:
                    err = (odds_data or {}).get("_status") or (odds_data or {}).get("_error", "unknown")
                    logger.warning(f"[Sofascore] Odds fetch failed: {err}")
            except Exception as e:
                logger.warning(f"[Sofascore] Odds fetch error (non-fatal): {e}")

            await page.close()

            # Step 4d: Fetch detail semua event IDs dari DOM
            all_ids = list(set(h2h_meeting_ids + home_form_ids + away_form_ids))
            id_to_event: dict = {}
            if all_ids:
                async def fetch_event(eid):
                    data = await _api_get(context, f"/event/{eid}")
                    ev = (data or {}).get("event")
                    return (eid, ev)
                results = await asyncio.gather(*[fetch_event(eid) for eid in all_ids])
                id_to_event = {eid: ev for eid, ev in results if ev}
                logger.info(f"[Sofascore H2H] fetched {len(id_to_event)} events dari DOM IDs")

            def is_finished(ev: dict) -> bool:
                return ev.get("homeScore", {}).get("current") is not None

            def is_h2h_match(ev: dict) -> bool:
                team_ids = {ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id")}
                return {home_team_id, away_team_id} == team_ids

            h2h_meetings_fetched = [
                id_to_event[i] for i in h2h_meeting_ids
                if i in id_to_event and is_finished(id_to_event[i]) and is_h2h_match(id_to_event[i])
            ][:5]
            home_form_fetched = [
                id_to_event[i] for i in home_form_ids
                if i in id_to_event and is_finished(id_to_event[i])
            ][:5]
            away_form_fetched = [
                id_to_event[i] for i in away_form_ids
                if i in id_to_event and is_finished(id_to_event[i])
            ][:5]

            # Fallback H2H meetings jika DOM tidak memberi data
            if not h2h_meetings_fetched and home_team_id and away_team_id:
                logger.info("[Sofascore H2H] meetings kosong → fallback team events API")
                home_evs_raw = await _api_get(context, f"/team/{home_team_id}/events/last/0")
                home_evs = (home_evs_raw or {}).get("events", [])
                meetings = [
                    ev for ev in home_evs
                    if away_team_id in (ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id"))
                ]
                if len(meetings) < 5:
                    home_p1 = ((await _api_get(context, f"/team/{home_team_id}/events/last/1")) or {}).get("events", [])
                    extra = [ev for ev in home_p1 if away_team_id in (ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id"))]
                    meetings = (meetings + extra)[:5]
                h2h_meetings_fetched = meetings
                logger.info(f"[Sofascore H2H] fallback meetings={len(meetings)}")

            # Fallback form jika DOM tidak memberi data
            if not home_form_fetched and h2h_agg:
                home_form_fetched = h2h_agg.get("previousEventHomeTeam", [])
            if not away_form_fetched and h2h_agg:
                away_form_fetched = h2h_agg.get("previousEventAwayTeam", [])

            if h2h_agg is None:
                h2h_agg = {}
            h2h_agg["previousEventHomeTeam"] = home_form_fetched[:5]
            h2h_agg["previousEventAwayTeam"] = away_form_fetched[:5]

            lineups_parsed = _parse_lineups(lineups_raw or {})

            # 5. Enrich missing players dengan season stats (goals, assists, rating)
            if found_tournament_id:
                try:
                    season_id = await _get_current_season_id(context, found_tournament_id)
                    if season_id:
                        total_missing = sum(
                            len(lineups_parsed.get(s, {}).get("missing", []))
                            for s in ("home", "away")
                        )
                        logger.info(
                            f"[Sofascore] Enriching {total_missing} missing players "
                            f"(tournament={found_tournament_id}, season={season_id})"
                        )
                        lineups_parsed = await _enrich_missing_players(
                            context, lineups_parsed, found_tournament_id, season_id
                        )
                except Exception as e:
                    logger.warning(f"[Sofascore] Player stats enrichment failed (non-critical): {e}")

        finally:
            await browser.close()

    match_data = {
        "lineups":    lineups_parsed,
        "statistics": _parse_statistics(stats_raw or {}),
        "h2h":        _parse_h2h(h2h_agg or {}, {"events": h2h_meetings_fetched[:5]}),
        "incidents":  _parse_incidents(incidents_raw or {}),
        "odds":       odds_markets,
    }
    return event_id, match_data


def find_and_scrape(
    home_team: str,
    away_team: str,
    match_date: datetime,
    known_event_id: int | None = None,
    tournament_id: int | None = None,
) -> tuple[int | None, dict]:
    """Sync wrapper untuk _find_and_scrape_async."""
    return asyncio.run(_find_and_scrape_async(
        home_team, away_team, match_date, known_event_id, tournament_id
    ))


# ─── League Fixtures Scraper ──────────────────────────────────────────────────

_STATUS_MAP = {
    "notstarted": "scheduled",
    "inprogress":  "live",
    "finished":    "finished",
    "postponed":   "postponed",
    "canceled":    "cancelled",
    "cancelled":   "cancelled",
}


def _parse_event_fixture(event: dict, league_name: str) -> dict | None:
    """Parse satu event Sofascore menjadi dict fixture standar."""
    try:
        ts = event.get("startTimestamp")
        if not ts:
            return None
        match_date = datetime.utcfromtimestamp(ts)
        raw_status = event.get("status", {}).get("type", "notstarted")
        status = _STATUS_MAP.get(raw_status, "scheduled")
        home_score = event.get("homeScore", {}).get("current")
        away_score = event.get("awayScore", {}).get("current")
        tid = event.get("tournament", {}).get("uniqueTournament", {}).get("id")
        season = event.get("season", {}).get("name", "")
        return {
            "sofascore_id": event["id"],
            "home_team":    event["homeTeam"]["name"],
            "away_team":    event["awayTeam"]["name"],
            "match_date":   match_date,
            "league":       league_name,
            "league_id":    str(tid) if tid else "",
            "season":       season,
            "status":       status,
            "home_score":   home_score,
            "away_score":   away_score,
        }
    except (KeyError, TypeError) as e:
        logger.warning(f"[Sofascore] Gagal parse event: {e} — {event.get('id')}")
        return None


async def _scrape_league_fixtures_async(
    league_name: str,
    days_ahead: int = 14,
    days_back: int = 60,
) -> list[dict]:
    """
    Ambil upcoming fixtures + past results untuk satu liga dari Sofascore.
    Menggunakan endpoint /unique-tournament/{tid}/season/{sid}/events/next/{page}
    dan /unique-tournament/{tid}/season/{sid}/events/last/{page}.
    """
    tid = LEAGUES.get(league_name)
    if not tid:
        logger.error(f"[Sofascore] League '{league_name}' tidak ditemukan di LEAGUES")
        return []

    cutoff_future = datetime.utcnow() + timedelta(days=days_ahead)
    cutoff_past   = datetime.utcnow() - timedelta(days=days_back)
    results: list[dict] = []

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            # 1. Get season ID
            sid = await _get_current_season_id(context, tid)
            if not sid:
                logger.error(f"[Sofascore] Gagal get season ID untuk {league_name} (tid={tid})")
                return []
            logger.info(f"[Sofascore] {league_name}: tid={tid}, sid={sid}")

            # 2. Upcoming events (next pages)
            page_idx = 0
            while True:
                data = await _api_get(context, f"/unique-tournament/{tid}/season/{sid}/events/next/{page_idx}")
                if not data:
                    break
                events = data.get("events", [])
                if not events:
                    break
                for ev in events:
                    f = _parse_event_fixture(ev, league_name)
                    if f and f["match_date"] <= cutoff_future:
                        results.append(f)
                # Cek apakah semua event di halaman ini masih dalam rentang
                last_ts = events[-1].get("startTimestamp", 0)
                last_dt = datetime.utcfromtimestamp(last_ts) if last_ts else datetime.utcnow()
                if last_dt > cutoff_future or not data.get("hasNextPage", False):
                    break
                page_idx += 1
                await asyncio.sleep(0.5)

            # 3. Past results (last pages)
            page_idx = 0
            while True:
                data = await _api_get(context, f"/unique-tournament/{tid}/season/{sid}/events/last/{page_idx}")
                if not data:
                    break
                events = data.get("events", [])
                if not events:
                    break
                for ev in events:
                    f = _parse_event_fixture(ev, league_name)
                    if f and f["match_date"] >= cutoff_past:
                        results.append(f)
                # Events di-return terbalik (terbaru dulu), stop jika sudah melewati cutoff_past
                last_ts = events[-1].get("startTimestamp", 0)
                last_dt = datetime.utcfromtimestamp(last_ts) if last_ts else datetime.utcnow()
                if last_dt < cutoff_past or not data.get("hasNextPage", False):
                    break
                page_idx += 1
                await asyncio.sleep(0.5)

        finally:
            await browser.close()

    logger.info(f"[Sofascore] {league_name}: {len(results)} fixtures ditemukan")
    return results


def scrape_league_fixtures(
    league_name: str,
    days_ahead: int = 14,
    days_back: int = 60,
) -> list[dict]:
    """Sync wrapper untuk _scrape_league_fixtures_async."""
    return asyncio.run(_scrape_league_fixtures_async(league_name, days_ahead, days_back))


# ─── Match Data Scraper ────────────────────────────────────────────────────────

async def _scrape_match_data_async(event_id: int) -> dict:
    """
    Scrape lineups, statistics, H2H dari Sofascore via Playwright.
    Returns dict dengan keys: lineups, statistics, h2h.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            lineups_raw   = await _api_get(context, f"/event/{event_id}/lineups")
            # statistics: /statistics/0 deprecated (404), pakai /statistics
            stats_raw     = await _api_get(context, f"/event/{event_id}/statistics")
            # h2h: aggregate summary + match events (events bisa 404 untuk match lama)
            h2h_agg       = await _api_get(context, f"/event/{event_id}/h2h")
            h2h_events    = await _api_get(context, f"/event/{event_id}/h2h/events")
            incidents_raw = await _api_get(context, f"/event/{event_id}/incidents")

            # Fallback: jika /h2h/events 404 atau kosong, build dari team last-events
            # Butuh team IDs dari event data
            event_raw = await _api_get(context, f"/event/{event_id}")
            ev_obj = (event_raw or {}).get("event", {})
            home_team_id = ev_obj.get("homeTeam", {}).get("id") if ev_obj else None
            away_team_id = ev_obj.get("awayTeam", {}).get("id") if ev_obj else None
            has_h2h_events = h2h_events and h2h_events.get("events")
            has_prev_form  = h2h_agg and (h2h_agg.get("previousEventHomeTeam") or h2h_agg.get("previousEventAwayTeam"))
            if (not has_h2h_events or not has_prev_form) and home_team_id and away_team_id:
                logger.info(f"[Sofascore] /h2h/events unavailable — building H2H from team events (home={home_team_id}, away={away_team_id})")
                home_evs_raw, away_evs_raw = await asyncio.gather(
                    _api_get(context, f"/team/{home_team_id}/events/last/0"),
                    _api_get(context, f"/team/{away_team_id}/events/last/0"),
                )
                home_evs = (home_evs_raw or {}).get("events", [])
                away_evs = (away_evs_raw or {}).get("events", [])
                if not has_h2h_events:
                    h2h_meeting_events = [
                        ev for ev in home_evs
                        if away_team_id in (
                            ev.get("homeTeam", {}).get("id"),
                            ev.get("awayTeam", {}).get("id"),
                        )
                    ][:5]
                    h2h_events = {"events": h2h_meeting_events}
                    logger.info(f"[Sofascore] Built {len(h2h_meeting_events)} H2H meetings from team events")
                if not has_prev_form:
                    if h2h_agg is None:
                        h2h_agg = {}
                    h2h_agg["previousEventHomeTeam"] = home_evs[:5]
                    h2h_agg["previousEventAwayTeam"] = away_evs[:5]
        finally:
            await browser.close()

    return {
        "lineups":    _parse_lineups(lineups_raw or {}),
        "statistics": _parse_statistics(stats_raw or {}),
        "h2h":        _parse_h2h(h2h_agg or {}, h2h_events or {}),
        "incidents":  _parse_incidents(incidents_raw or {}),
    }


def scrape_match_data(event_id: int) -> dict:
    """Sync wrapper untuk _scrape_match_data_async."""
    return asyncio.run(_scrape_match_data_async(event_id))



async def _scrape_h2h_async(event_id: int) -> dict:
    """
    Scrape H2H data dari halaman Sofascore tab:matches.
    DOM structure Sofascore:
      - class="d_flex flex-d_column" (container H2H meetings antar kedua tim)
      - id="tabpanel-left"  (5 pertandingan terakhir home team)
      - id="tabpanel-right" (5 pertandingan terakhir away team)
    """
    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            # Dapatkan slug + customId + team IDs dari event API
            ev_raw = await _api_get(context, f"/event/{event_id}")
            ev_obj = (ev_raw or {}).get("event") or {}
            slug         = ev_obj.get("slug", "match")
            custom_id    = ev_obj.get("customId", "x")
            home_team_id = ev_obj.get("homeTeam", {}).get("id")
            away_team_id = ev_obj.get("awayTeam", {}).get("id")
            logger.info(f"[Sofascore H2H] event={event_id} slug={slug}/{custom_id} home={home_team_id} away={away_team_id}")

            h2h_agg          = None
            h2h_meeting_ids  = []
            home_form_ids    = []
            away_form_ids    = []
            home_form_events = []
            away_form_events = []

            page = await context.new_page()

            # Intercept API responses untuk aggregate h2h (W/D/L record)
            async def on_response(response):
                nonlocal h2h_agg, home_form_events, away_form_events
                url = response.url
                if f"/event/{event_id}/h2h" not in url or "/events" in url or response.status != 200:
                    return
                try:
                    data = await response.json()
                    h2h_agg          = data
                    home_form_events = data.get("previousEventHomeTeam", [])
                    away_form_events = data.get("previousEventAwayTeam", [])
                    logger.info(f"[Sofascore H2H] intercepted /h2h → teamDuel={data.get('teamDuel')} prevHome={len(home_form_events)} prevAway={len(away_form_events)}")
                except Exception as e:
                    logger.warning(f"[Sofascore H2H] parse /h2h response error: {e}")

            page.on("response", on_response)

            # Navigasi ke match page dengan tab:matches
            match_url = f"https://www.sofascore.com/football/match/{slug}/{custom_id}#id:{event_id},tab:matches"
            logger.info(f"[Sofascore H2H] navigasi ke {match_url}")
            try:
                await page.goto(match_url, wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                logger.warning(f"[Sofascore H2H] goto warning (non-fatal): {e}")

            # Tunggu render selesai — kedua tabpanel sudah ada di DOM tanpa perlu klik tab
            await asyncio.sleep(6)
            try:
                await page.wait_for_selector("#tabpanel-left, #tabpanel-right", timeout=8000)
            except Exception:
                logger.warning("[Sofascore H2H] tabpanel tidak ditemukan dalam 8s")

            # Ekstrak semua data sekaligus via page.evaluate
            # Sofascore menyimpan event ID di atribut data-id pada <a> tag
            def _js_get_ids(panel_js: str, limit: int = 10) -> str:
                """Inline helper: JS expression untuk ambil data-id dari panel."""
                return f"""
                    (() => {{
                        const c = {panel_js};
                        if (!c) return [];
                        const ids = [];
                        for (const a of c.querySelectorAll('a[data-id]')) {{
                            const id = parseInt(a.getAttribute('data-id'));
                            if (id && !ids.includes(id)) ids.push(id);
                        }}
                        return ids.slice(0, {limit});
                    }})()
                """

            def _js_click_next(panel_js: str) -> str:
                """Inline helper: JS untuk klik next button di dalam panel."""
                return f"""
                    (() => {{
                        const c = {panel_js};
                        if (!c) return false;
                        // Next button: button:not([disabled]) terakhir di pagination area
                        const btns = c.querySelectorAll('button:not([disabled])');
                        if (btns.length > 0) {{ btns[btns.length - 1].click(); return true; }}
                        return false;
                    }})()
                """

            # Step 1: H2H meetings + home form (sudah visible)
            h2h_meeting_ids = await page.evaluate("""
                () => {
                    const meetingIds = [];
                    for (const c of document.querySelectorAll('.d_flex.flex-d_column')) {
                        if (c.closest('#tabpanel-left') || c.closest('#tabpanel-right')) continue;
                        for (const a of c.querySelectorAll('a[data-id]')) {
                            const id = parseInt(a.getAttribute('data-id'));
                            if (id && !meetingIds.includes(id)) meetingIds.push(id);
                        }
                        if (meetingIds.length > 0) break;
                    }
                    return meetingIds.slice(0, 10);
                }
            """)
            home_form_ids = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-left')"))
            logger.info(f"[Sofascore H2H] Step1 — meetings={h2h_meeting_ids} home_form={home_form_ids}")

            # Step 1b: klik next di home panel → ambil batch ke-2
            next_clicked = await page.evaluate(_js_click_next("document.getElementById('tabpanel-left')"))
            if next_clicked:
                await asyncio.sleep(2)
                home_form_ids2 = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-left')"))
                home_form_ids = list(dict.fromkeys(home_form_ids + home_form_ids2))  # dedup, preserve order
                logger.info(f"[Sofascore H2H] Home next page — home_form={home_form_ids}")

            # Step 2: klik tab away → ambil #tabpanel-right
            tab_clicked = await page.evaluate("""
                () => {
                    const tab = document.querySelector('[aria-controls="tabpanel-right"]');
                    if (tab) { tab.click(); return 'aria-controls'; }
                    const tabs = document.querySelectorAll('[role="tab"]');
                    if (tabs.length >= 2) { tabs[1].click(); return 'role-tab-1'; }
                    return null;
                }
            """)
            logger.info(f"[Sofascore H2H] klik tab away: {tab_clicked}")
            if tab_clicked:
                await asyncio.sleep(3)

            away_form_ids = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-right')"))
            logger.info(f"[Sofascore H2H] Step2 — away_form={away_form_ids}")

            # Step 2b: klik next di away panel → ambil batch ke-2
            next_clicked = await page.evaluate(_js_click_next("document.getElementById('tabpanel-right')"))
            if next_clicked:
                await asyncio.sleep(2)
                away_form_ids2 = await page.evaluate(_js_get_ids("document.getElementById('tabpanel-right')"))
                away_form_ids = list(dict.fromkeys(away_form_ids + away_form_ids2))
                logger.info(f"[Sofascore H2H] Away next page — away_form={away_form_ids}")

            await page.close()

            # Fetch detail semua event IDs yang didapat dari DOM
            all_ids = list(set(h2h_meeting_ids + home_form_ids + away_form_ids))
            id_to_event: dict = {}
            if all_ids:
                async def fetch_event(eid):
                    data = await _api_get(context, f"/event/{eid}")
                    ev = (data or {}).get("event")
                    return (eid, ev)
                results = await asyncio.gather(*[fetch_event(eid) for eid in all_ids])
                id_to_event = {eid: ev for eid, ev in results if ev}
                logger.info(f"[Sofascore H2H] fetched {len(id_to_event)} events dari DOM IDs")

            def is_finished(ev: dict) -> bool:
                return ev.get("homeScore", {}).get("current") is not None

            def is_h2h(ev: dict) -> bool:
                """True jika match adalah pertemuan antara home_team_id dan away_team_id."""
                team_ids = {ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id")}
                return {home_team_id, away_team_id} == team_ids

            h2h_meetings_fetched = [
                id_to_event[i] for i in h2h_meeting_ids
                if i in id_to_event and is_finished(id_to_event[i]) and is_h2h(id_to_event[i])
            ][:5]
            home_form_fetched    = [id_to_event[i] for i in home_form_ids if i in id_to_event and is_finished(id_to_event[i])][:5]
            away_form_fetched    = [id_to_event[i] for i in away_form_ids if i in id_to_event and is_finished(id_to_event[i])][:5]

            # Fallback untuk home/away form jika DOM tidak beri data
            if not home_form_fetched and home_form_events:
                home_form_fetched = home_form_events
            if not away_form_fetched and away_form_events:
                away_form_fetched = away_form_events

            # Fallback H2H meetings dari team events jika DOM tidak beri data
            if not h2h_meetings_fetched and home_team_id and away_team_id:
                logger.info("[Sofascore H2H] H2H meetings kosong → fallback team events API")
                home_evs_raw = await _api_get(context, f"/team/{home_team_id}/events/last/0")
                home_evs = (home_evs_raw or {}).get("events", [])
                meetings = [
                    ev for ev in home_evs
                    if away_team_id in (ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id"))
                ]
                if len(meetings) < 5:
                    home_p1 = ((await _api_get(context, f"/team/{home_team_id}/events/last/1")) or {}).get("events", [])
                    extra = [ev for ev in home_p1 if away_team_id in (ev.get("homeTeam", {}).get("id"), ev.get("awayTeam", {}).get("id"))]
                    meetings = (meetings + extra)[:5]
                h2h_meetings_fetched = meetings
                logger.info(f"[Sofascore H2H] fallback meetings={len(meetings)}")

            # Rakitkan h2h_agg
            if h2h_agg is None:
                h2h_agg = {}
            h2h_agg["previousEventHomeTeam"] = home_form_fetched[:5]
            h2h_agg["previousEventAwayTeam"] = away_form_fetched[:5]

        finally:
            await browser.close()

    return _parse_h2h(h2h_agg, {"events": h2h_meetings_fetched[:5]})


def scrape_h2h(event_id: int) -> dict:
    """Sync wrapper untuk _scrape_h2h_async."""
    return asyncio.run(_scrape_h2h_async(event_id))


# ─── Data Parsers ──────────────────────────────────────────────────────────────

def _parse_lineups(data: dict) -> dict:
    """Parse lineup response → {home: {formation, starting, missing}, away: {...}}"""
    result = {}
    for side in ("home", "away"):
        side_data = data.get(side, {})
        players = side_data.get("players", [])

        starting = []
        bench = []
        for p in players:
            player = p.get("player", {})
            entry = {
                "name":      player.get("name", ""),
                "position":  p.get("position", player.get("position", "")),
                "number":    p.get("shirtNumber"),
                "player_id": player.get("id"),   # needed for player stats scraping
            }
            # Rating hanya ada untuk pertandingan yang sudah selesai
            rating = (p.get("statistics") or {}).get("rating")
            if rating:
                entry["rating"] = round(float(rating), 1)

            if p.get("substitute", False):
                bench.append(entry)
            else:
                starting.append(entry)

        missing = []
        for mp in side_data.get("missingPlayers", []):
            player = mp.get("player", {})
            missing.append({
                "name":      player.get("name", ""),
                "player_id": player.get("id"),          # needed for stats enrichment
                "type":      mp.get("type", "unknown"), # injury / suspension / doubt
                "reason":    mp.get("participationStatus", ""),
            })

        result[side] = {
            "formation": side_data.get("formation"),
            "starting":  starting,
            "bench":     bench,
            "missing":   missing,
            "manager":   (side_data.get("supportStaff") or [{}])[0].get("name") if side_data.get("supportStaff") else None,
        }
    return result


def _parse_statistics(data: dict) -> dict:
    """Parse statistics response → flat dict {home_possession, away_shots, ...}"""
    stats = {}
    stat_map = {
        "Ball possession":      "possession",
        "Total shots":          "shots",
        "Shots on target":      "shots_on_target",
        "Corner kicks":         "corners",
        "Yellow cards":         "yellow_cards",
        "Red cards":            "red_cards",
        "Expected goals":       "xg",
        "Big chances":          "big_chances",
        "Tackles":              "tackles",
        "Fouls":                "fouls",
        "Total passes":         "passes",
        "Accurate passes (%)":  "pass_accuracy",
    }

    for group in data.get("statistics", []):
        if group.get("period") != "ALL":
            continue
        for g in group.get("groups", []):
            for item in g.get("statisticsItems", []):
                key = stat_map.get(item.get("name", ""))
                if not key:
                    continue
                stats[f"home_{key}"] = _parse_stat_val(item.get("homeValue") or item.get("home"))
                stats[f"away_{key}"] = _parse_stat_val(item.get("awayValue") or item.get("away"))
    return stats


def _parse_h2h(agg_data: dict, events_data: dict) -> dict:
    """
    Parse H2H data:
    - agg_data: dari /h2h → {teamDuel, previousEventHomeTeam, previousEventAwayTeam}
    - events_data: dari /h2h/events → {events: [...]} (H2H meetings)
    """
    team_duel = agg_data.get("teamDuel") or {}
    result = {
        "home_wins": team_duel.get("homeWins", 0),
        "away_wins": team_duel.get("awayWins", 0),
        "draws":     team_duel.get("draws", 0),
        "events":    [],
        "home_form": [],
        "away_form": [],
    }

    def _parse_event(event: dict) -> dict:
        home_obj = event.get("homeTeam", {})
        away_obj = event.get("awayTeam", {})
        ts       = event.get("startTimestamp")
        tourn    = event.get("tournament", {})
        return {
            "home_team":  home_obj.get("name", ""),
            "away_team":  away_obj.get("name", ""),
            "home_score": event.get("homeScore", {}).get("current"),
            "away_score": event.get("awayScore", {}).get("current"),
            "match_date": datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None,
            "competition": tourn.get("name", ""),
        }

    for event in events_data.get("events", [])[:5]:
        result["events"].append(_parse_event(event))

    for event in agg_data.get("previousEventHomeTeam", [])[:5]:
        result["home_form"].append(_parse_event(event))

    for event in agg_data.get("previousEventAwayTeam", [])[:5]:
        result["away_form"].append(_parse_event(event))

    return result


def _parse_incidents(data: dict) -> dict:
    """Parse incidents → goals, red_cards list."""
    goals = []
    reds = []
    for inc in data.get("incidents", []):
        inc_type = inc.get("incidentType", "")
        if inc_type == "goal":
            goals.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
        elif inc_type == "card" and inc.get("incidentClass") == "red":
            reds.append({
                "team":   "home" if inc.get("isHome") else "away",
                "player": (inc.get("player") or {}).get("name", ""),
                "minute": inc.get("time"),
            })
    return {"goals": goals, "red_cards": reds}


def _parse_stat_val(val):
    if val is None:
        return None
    try:
        v = str(val).replace("%", "").strip()
        f = float(v)
        return int(f) if f == int(f) else f
    except (ValueError, TypeError):
        return None


# ─── Squad Player Stats (Fallback dari WhoScored) ─────────────────────────────

async def _scrape_squad_player_stats_async(
    player_ids: list[int],
    tournament_id: int,
    season_id: int,
    team_name: str = "",
) -> list[dict]:
    """
    Scrape extended stats per pemain dari Sofascore.
    Dipakai sebagai fallback jika WhoScored gagal.
    Returns list of player stat dicts siap upsert ke PlayerStats table.
    """
    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            results = []
            for pid in player_ids:
                await asyncio.sleep(0.5)
                data = await _api_get(
                    context,
                    f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
                )
                if not data:
                    logger.debug(f"[Sofascore] No stats for player_id={pid}")
                    continue

                s = data.get("statistics", {})
                pinfo = data.get("player", {})
                name = pinfo.get("name", "") or pinfo.get("shortName", "")
                if not name:
                    continue

                def _f(key):
                    v = s.get(key)
                    if v is None:
                        return None
                    try:
                        return round(float(v), 3)
                    except (TypeError, ValueError):
                        return None

                def _i(key):
                    v = s.get(key)
                    if v is None:
                        return None
                    try:
                        return int(float(v))
                    except (TypeError, ValueError):
                        return None

                apps = _i("appearances") or _i("matchesPlayed") or 0
                mins = _i("minutesPlayed")

                def _pg(key):
                    """Per-game value: divide total by appearances."""
                    v = _f(key)
                    if v is None or not apps:
                        return None
                    return round(v / apps, 3)

                result = {
                    "player_id":    pid,
                    "player_name":  name,
                    "team_name":    team_name,
                    "position":     pinfo.get("position") or pinfo.get("positionCategory"),
                    "age":          pinfo.get("age"),
                    "appearances":  apps,
                    "minutes":      mins,
                    "goals":        _f("goals"),
                    "assists":      _f("goalAssist"),
                    "yellow_cards": _f("yellowCards"),
                    "red_cards":    _f("redCards"),
                    "avg_rating":   _f("rating"),
                    # Per-game stats
                    "shots_pg":          _pg("totalScoringAtt") or _pg("shots"),
                    "shots_on_target_pg": _pg("ontargetScoringAtt") or _pg("shotsOnTarget"),
                    "key_passes_pg":     _pg("keyPass") or _pg("totalKeyPasses"),
                    "dribbles_pg":       _pg("wonContest") or _pg("dribbles"),
                    "tackles_pg":        _pg("totalTackle") or _pg("tackles"),
                    "interceptions_pg":  _pg("interceptionAll") or _pg("interceptions"),
                    "clearances_pg":     _pg("totalClearance") or _pg("clearances"),
                    "aerial_won_pg":     _pg("aerialWon"),
                    "aerial_won_pct":    _f("aerialWonPercentage"),
                    "passes_pg":         _pg("totalPass") or _pg("passes"),
                    "pass_accuracy":     _f("accuratePassesPercentage") or _f("passSuccess"),
                    "long_balls_pg":     _pg("accurateLongBalls"),
                    "big_chances_created_pg": _pg("bigChanceCreated"),
                    "offsides_pg":       _pg("offsideGiven"),
                    "fouls_pg":          _pg("foulsCommitted") or _pg("totalFoulsConceded"),
                    "xg_total":          _f("expectedGoals"),
                    "xa_total":          _f("expectedAssists"),
                    "xg_pg":             _pg("expectedGoals"),
                    "xa_pg":             _pg("expectedAssists"),
                }

                results.append(result)
                logger.info(
                    f"[Sofascore] PlayerStats: {name} (id={pid}) | "
                    f"G={result['goals']} A={result['assists']} "
                    f"Rating={result['avg_rating']} Apps={apps}"
                )

        finally:
            await browser.close()

    return results


def scrape_squad_player_stats(
    player_ids: list[int],
    tournament_id: int,
    season_id: int,
    team_name: str = "",
) -> list[dict]:
    """Sync wrapper untuk _scrape_squad_player_stats_async."""
    return asyncio.run(
        _scrape_squad_player_stats_async(player_ids, tournament_id, season_id, team_name)
    )


async def _get_season_id_standalone(tournament_id: int) -> int | None:
    """Get current season ID untuk tournament — standalone (own browser session)."""
    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            return await _get_current_season_id(context, tournament_id)
        finally:
            await browser.close()


def get_season_id(tournament_id: int) -> int | None:
    """Sync wrapper untuk get season ID."""
    return asyncio.run(_get_season_id_standalone(tournament_id))


# ─── Team Player Stats (tanpa lineup, langsung dari Sofascore team page) ──────

async def _scrape_team_player_stats_by_name_async(
    team_name: str,
    tournament_id: int,
) -> list[dict]:
    """
    Scrape player season stats dari Sofascore berdasarkan nama tim + tournament.
    Tidak butuh lineup — auto-discover team ID via API.
    Dipakai sebagai fallback WhoScored untuk tim kecil.
    Returns list of player dicts (format sama dengan scrape_squad_player_stats).
    """
    from difflib import SequenceMatcher

    def _sim(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()

    async with async_playwright() as p:
        browser, context = await _make_browser_context(p)
        try:
            # 1. Season aktif
            season_id = await _get_current_season_id(context, tournament_id)
            if not season_id:
                logger.warning(f"[SofaPlayer] Tidak dapat season_id untuk tournament {tournament_id}")
                return []

            # 2. Cari team_id via daftar tim di liga
            teams_data = await _api_get(
                context,
                f"/unique-tournament/{tournament_id}/season/{season_id}/teams",
            )
            if not teams_data:
                return []

            teams = teams_data.get("teams", [])
            best_id, best_score, best_name = None, 0.0, ""
            for t in teams:
                sc = _sim(t.get("name", ""), team_name)
                if sc > best_score:
                    best_score, best_id, best_name = sc, t.get("id"), t.get("name", "")

            if not best_id or best_score < 0.5:
                logger.warning(
                    f"[SofaPlayer] Tim '{team_name}' tidak ditemukan di tournament {tournament_id} "
                    f"(best='{best_name}' score={best_score:.2f})"
                )
                return []

            logger.info(
                f"[SofaPlayer] '{team_name}' → '{best_name}' (id={best_id}, score={best_score:.2f})"
            )

            # 3. Daftar pemain tim
            squad_data = await _api_get(context, f"/team/{best_id}/players")
            if not squad_data:
                logger.warning(f"[SofaPlayer] /team/{best_id}/players tidak ada data")
                return []

            player_entries = squad_data.get("players", [])
            player_ids = []
            for entry in player_entries:
                pid = (entry.get("player") or {}).get("id")
                if pid:
                    player_ids.append(pid)

            if not player_ids:
                logger.warning(f"[SofaPlayer] Tidak ada player ID dari squad data")
                return []

            logger.info(
                f"[SofaPlayer] {len(player_ids)} pemain ditemukan untuk '{best_name}' "
                f"(tournament={tournament_id}, season={season_id})"
            )

            # 4. Fetch stats per pemain (reuse logika _scrape_squad_player_stats_async)
            results = []
            for pid in player_ids:
                await asyncio.sleep(0.4)
                data = await _api_get(
                    context,
                    f"/player/{pid}/unique-tournament/{tournament_id}/season/{season_id}/statistics/overall",
                )
                if not data:
                    logger.debug(f"[SofaPlayer] No stats for player_id={pid}")
                    continue

                s     = data.get("statistics", {})
                pinfo = data.get("player", {})
                name  = pinfo.get("name", "") or pinfo.get("shortName", "")
                if not name:
                    continue

                def _f(key):
                    v = s.get(key)
                    if v is None:
                        return None
                    try:
                        return round(float(v), 3)
                    except (TypeError, ValueError):
                        return None

                apps = int(float(s.get("appearances") or s.get("matchesPlayed") or 0))
                mins = s.get("minutesPlayed")

                def _pg(key):
                    v = _f(key)
                    if v is None or not apps:
                        return None
                    return round(v / apps, 3)

                results.append({
                    "player_id":    pid,
                    "player_name":  name,
                    "team_name":    team_name,
                    "position":     pinfo.get("position") or pinfo.get("positionCategory"),
                    "age":          pinfo.get("age"),
                    "appearances":  apps,
                    "minutes":      int(float(mins)) if mins else None,
                    "goals":        _f("goals"),
                    "assists":      _f("goalAssist"),
                    "yellow_cards": _f("yellowCards"),
                    "red_cards":    _f("redCards"),
                    "avg_rating":   _f("rating"),
                    "shots_pg":          _pg("totalScoringAtt") or _pg("shots"),
                    "shots_on_target_pg": _pg("ontargetScoringAtt") or _pg("shotsOnTarget"),
                    "key_passes_pg":     _pg("keyPass") or _pg("totalKeyPasses"),
                    "dribbles_pg":       _pg("wonContest") or _pg("dribbles"),
                    "tackles_pg":        _pg("totalTackle") or _pg("tackles"),
                    "interceptions_pg":  _pg("interceptionAll") or _pg("interceptions"),
                    "clearances_pg":     _pg("totalClearance") or _pg("clearances"),
                    "aerial_won_pg":     _pg("aerialWon"),
                    "aerial_won_pct":    _f("aerialWonPercentage"),
                    "passes_pg":         _pg("totalPass") or _pg("passes"),
                    "pass_accuracy":     _f("accuratePassesPercentage") or _f("passSuccess"),
                    "long_balls_pg":     _pg("accurateLongBalls"),
                    "big_chances_created_pg": _pg("bigChanceCreated"),
                    "offsides_pg":       _pg("offsideGiven"),
                    "fouls_pg":          _pg("foulsCommitted") or _pg("totalFoulsConceded"),
                    "xg_total":          _f("expectedGoals"),
                    "xa_total":          _f("expectedAssists"),
                    "xg_pg":             _pg("expectedGoals"),
                    "xa_pg":             _pg("expectedAssists"),
                })

            logger.info(f"[SofaPlayer] '{best_name}': {len(results)} player stats fetched")
            return results

        finally:
            await browser.close()


def scrape_team_player_stats_by_name(team_name: str, tournament_id: int) -> list[dict]:
    """
    Sync wrapper. Scrape player season stats dari Sofascore berdasarkan nama tim.
    Tidak butuh lineup — cocok untuk tim kecil yang tidak ada di WhoScored mapping
    atau WhoScored-nya timeout.
    Returns list of player dicts siap upsert ke PlayerStats table.
    """
    logger.info(f"[SofaPlayer] Scraping player stats for '{team_name}' (tournament={tournament_id})")
    try:
        return asyncio.run(_scrape_team_player_stats_by_name_async(team_name, tournament_id))
    except Exception as e:
        logger.warning(f"[SofaPlayer] gagal untuk '{team_name}': {e}")
        return []
