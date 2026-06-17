"""
FotMob match scraper — fallback lineup + team-form saat Sofascore lineup ke-flag.

Dua tahap:
  1. resolve_match_id(home, away, date)  — HTTP ke apigw.fotmob.com/searchapi/suggest
     (TERBUKA, tanpa x-mas signing) → matchId via fuzzy nama + cek tanggal. Ringan.
  2. scrape_match(match_id)              — Playwright goto /match/{id} (auto-redirect
     ke canonical) → parse __NEXT_DATA__ (SSR inline; /api/matchDetails XHR di-sign/404).
     Ambil content.lineup (formasi+XI) + matchFacts.teamForm (5-terakhir per tim).

Catatan:
- lineup bisa "predicted" (jauh dari KO) atau "confirmed" (~1 jam sebelum). Dua-duanya
  berguna sbg fallback.
- content.h2h sering kosong utk NT (belum pernah ketemu) → kita pakai teamForm
  (form per tim) utk isi home_form/away_form, BUKAN h2h-meetings.
- Output di-selaraskan dgn format sofascore._parse_lineups + scrape_h2h.
"""
import asyncio
import json
import logging
import re
from datetime import datetime

import requests

from backend.scraper.team_alias import search_terms, team_fuzzy

logger = logging.getLogger(__name__)

_SUGGEST = "https://apigw.fotmob.com/searchapi/suggest"
_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0",
            "Origin": "https://www.fotmob.com"}
_UA = _HEADERS["User-Agent"]


def resolve_match_id(home: str, away: str, match_date: datetime | None = None) -> tuple[int | None, bool]:
    """Cari FotMob matchId via search suggest (HTTP, no signing).
    Return (match_id, swapped) — swapped=True bila orientasi FotMob kebalik vs kita."""
    # Suggest sensitif: full multi-word name sering 0 hasil ("Canada Bosnia-Herzegovina"
    # → 0, tapi "Canada Bosnia" → 1) + nama NT beda ("United States" → 0, "USA"/"Paraguay"
    # → ketemu). search_terms() coba alias NT + away-only. Dedup by id.
    opts, seen = [], set()
    try:
        for term in search_terms(home, away):
            try:
                r = requests.get(_SUGGEST, params={"term": term, "lang": "en"},
                                 headers=_HEADERS, timeout=15)
                if r.status_code != 200:
                    continue
                for grp in r.json().get("matchSuggest", []):
                    for o in grp.get("options", []):
                        oid = o.get("payload", {}).get("id")
                        if oid and oid not in seen:
                            seen.add(oid)
                            opts.append(o)
            except Exception:
                continue
        if not opts:
            logger.info(f"[FotMob] suggest 0 hasil utk '{home} vs {away}'")
            return None, False
        best, bid, bswap, bside, bdate_ok = 0.0, None, False, 0.0, False
        for o in opts:
            pl = o.get("payload", {})
            h, a = pl.get("homeName", ""), pl.get("awayName", "")
            date_diff = None
            if match_date and pl.get("matchDate"):
                try:
                    md = datetime.fromisoformat(pl["matchDate"].replace("Z", "+00:00")).replace(tzinfo=None)
                    date_diff = abs((md - match_date).days)
                    if date_diff > 2:
                        continue
                except Exception:
                    date_diff = None
            normal = team_fuzzy(home, h) + team_fuzzy(away, a)
            swap = team_fuzzy(home, a) + team_fuzzy(away, h)
            sc = max(normal, swap)
            if sc > best:
                best, bid, bswap = sc, pl.get("id"), (swap > normal)
                bside = (max(team_fuzzy(home, a), team_fuzzy(away, h)) if swap > normal
                         else max(team_fuzzy(home, h), team_fuzzy(away, a)))
                bdate_ok = date_diff is not None and date_diff <= 1
        # Terima: skor penuh ≥1.5, ATAU satu-sisi≈sempurna + tanggal pas (alias NT)
        if bid and (best >= 1.5 or (best >= 1.3 and bside >= 0.9 and bdate_ok)):
            logger.info(f"[FotMob] resolve '{home} vs {away}' → matchId={bid} (score={best:.2f}, swap={bswap})")
            return int(bid), bswap
        logger.info(f"[FotMob] match tak ketemu utk '{home} vs {away}' (best={best:.2f})")
        return None, False
    except Exception as e:
        logger.warning(f"[FotMob] resolve error: {e}")
        return None, False


def _parse_lineup(lu: dict, swapped: bool) -> dict:
    """content.lineup FotMob → {home:{formation,starting,bench,missing,coach}, away:{...}}."""
    def _side(team: dict) -> dict:
        if not team:
            return {"formation": None, "starting": [], "bench": [], "missing": [], "coach": None}
        def _player(p):
            return {"name": p.get("name", ""), "position": p.get("role") or str(p.get("positionId", "")),
                    "number": p.get("shirtNumber"), "player_id": p.get("id")}
        return {
            "formation": team.get("formation"),
            "starting": [_player(p) for p in (team.get("starters") or [])],
            "bench": [_player(p) for p in (team.get("subs") or team.get("bench") or [])],
            "missing": [{"name": p.get("name", ""), "reason": p.get("reason", "")}
                        for p in (team.get("unavailable") or [])],
            "coach": team.get("coach"),
        }
    h, a = _side(lu.get("homeTeam")), _side(lu.get("awayTeam"))
    return {"home": a, "away": h} if swapped else {"home": h, "away": a}


def _parse_teamform(tf, our_home: str, swapped: bool) -> dict:
    """matchFacts.teamForm (list[home_form, away_form]) → {home_form, away_form, events}.
    Tiap entry FotMob punya tooltipText{homeTeam,homeScore,awayTeam,awayScore,utcTime}."""
    def _conv(entry: dict) -> dict:
        tt = entry.get("tooltipText", {}) or {}
        ut = (tt.get("utcTime") or (entry.get("date") or {}).get("utcTime") or "")
        return {
            "home_team": tt.get("homeTeam", ""), "away_team": tt.get("awayTeam", ""),
            "home_score": _int(tt.get("homeScore")), "away_score": _int(tt.get("awayScore")),
            "match_date": ut[:10] if ut else None, "competition": "",
        }
    forms = tf if isinstance(tf, list) else []
    home_form = [_conv(e) for e in (forms[0] if len(forms) > 0 else [])][:5]
    away_form = [_conv(e) for e in (forms[1] if len(forms) > 1 else [])][:5]
    if swapped:
        home_form, away_form = away_form, home_form
    return {"home_wins": 0, "away_wins": 0, "draws": 0, "events": [],
            "home_form": home_form, "away_form": away_form}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def _scrape_async(match_id: int, swapped: bool) -> dict:
    from playwright.async_api import async_playwright
    url = f"https://www.fotmob.com/match/{match_id}"
    async with async_playwright() as p:
        b = await p.firefox.launch(headless=True)
        ctx = await b.new_context(user_agent=_UA, locale="en-US")
        pg = await ctx.new_page()
        try:
            ok = False
            for _ in range(3):  # jaringan VM bisa flaky → retry goto
                try:
                    await pg.goto(url, wait_until="domcontentloaded", timeout=40000)
                    ok = True
                    break
                except Exception:
                    logger.info(f"[FotMob] retry goto match {match_id}")
            if not ok:
                return {}
            await asyncio.sleep(7)
            html = await pg.content()
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
            if not m:
                logger.warning(f"[FotMob] __NEXT_DATA__ tak ditemukan (match {match_id})")
                return {}
            cont = json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("content", {})
            lineups = _parse_lineup(cont.get("lineup") or {}, swapped)
            h2h = _parse_teamform((cont.get("matchFacts") or {}).get("teamForm"),
                                  "", swapped)
            lu_type = (cont.get("lineup") or {}).get("lineupType", "?")
            logger.info(f"[FotMob] match {match_id}: lineup={lu_type} "
                        f"(home XI {len(lineups['home']['starting'])}, away XI {len(lineups['away']['starting'])}), "
                        f"form home {len(h2h['home_form'])}/away {len(h2h['away_form'])}")
            return {"lineups": lineups, "h2h": h2h, "lineup_type": lu_type}
        finally:
            await b.close()


def scrape_match(match_id: int, swapped: bool = False) -> dict:
    """Sync wrapper. Return {lineups, h2h, lineup_type} atau {} bila gagal."""
    try:
        return asyncio.run(_scrape_async(match_id, swapped))
    except Exception as e:
        logger.warning(f"[FotMob] scrape_match {match_id} gagal: {e}")
        return {}


def scrape_match_by_teams(home: str, away: str, match_date: datetime | None = None) -> dict:
    """Resolve + scrape sekaligus. Return {} bila tak ketemu / gagal."""
    mid, swap = resolve_match_id(home, away, match_date)
    if not mid:
        return {}
    return scrape_match(mid, swap)
