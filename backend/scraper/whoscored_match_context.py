"""
WhoScored match context — Previous Meetings & Fixtures.

Navigates to /matches/{id}/show/ → Head to Head tab → Summary:
  - Previous Meetings: last 6 H2H matches
  - Fixtures: recent form for home & away team (~6 each)

DOM structure confirmed 2026-06-17 on match 1953900 (England vs Croatia):
  Previous Meetings: #previous-meetings-grid .divtable-row  (divtable, NOT <table>)
  Home fixtures:     #team-fixtures-content-home-matches tbody tr
  Away fixtures:     #team-fixtures-content-away-matches tbody tr
"""

from __future__ import annotations

import asyncio
import logging

from backend.scraper.whoscored_http import ws_proxy_config

logger = logging.getLogger(__name__)

# ─── JS helpers ───────────────────────────────────────────────────────────────

_JS_DISMISS = """
() => {
    const sels = [
        '[class*="sc-np32r2"]','[class*="fDtvqm"]',
        '.qc-cmp2-ui','#qc-cmp2-ui','.didomi-popup-container',
        '#sp-cc','.evidon-banner','#fc-consent-root','.fc-cta-consent',
    ];
    sels.forEach(s => {
        document.querySelectorAll(s).forEach(el => {
            el.style.display = 'none';
            el.style.visibility = 'hidden';
            el.style.pointerEvents = 'none';
        });
    });
}
"""

_JS_TEAM_NAMES = """
() => {
    const seen = new Set();
    const names = [];
    for (const el of document.querySelectorAll('a.team-link')) {
        const t = (el.getAttribute('title') || el.textContent).trim();
        if (t && !seen.has(t)) { seen.add(t); names.push(t); if (names.length === 2) break; }
    }
    return names;
}
"""

_JS_MATCH_HEADER = r"""
() => {
    const text = document.body ? document.body.innerText.replace(/\s+/g, ' ').trim() : '';
    const dateMatch = text.match(/\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s+\d{1,2}-[A-Za-z]{3}-\d{2,4}\b/);
    const timeMatch = text.match(/\b(?:[01]?\d|2[0-3]):[0-5]\d\b/);
    let competition = null;
    const crumbs = Array.from(document.querySelectorAll('.breadcrumb a, .tournament-link, a[href*="/regions/"]'))
        .map(e => (e.getAttribute('title') || e.textContent || '').trim())
        .filter(Boolean);
    if (crumbs.length) competition = crumbs[crumbs.length - 1];
    return {
        competition,
        match_date_text: dateMatch ? dateMatch[0] : null,
        kickoff_time: timeMatch ? timeMatch[0] : null,
    };
}
"""

_JS_CLICK_H2H = """
() => {
    const candidates = Array.from(document.querySelectorAll('li a, nav a, ul.tabs a'));
    const el = candidates.find(e => {
        const t = e.textContent.trim().toLowerCase();
        return t === 'head to head' || t.includes('head to head') ||
               (e.href && (e.href.includes('headtohead') || e.href.includes('head-to-head')));
    });
    if (!el) return 'NOT_FOUND';
    el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    return 'CLICKED:' + el.textContent.trim();
}
"""

# Previous Meetings — WhoScored uses a divtable (.divtable-row NOT <tr>)
# inside #previous-meetings-grid. Each row has:
#   .date-long div — date (e.g. "13-06-2021")
#   a.tournament-link — competition abbreviation + title attr for full name
#   .home-score / .away-score — score digits
#   .stacked-teams-display a.team-link[0/1] — home/away team names
_JS_PREVIOUS_MEETINGS = r"""
() => {
    const grid = document.getElementById('previous-meetings-grid');
    if (!grid) return {matches: [], selector_used: 'none', raw_count: 0};

    const rows = Array.from(grid.querySelectorAll('.divtable-row'));
    const matches = [];

    for (const row of rows) {
        const entry = {
            ws_match_id: row.getAttribute('data-id') || null,
            date: null,
            competition: null,
            competition_full: null,
            home_team: null,
            away_team: null,
            score: null,
            home_score: null,
            away_score: null,
        };

        // Date — .date-long first div
        const dateLong = row.querySelector('.date-long');
        if (dateLong) {
            const divs = dateLong.querySelectorAll('div');
            entry.date = divs.length > 0
                ? divs[0].textContent.trim()
                : dateLong.textContent.trim();
        }

        // Competition — first a.tournament-link; text node before icon span
        const tourLink = row.querySelector('a.tournament-link');
        if (tourLink) {
            entry.competition_full = tourLink.getAttribute('title') || null;
            const textNode = Array.from(tourLink.childNodes)
                .find(n => n.nodeType === 3 && n.textContent.trim());
            entry.competition = textNode
                ? textNode.textContent.trim()
                : tourLink.textContent.trim();
        }

        // Scores — .home-score and .away-score
        const homeScoreEl = row.querySelector('.home-score');
        const awayScoreEl  = row.querySelector('.away-score');
        if (homeScoreEl && awayScoreEl) {
            entry.home_score = parseInt(homeScoreEl.textContent.trim());
            entry.away_score = parseInt(awayScoreEl.textContent.trim());
            entry.score = `${entry.home_score}:${entry.away_score}`;
        }

        // Teams — stacked-teams-display has home (top) + away (bottom) team links
        const stacked = row.querySelector('.stacked-teams-display');
        if (stacked) {
            const links = Array.from(stacked.querySelectorAll('a.team-link'));
            if (links.length >= 2) {
                entry.home_team = links[0].getAttribute('title') || links[0].textContent.trim();
                entry.away_team = links[1].getAttribute('title') || links[1].textContent.trim();
            }
        }
        // Fallback from horizontal display (desktop layout)
        if (!entry.home_team || !entry.away_team) {
            const hz = row.querySelector('.horizontal-match-display');
            if (hz) {
                const links = Array.from(hz.querySelectorAll('a.team-link'));
                if (!entry.home_team && links[0])
                    entry.home_team = links[0].getAttribute('title') || links[0].textContent.trim();
                if (!entry.away_team && links[1])
                    entry.away_team = links[1].getAttribute('title') || links[1].textContent.trim();
            }
        }

        if (entry.date || entry.score) matches.push(entry);
    }

    return {matches, selector_used: '#previous-meetings-grid .divtable-row', raw_count: rows.length};
}
"""

# Fixtures — #team-fixtures-content-{home|away}-matches > table.grid > tbody > tr
# Row structure (home fixtures):
#   td > ul > li.tournament a.tournament-link | li.team.home a.team-link
#   td.result > a                  — score "2 : 0"
#   td > ul > li.date | li.team.away a.team-link
#   td.form > a.box.w/l/d         — result badge
# Away fixtures: form column is first (left), rest same.
_JS_FIXTURES = r"""
() => {
    function parseRow(tr) {
        const entry = {
            date: null,
            competition: null,
            competition_full: null,
            home_team: null,
            away_team: null,
            score: null,
            home_score: null,
            away_score: null,
            result: null,
        };

        // Score from td.result
        const resultTd = tr.querySelector('td.result a, td.result');
        if (resultTd) {
            const st = resultTd.textContent.trim().replace(/\s/g, '');
            const sm = st.match(/(\d+)[:\-](\d+)/);
            if (sm) {
                entry.home_score = parseInt(sm[1]);
                entry.away_score = parseInt(sm[2]);
                entry.score = `${sm[1]}:${sm[2]}`;
            }
        }

        // Result from td.form a.box (class contains w/l/d)
        const formA = tr.querySelector('td.form a');
        if (formA) {
            const cls = (formA.className || '').toLowerCase();
            const t = formA.textContent.trim().toLowerCase();
            if (/\bw\b/.test(cls) || t === 'w') entry.result = 'W';
            else if (/\bl\b/.test(cls) || t === 'l') entry.result = 'L';
            else if (/\bd\b/.test(cls) || t === 'd') entry.result = 'D';
        }

        // Teams from li.team.home / li.team.away
        const homeEl = tr.querySelector('li.team.home a.team-link');
        const awayEl = tr.querySelector('li.team.away a.team-link');
        if (homeEl) entry.home_team = homeEl.getAttribute('title') || homeEl.textContent.trim();
        if (awayEl) entry.away_team = awayEl.getAttribute('title') || awayEl.textContent.trim();

        // Date from li.date
        const dateLi = tr.querySelector('li.date');
        if (dateLi) entry.date = dateLi.textContent.trim();

        // Competition from li.tournament a.tournament-link
        const compA = tr.querySelector('li.tournament a.tournament-link');
        if (compA) {
            entry.competition_full = compA.getAttribute('title') || null;
            const tn = Array.from(compA.childNodes)
                .find(n => n.nodeType === 3 && n.textContent.trim());
            entry.competition = tn ? tn.textContent.trim() : compA.textContent.trim();
        }

        return entry;
    }

    const homeEl = document.getElementById('team-fixtures-content-home-matches');
    const awayEl = document.getElementById('team-fixtures-content-away-matches');

    const homeRows = homeEl ? Array.from(homeEl.querySelectorAll('tbody tr')) : [];
    const awayRows = awayEl ? Array.from(awayEl.querySelectorAll('tbody tr')) : [];

    return {
        home: homeRows.map(parseRow),
        away: awayRows.map(parseRow),
        selector_used: homeEl ? 'id-based' : 'none',
    };
}
"""


# ─── Async scraper ─────────────────────────────────────────────────────────────

async def _scrape_async(match_url: str) -> dict:
    from playwright.async_api import async_playwright

    out: dict = {
        "url": match_url,
        "home_team": None,
        "away_team": None,
        "previous_meetings": [],
        "home_fixtures": [],
        "away_fixtures": [],
        "_meta": {},
    }

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True, proxy=ws_proxy_config())
        # Pakai UA bawaan agar sesuai dengan versi Firefox yang terpasang.
        ctx = await browser.new_context(
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await ctx.new_page()

        # Homepage warm-up (best-effort — timeout OK, match page works without it)
        try:
            logger.info("[WS-MatchCtx] Homepage warm-up…")
            await page.goto("https://www.whoscored.com/", wait_until="load", timeout=60_000)
            await asyncio.sleep(2)
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] Warm-up (non-fatal): {e}")

        # Navigate to match page
        logger.info(f"[WS-MatchCtx] Navigating: {match_url}")
        try:
            await page.goto(match_url, wait_until="domcontentloaded", timeout=60_000)
            await asyncio.sleep(4)
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] Navigate gagal: {e}")
            await browser.close()
            out["_meta"]["error"] = str(e)
            return out

        # Dismiss overlays
        try:
            await page.evaluate(_JS_DISMISS)
        except Exception:
            pass

        # Team names
        try:
            teams = await page.evaluate(_JS_TEAM_NAMES)
            if len(teams) >= 2:
                out["home_team"], out["away_team"] = teams[0], teams[1]
            logger.info(f"[WS-MatchCtx] Teams: {teams}")
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] Team names: {e}")

        # Header date/kickoff context
        try:
            header = await page.evaluate(_JS_MATCH_HEADER)
            out["match_header"] = {
                **(header or {}),
                "home_team_name": out.get("home_team"),
                "away_team_name": out.get("away_team"),
            }
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] Header: {e}")
            out["match_header"] = {
                "home_team_name": out.get("home_team"),
                "away_team_name": out.get("away_team"),
            }

        # Click Head to Head tab → Angular route change
        try:
            h2h_result = await page.evaluate(_JS_CLICK_H2H)
            logger.info(f"[WS-MatchCtx] H2H tab: {h2h_result}")
            if "CLICKED" in str(h2h_result):
                await asyncio.sleep(5)   # wait for Angular render
                await page.evaluate(_JS_DISMISS)
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] H2H click: {e}")

        # Previous Meetings
        try:
            pm = await page.evaluate(_JS_PREVIOUS_MEETINGS)
            out["previous_meetings"] = pm.get("matches", [])
            out["_meta"]["pm_selector"] = pm.get("selector_used")
            out["_meta"]["pm_raw_count"] = pm.get("raw_count", 0)
            logger.info(
                f"[WS-MatchCtx] PM: {len(out['previous_meetings'])} matches "
                f"(via {pm.get('selector_used')})"
            )
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] PM: {e}")
            out["_meta"]["pm_error"] = str(e)

        # Fixtures
        try:
            fx = await page.evaluate(_JS_FIXTURES)
            out["home_fixtures"] = fx.get("home", [])
            out["away_fixtures"] = fx.get("away", [])
            out["_meta"]["fix_selector"] = fx.get("selector_used")
            logger.info(
                f"[WS-MatchCtx] Fixtures — home:{len(out['home_fixtures'])} "
                f"away:{len(out['away_fixtures'])} (via {fx.get('selector_used')})"
            )
        except Exception as e:
            logger.warning(f"[WS-MatchCtx] Fixtures: {e}")
            out["_meta"]["fix_error"] = str(e)

        # Debug DOM if both empty
        if not out["previous_meetings"] and not out["home_fixtures"]:
            try:
                snap = await page.evaluate("""
                    () => ({
                        ids: Array.from(document.querySelectorAll('[id]'))
                            .map(e=>e.id).filter(Boolean).slice(0,60),
                        headings: Array.from(document.querySelectorAll('h1,h2,h3,h4'))
                            .map(h=>h.textContent.trim().slice(0,60)).slice(0,20),
                    })
                """)
                out["_meta"]["dom_snapshot"] = snap
                logger.info(f"[WS-MatchCtx] DOM snapshot: {snap}")
            except Exception:
                pass

        await browser.close()

    return out


# ─── Sync wrapper ──────────────────────────────────────────────────────────────

def scrape_match_context(match_url: str) -> dict:
    """
    Scrape WhoScored match page → Previous Meetings + Fixtures.

    Returns:
        {
          "url": str,
          "home_team": str | None,
          "away_team": str | None,
          "previous_meetings": [
              {
                "ws_match_id": str | None,
                "date": "DD-MM-YYYY",
                "competition": "WCQ",
                "competition_full": "World Cup Qualification UEFA" | None,
                "home_team": str,
                "away_team": str,
                "score": "1:0",
                "home_score": int,
                "away_score": int,
              },
              ...   # up to 6
          ],
          "home_fixtures": [   # recent form for home team
              {
                "date": str,
                "competition": str,
                "competition_full": str | None,
                "home_team": str,
                "away_team": str,
                "score": str,
                "home_score": int,
                "away_score": int,
                "result": "W"|"L"|"D"|None,
              },
              ...
          ],
          "away_fixtures": [...],
          "_meta": {selector info, debug},
        }
    """
    logger.info(f"[WS-MatchCtx] scrape_match_context: {match_url}")
    try:
        return asyncio.run(_scrape_async(match_url))
    except Exception as e:
        logger.warning(f"[WS-MatchCtx] Failed: {e}")
        return {
            "url": match_url,
            "home_team": None,
            "away_team": None,
            "previous_meetings": [],
            "home_fixtures": [],
            "away_fixtures": [],
            "_meta": {"error": str(e)},
        }


# ─── Auto-discovery: find WhoScored match URL by team names + date ─────────────

async def _discover_match_url_async(home_team: str, away_team: str, match_date) -> str | None:
    """
    Cari URL match WhoScored via LiveScores page untuk tanggal tertentu.
    Playwright navigasi ke /LiveScores → extract semua match link → fuzzy match nama tim.
    Return: "https://www.whoscored.com/matches/{id}/show/..." atau None.
    """
    from difflib import SequenceMatcher
    from datetime import date as _date, datetime as _dt

    if isinstance(match_date, _dt):
        d = match_date.date()
    elif isinstance(match_date, _date):
        d = match_date
    else:
        try:
            d = _dt.fromisoformat(str(match_date)).date()
        except Exception:
            d = None

    # WhoScored LiveScores page — navigasi ke tanggal via URL parameter
    # Format yang diketahui berfungsi: /LiveScores#{ date }  (fragment) tapi
    # Playwright navigasi langsung ke match page setelah find link
    live_url = "https://www.whoscored.com/LiveScores"

    def _sim(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower(), b.lower()).ratio()

    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True, proxy=ws_proxy_config())
        # Pakai UA bawaan agar sesuai dengan versi Firefox yang terpasang.
        ctx = await browser.new_context(
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await ctx.new_page()

        # Warm-up homepage
        try:
            logger.info("[WS-Discover] Homepage warm-up...")
            await page.goto("https://www.whoscored.com/", wait_until="load", timeout=60_000)
            await asyncio.sleep(2)
            await page.evaluate(_JS_DISMISS)
        except Exception as e:
            logger.warning(f"[WS-Discover] Warm-up: {e}")

        # Navigate LiveScores
        try:
            logger.info(f"[WS-Discover] Navigating to {live_url}")
            await page.goto(live_url, wait_until="domcontentloaded", timeout=60_000)
            await asyncio.sleep(4)
            await page.evaluate(_JS_DISMISS)
        except Exception as e:
            logger.warning(f"[WS-Discover] LiveScores nav failed: {e}")
            await browser.close()
            return None

        # Jika tanggal bukan hari ini, klik tombol navigasi tanggal di LiveScores
        if d:
            import datetime
            today = datetime.date.today()
            delta = (d - today).days
            if delta != 0:
                # WhoScored LiveScores punya tombol prev/next date
                btn_sel = "a.next" if delta > 0 else "a.previous"
                for _ in range(abs(delta)):
                    try:
                        await page.click(btn_sel, timeout=5_000)
                        await asyncio.sleep(2)
                    except Exception:
                        # Coba selector alternatif
                        try:
                            if delta > 0:
                                await page.click("#date-controller .next", timeout=3_000)
                            else:
                                await page.click("#date-controller .previous", timeout=3_000)
                            await asyncio.sleep(2)
                        except Exception:
                            break

        # Extract semua match links dari halaman
        links: list[dict] = await page.evaluate("""
        () => {
            const anchors = Array.from(document.querySelectorAll('a[href*="/matches/"]'));
            return anchors.map(a => ({
                href: a.href,
                text: a.closest('[class*="match"]') ?
                    a.closest('[class*="match"]').innerText : (a.innerText || '')
            }));
        }
        """)

        await browser.close()

    logger.info(f"[WS-Discover] Found {len(links)} match links")

    # Fuzzy match: cari link yang mengandung kedua nama tim
    best_url = None
    best_score = 0.0
    ht_lower = home_team.lower()
    at_lower = away_team.lower()

    for lnk in links:
        href = lnk.get("href", "")
        if "/matches/" not in href or "/show" not in href:
            continue
        # Cek nama tim di URL slug (biasanya ada)
        slug = href.lower()
        text = lnk.get("text", "").lower()
        combined = slug + " " + text

        # Score: apakah kedua nama tim muncul di URL/text
        score_h = max(_sim(ht_lower, w) for w in combined.split("-") + combined.split()) if combined else 0
        score_a = max(_sim(at_lower, w) for w in combined.split("-") + combined.split()) if combined else 0
        score = score_h + score_a

        if score > best_score:
            best_score = score
            best_url = href

    if best_url and best_score >= 1.0:  # kedua nama harus match cukup kuat
        logger.info(f"[WS-Discover] Found match URL (score={best_score:.2f}): {best_url}")
        return best_url

    logger.info(f"[WS-Discover] No confident match found (best_score={best_score:.2f} for {home_team} vs {away_team})")
    return None


def discover_match_url(home_team: str, away_team: str, match_date) -> str | None:
    """Sync wrapper: cari WhoScored match URL dari LiveScores page. None bila tidak ketemu."""
    try:
        return asyncio.run(_discover_match_url_async(home_team, away_team, match_date))
    except Exception as e:
        logger.warning(f"[WS-Discover] discover_match_url failed: {e}")
        return None
