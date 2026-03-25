"""
Sofascore Odds scraper.

Mengambil odds pre-match dari Sofascore via browser page.evaluate()
(bukan context.request — CF block direct API calls ke www.sofascore.com/api/v1).

Endpoint: GET https://www.sofascore.com/api/v1/event/{event_id}/odds/1/all
Provider 1 = bet365 (sumber aktual odds di balik Sofascore).

Markets yang diparse:
  h2h      → "1X2" marketGroup, Full-time
  spreads  → "Asian Handicap" marketGroup
  totals   → "Over/Under" marketGroup
  btts     → "Both teams to score" marketGroup
"""

import asyncio
import logging
import re
from fractions import Fraction

logger = logging.getLogger(__name__)

SOFASCORE_WWW = "https://www.sofascore.com"
ODDS_API_URL  = f"{SOFASCORE_WWW}/api/v1/event/{{event_id}}/odds/1/all"


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _frac_to_dec(frac_str: str) -> float | None:
    """Convert fractional odds '29/20' → decimal 2.45."""
    try:
        return round(float(Fraction(frac_str)) + 1, 3)
    except Exception:
        return None


def _parse_ah_line(name: str) -> float | None:
    """
    Extract handicap line dari choice name Sofascore.
    '(-0.5) Tottenham Hotspur' → -0.5
    '(0) Crystal Palace'       → 0.0
    '(-0) Crystal Palace'      → 0.0
    """
    m = re.match(r"\((-?\d+(?:\.\d+)?)\)", name)
    if m:
        val = float(m.group(1))
        return val
    return None


def _parse_ou_line(name: str) -> float | None:
    """'Over 2.5' / 'Under 2.5' → 2.5"""
    m = re.search(r"(\d+(?:[.,]\d+)?)", name)
    if m:
        return float(m.group(1).replace(",", "."))
    return None


# ─── Parser ───────────────────────────────────────────────────────────────────

def _parse_markets(data: dict, event_id: int) -> list[dict]:
    """
    Parse response dari /odds/1/all → list of normalized dicts
    (format sama dengan MatchOdds fields).

    Markets yang didukung:
      h2h, h2h_ht, spreads, totals, btts, double_chance, dnb,
      cards_ou, corners_ou, first_to_score
    """
    if not data or "markets" not in data:
        return []

    results = []

    for market in data["markets"]:
        grp     = market.get("marketGroup", "")
        grp_lo  = grp.lower()
        period  = (market.get("marketPeriod") or "").lower()
        choices = market.get("choices", [])

        is_ft = period in ("full-time", "full time", "")
        is_ht = "1st" in period or "first half" in period or "half time" in period

        def base_entry(mkt: str) -> dict:
            return {
                "source":          "sofascore",
                "bookmaker":       "bet365",
                "market":          mkt,
                "home_odds":       None,
                "draw_odds":       None,
                "away_odds":       None,
                "handicap_line":   None,
                "over_under_line": None,
            }

        # ── 1X2 Full-time & First Half ─────────────────────────────────────
        if grp == "1X2":
            mkt  = "h2h" if is_ft else ("h2h_ht" if is_ht else None)
            if mkt is None:
                continue
            e = base_entry(mkt)
            for ch in choices:
                dec = _frac_to_dec(ch.get("fractionalValue", ""))
                n   = ch.get("name", "")
                if n == "1":   e["home_odds"] = dec
                elif n == "X": e["draw_odds"] = dec
                elif n == "2": e["away_odds"] = dec
            if e["home_odds"]:
                results.append(e)

        # ── Asian Handicap ─────────────────────────────────────────────────
        elif grp == "Asian Handicap":
            if not is_ft:
                continue
            # Setiap pasang pilihan = satu line AH
            i = 0
            while i + 1 < len(choices):
                home_ch = choices[i]
                away_ch = choices[i + 1]
                line = _parse_ah_line(home_ch.get("name", ""))
                e = base_entry("spreads")
                e["handicap_line"] = line
                e["home_odds"]     = _frac_to_dec(home_ch.get("fractionalValue", ""))
                e["away_odds"]     = _frac_to_dec(away_ch.get("fractionalValue", ""))
                if e["home_odds"]:
                    results.append(e)
                i += 2

        # ── Double Chance ──────────────────────────────────────────────────
        elif "double chance" in grp_lo:
            if not is_ft:
                continue
            e = base_entry("double_chance")
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "")
                if name == "1X": e["home_odds"] = dec   # 1X maps to home_odds
                elif name == "X2": e["away_odds"] = dec  # X2 maps to away_odds
                elif name == "12": e["draw_odds"] = dec  # 12 maps to draw_odds
            if e["home_odds"] or e["away_odds"]:
                results.append(e)

        # ── Draw No Bet ────────────────────────────────────────────────────
        elif "draw no bet" in grp_lo:
            if not is_ft:
                continue
            e = base_entry("dnb")
            for ch in choices:
                dec = _frac_to_dec(ch.get("fractionalValue", ""))
                n   = ch.get("name", "")
                if n == "1": e["home_odds"] = dec
                elif n == "2": e["away_odds"] = dec
            if e["home_odds"]:
                results.append(e)

        # ── Both Teams to Score ────────────────────────────────────────────
        elif "both teams" in grp_lo or "btts" in grp_lo:
            if not is_ft:
                continue
            e = base_entry("btts")
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "").lower()
                if "yes" in name: e["home_odds"] = dec
                elif "no" in name: e["away_odds"] = dec
            if e["home_odds"]:
                results.append(e)

        # ── Goals Over/Under (semua line) ──────────────────────────────────
        # marketGroup bisa "Match goals" (bet365 via Sofascore) ATAU "Over/Under"
        elif grp == "Match goals" \
                or grp_lo == "over/under" \
                or ("goal" in grp_lo and ("over" in grp_lo or "under" in grp_lo or "total" in grp_lo)):
            if not is_ft:
                continue
            # bet365 via Sofascore: 1 market entry = 1 line, line ada di choiceGroup
            # choices hanya "Over" dan "Under" tanpa angka di name
            # Fallback: parse angka dari choice name (format lama)
            choice_group = market.get("choiceGroup")
            lv_from_group: float | None = None
            if choice_group is not None:
                try:
                    lv_from_group = float(str(choice_group).replace(",", "."))
                except (ValueError, TypeError):
                    pass

            lines_map: dict[float, dict] = {}
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "")
                name_lo = name.lower()
                # Coba ambil line dari name ("Over 2.5"), fallback ke choiceGroup
                lv = _parse_ou_line(name)
                if lv is None:
                    lv = lv_from_group
                if lv is None:
                    continue
                if lv not in lines_map:
                    lines_map[lv] = {"over": None, "under": None}
                if "over" in name_lo:
                    lines_map[lv]["over"] = dec
                elif "under" in name_lo:
                    lines_map[lv]["under"] = dec
            for lv, od in sorted(lines_map.items()):
                if od["over"] is not None:
                    e = base_entry("totals")
                    e["over_under_line"] = lv
                    e["home_odds"]       = od["over"]
                    e["away_odds"]       = od["under"]
                    results.append(e)

        # ── Cards Over/Under ───────────────────────────────────────────────
        elif "card" in grp_lo:
            lines_map: dict[float, dict] = {}
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "")
                lv   = _parse_ou_line(name)
                if lv is None:
                    continue
                if lv not in lines_map:
                    lines_map[lv] = {"over": None, "under": None}
                if "over" in name.lower() or "atas" in name.lower():
                    lines_map[lv]["over"] = dec
                elif "under" in name.lower() or "bawah" in name.lower():
                    lines_map[lv]["under"] = dec
            for lv, od in sorted(lines_map.items()):
                if od["over"] is not None:
                    e = base_entry("cards_ou")
                    e["over_under_line"] = lv
                    e["home_odds"]       = od["over"]
                    e["away_odds"]       = od["under"]
                    results.append(e)

        # ── Corners Over/Under ─────────────────────────────────────────────
        elif "corner" in grp_lo or "sudut" in grp_lo:
            lines_map: dict[float, dict] = {}
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "")
                lv   = _parse_ou_line(name)
                if lv is None:
                    continue
                if lv not in lines_map:
                    lines_map[lv] = {"over": None, "under": None}
                if "over" in name.lower() or "atas" in name.lower():
                    lines_map[lv]["over"] = dec
                elif "under" in name.lower() or "bawah" in name.lower():
                    lines_map[lv]["under"] = dec
            for lv, od in sorted(lines_map.items()):
                if od["over"] is not None:
                    e = base_entry("corners_ou")
                    e["over_under_line"] = lv
                    e["home_odds"]       = od["over"]
                    e["away_odds"]       = od["under"]
                    results.append(e)

        # ── First Team to Score ────────────────────────────────────────────
        elif "first" in grp_lo and ("score" in grp_lo or "goal" in grp_lo):
            if not is_ft:
                continue
            e = base_entry("first_to_score")
            for ch in choices:
                dec  = _frac_to_dec(ch.get("fractionalValue", ""))
                name = ch.get("name", "").lower()
                # choice[0] = home team, choice[1] = No goal, choice[2] = away team
                idx = choices.index(ch)
                if idx == 0:   e["home_odds"] = dec
                elif idx == 1: e["draw_odds"] = dec   # "no goal" / bukan gol
                elif idx == 2: e["away_odds"] = dec
            if e["home_odds"]:
                results.append(e)

    logger.info(
        f"[SofascoreOdds] event {event_id}: {len(results)} markets parsed "
        f"({', '.join(sorted(set(r['market'] for r in results)))})"
    )
    return results


# ─── Async core ───────────────────────────────────────────────────────────────

async def _scrape_odds_async(event_id: int) -> list[dict]:
    """
    Buka browser, load Sofascore match page, fetch odds via page.evaluate().
    Return list of parsed market dicts.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        page = await context.new_page()
        try:
            # 1. Warm-up homepage
            try:
                await page.goto(SOFASCORE_WWW, wait_until="commit", timeout=90000)
                await asyncio.sleep(2)
            except Exception as e:
                logger.warning(f"[SofascoreOdds] Homepage warm-up timeout: {e}")

            # 2. Navigate ke match page (perlu konteks halaman untuk fetch API)
            try:
                await page.goto(
                    f"{SOFASCORE_WWW}/event/{event_id}",
                    wait_until="commit",
                    timeout=60000,
                )
                await asyncio.sleep(3)
            except Exception as e:
                logger.warning(f"[SofascoreOdds] Match page load error: {e}")

            # 3. Fetch odds dari dalam browser (bypass CF)
            url = ODDS_API_URL.format(event_id=event_id)
            data = await page.evaluate(f"""
                async () => {{
                    try {{
                        const r = await fetch("{url}", {{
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

            if not data or "_status" in data or "_error" in data:
                err = (data or {}).get("_status") or (data or {}).get("_error", "unknown")
                logger.warning(f"[SofascoreOdds] Fetch failed for event {event_id}: {err}")
                return []

            return _parse_markets(data, event_id)

        finally:
            await browser.close()


def scrape_sofascore_odds(event_id: int) -> list[dict]:
    """Sync wrapper. Return list of market dicts, format sama dengan MatchOdds fields."""
    logger.info(f"[SofascoreOdds] Scraping odds untuk event {event_id}...")
    return asyncio.run(_scrape_odds_async(event_id))
