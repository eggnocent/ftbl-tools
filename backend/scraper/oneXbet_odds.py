"""
1xBet odds scraper — HTTP JSON (LineFeed API), tanpa signing/WebSocket/Cloudflare.

Sumber odds paling kaya yang tersedia saat Sofascore ke-flag: 1X2, EU handicap,
total ladder, BTTS — coverage seluas Sofascore (semua liga + NT). Dua tahap:
  1. resolve_game_id(home, away, date) — GET /Web_SearchZip?text=... (HTTP) →
     game id via fuzzy nama + filter (Football, exclude combo/special bets).
  2. fetch_match_odds(...) — GET /GetGameZip?id={gid} → parse market groups (GE).

Mirror domain 1xBet rotasi (di-block ISP) → base-URL configurable via env
ONEXBET_BASE. Jaringan VM bisa lambat connect → timeout longgar + retry.

Market groups (GE.G): 1=1X2, 2=Handicap(ASIAN), 17=Total, 62=BTTS. Tipe (E[].T):
  G1  T1/T2/T3 = home/draw/away
  G2  T7=home handicap, T8=away handicap (P=garis, home-perspective)
  G17 T9=Over, T10=Under (P=garis)
  G62 T13=Yes, T14=No (P0.5 = BTTS standar)

KOREKSI 2026-07-28: G2 dulu didokumentasikan "Handicap(EU)" — SALAH, dan sempat memicu
alarm bahwa ladder AH kita mislabel. Terverifikasi dari korpus: G2 tak punya garis quarter
(.25/.75) dan **0 dari 617 baris punya harga seri**, sedangkan European Handicap itu
3-arah sehingga WAJIB ada seri. Jadi G2 = Asian handicap (2-arah, refund saat push) →
perlakuan `spreads` + `_build_spreads_implied` yang push-aware sudah BENAR.

Konsekuensi yang perlu diketahui: 1xBet TIDAK menguotasi European Handicap maupun
Draw-No-Bet. DNB hanya ada dari Sofascore (`sofascore_odds.py`, market "dnb"), yang kini
volumenya kecil. Artinya seluruh implied market EU di sistem ini SINTETIS — diturunkan
dari h2h / double_chance / ladder AH lewat `backend/core/eu_anchor.py`.
"""
import logging
import os
import time

from curl_cffi import requests as creq

from backend.scraper.team_alias import search_terms, team_fuzzy

logger = logging.getLogger(__name__)

# Default mirror: domain UTAMA (1xbet.ng) di-Cloudflare → WAJIB curl_cffi impersonate
# (requests biasa kena 403). Mirror 'lite' lama (1xlite-*.pro) sering mati/di-block ISP
# (ConnectTimeout). Override via env ONEXBET_BASE bila domain ini ikut di-block.
ONEXBET_BASE = os.getenv("ONEXBET_BASE", "https://1xbet.ng")
_LINEFEED = "/service-api/LineFeed"
# Header minimal — impersonate=chrome124 yang set UA + TLS fingerprint Chrome (nembus
# Cloudflare). JANGAN set User-Agent manual (mismatch dgn TLS fingerprint → ke-flag).
_HEADERS = {"Accept": "application/json"}
_TIMEOUT = 30
_RETRIES = 4
_IMPERSONATE = "chrome124"


def _get(path: str, params: dict) -> dict | None:
    url = ONEXBET_BASE + path
    headers = {**_HEADERS, "Referer": ONEXBET_BASE + "/"}
    for attempt in range(_RETRIES):
        try:
            r = creq.get(url, params=params, headers=headers,
                         impersonate=_IMPERSONATE, timeout=_TIMEOUT)
            if r.status_code == 200:
                return r.json()
            logger.warning(f"[1xBet] {path} → {r.status_code}")
            return None
        except Exception as e:
            logger.info(f"[1xBet] {path} attempt {attempt+1}/{_RETRIES}: {type(e).__name__}")
            time.sleep(2 * (attempt + 1))
    return None


def resolve_game_id(home: str, away: str, match_date=None, league: str = "") -> tuple[int | None, bool]:
    """Cari game id 1xBet via Web_SearchZip. Return (game_id, swapped)."""
    from datetime import datetime, timezone
    # Search sensitif → coba term berjenjang (alias NT + away-only) lalu dedup
    opts, seen = [], set()
    for term in search_terms(home, away, league):
        d = _get(f"{_LINEFEED}/Web_SearchZip", {"text": term, "lng": "en", "limit": 20})
        for it in (d or {}).get("Value", []) or []:
            gid = it.get("I")
            if gid and gid not in seen:
                seen.add(gid)
                opts.append(it)
    best, bid, bswap, bside, bdate_ok = 0.0, None, False, 0.0, False
    for it in opts:
        if it.get("SN") and it["SN"] != "Football":
            continue
        o1, o2 = it.get("O1", ""), it.get("O2", "")
        # exclude combo/special bets (gabungan / kosong)
        if not o2 or "&" in (o1 + o2) or "/" in (o1 + o2):
            continue
        date_diff = None
        if match_date and it.get("S"):
            try:
                provider_dt = datetime.fromtimestamp(it["S"], tz=timezone.utc)
                if match_date.tzinfo is None:
                    match_dt = match_date.replace(tzinfo=timezone.utc)
                else:
                    match_dt = match_date.astimezone(timezone.utc)
                date_diff = abs((provider_dt - match_dt).total_seconds()) / 86400
                if date_diff > 2:
                    continue
            except Exception:
                date_diff = None
        normal = team_fuzzy(home, o1, league) + team_fuzzy(away, o2, league)
        swap = team_fuzzy(home, o2, league) + team_fuzzy(away, o1, league)
        sc = max(normal, swap)
        if sc > best:
            best, bid, bswap = sc, it.get("I"), (swap > normal)
            # sisi terbaik orientasi pemenang (utk rescue alias NT)
            bside = (max(team_fuzzy(home, o2, league), team_fuzzy(away, o1, league)) if swap > normal
                     else max(team_fuzzy(home, o1, league), team_fuzzy(away, o2, league)))
            bdate_ok = date_diff is not None and date_diff <= 1
    # Terima: skor penuh ≥1.5, ATAU satu-sisi≈sempurna + tanggal pas (alias NT, mis. USA↔United States)
    if bid and (best >= 1.5 or (best >= 1.3 and bside >= 0.9 and bdate_ok)):
        logger.info(f"[1xBet] resolve '{home} vs {away}' → game {bid} (score={best:.2f}, swap={bswap})")
        return int(bid), bswap
    logger.info(f"[1xBet] match tak ketemu '{home} vs {away}' (best={best:.2f})")
    return None, False


def _parse_game(value: dict, swapped: bool) -> list[dict]:
    """GE market groups → list dict format MatchOdds (h2h/spreads/totals/btts)."""
    groups = {g.get("G"): g for g in (value.get("GE") or [])}

    def _events(gid):
        out = []
        for col in (groups.get(gid, {}).get("E") or []):
            out += col
        return out

    def _row(market):
        return {"source": "1xbet", "bookmaker": "1xbet", "market": market,
                "home_odds": None, "draw_odds": None, "away_odds": None,
                "handicap_line": None, "over_under_line": None}

    rows = []

    # h2h (G1: T1 home, T2 draw, T3 away)
    h2h = {e.get("T"): e.get("C") for e in _events(1)}
    if h2h.get(1):
        r = _row("h2h")
        r["home_odds"], r["draw_odds"], r["away_odds"] = h2h.get(1), h2h.get(2), h2h.get(3)
        if swapped:
            r["home_odds"], r["away_odds"] = r["away_odds"], r["home_odds"]
        rows.append(r)

    # ── Ladder 1xBet dipecah DUA grup per market ────────────────────────────
    # Garis whole/half dan garis QUARTER tinggal di grup terpisah:
    #   handicap : G2  (T7/T8)     + G2854 (T3829/T3830)
    #   totals   : G17 (T9/T10)    + G99   (T3827/T3828)
    # Sampai 2026-08-15 hanya G2/G17 yang dibaca, jadi SELURUH garis .25/.75
    # tak pernah masuk DB. Akibatnya struktural, bukan kasus tepi: kandidat AH
    # model adalah ±0.25/±0.5/±0.75 sementara ladder tersimpan hanya
    # 0/±1/±1.5/±2 → dua himpunan DISJOINT, sehingga `_snap_ah_to_quoted` tak
    # pernah bisa berhasil dan setiap pick AH berakhir `edge=unknown` lalu
    # di-gate. Terukur di log: `[AH-ExactQuote]` 154× vs `[AH-Snap]` 3×.
    # Probe 6 match: 6/6 punya -0.75/-0.25/+0.25/+0.75 di G2854.
    #
    # Orientasi grup quarter DIVERIFIKASI, bukan diasumsikan: himpunan garis
    # T3830 adalah negasi EKSAK dari T3829, pasangan L ↔ −L memberi Σimplied
    # 1.104-1.107 (identik vig G2 1.074-1.106), dan ladder gabungannya monoton
    # penuh (-3.5→0.153 … +0.25→0.962) — syarat yang diandalkan
    # `_build_spreads_implied` dan seluruh interpolasi implied di hilirnya.
    _TOTALS_GROUPS = ((17, 9, 10), (99, 3827, 3828))
    _SPREAD_GROUPS = ((2, 7, 8), (2854, 3829, 3830))

    def _ladder(specs):
        """Kumpulkan {garis: harga} sisi-home/over dan sisi-away/under.

        `P` yang absen berarti garis NOL, bukan data hilang — 1xBet memang
        menghilangkan `P` di garis nol. Terverifikasi di G2: pasangan tanpa `P`
        berharga 1.053/6.400 → implied 0.950/0.156, persis pas di antara −0.25
        (0.855) dan +0.25 (0.962) pada ladder yang monoton. Itu sebabnya
        `.get("P", 0)` dipertahankan; menyaring None akan MENGHAPUS garis 0
        yang sah (440 dari 3.467 baris spreads 1xBet tersimpan ada di garis 0).

        `setdefault` → grup utama menang bila suatu garis muncul di dua grup.
        """
        first, second = {}, {}
        for gid_, t_first, t_second in specs:
            for e in _events(gid_):
                ln = float(e.get("P", 0) or 0)
                if e.get("T") == t_first:
                    first.setdefault(ln, e.get("C"))
                elif e.get("T") == t_second:
                    second.setdefault(ln, e.get("C"))
        return first, second

    # totals (T over @P, T under @P)
    overs, unders = _ladder(_TOTALS_GROUPS)
    for ln in sorted(set(overs) & set(unders)):
        r = _row("totals")
        r["over_under_line"], r["home_odds"], r["away_odds"] = float(ln), overs[ln], unders[ln]
        rows.append(r)

    # spreads (T home@P, T away@P; home line L ↔ away line -L)
    home_hc, away_hc = _ladder(_SPREAD_GROUPS)
    for ln in sorted(home_hc):
        opp = round(-ln, 2)
        if opp in away_hc:
            r = _row("spreads")
            eff_line = -ln if swapped else ln
            r["handicap_line"] = eff_line
            ho, ao = home_hc[ln], away_hc[opp]
            r["home_odds"], r["away_odds"] = (ao, ho) if swapped else (ho, ao)
            rows.append(r)

    # btts — G19: T180=Yes, T181=No. BUKAN G62! (G62 = Total Goals Over/Under,
    # T13=Over/T14=Under @P=garis — dulu SALAH dikira BTTS → garbage di match timpang,
    # mis. 15770 G62@(13,0.5)=Over0.5=1.03, bukan BTTS). Diverifikasi vs JSON live:
    # Qatar-Switzerland G19=(180:2.36, 181:1.535) ✓ cocok pasar yg dilihat user.
    btts = {e.get("T"): e.get("C") for e in _events(19)}
    yes, no = btts.get(180), btts.get(181)
    if yes and no:
        # Backstop plausibilitas: BTTS riil tak pernah implied >~83% sesisi. Dgn G19
        # benar ini praktis tak pernah trigger; disisakan sbg jaring bila schema berubah.
        if yes < 1.20 or no < 1.20:
            logger.warning(
                f"[1xBet] BTTS ditolak (implausible @ G19): yes={yes} no={no} → drop, fallback baseline"
            )
        else:
            r = _row("btts")
            r["home_odds"], r["away_odds"] = yes, no   # yes→home_odds, no→away_odds (konsisten Sofascore)
            rows.append(r)

    # double_chance (G8: T4=1X, T5=12, T6=X2) — anchor EU +1 (market_service).
    # Format konsisten Sofascore: home_odds=1X, away_odds=X2, draw_odds=12.
    dc = {e.get("T"): e.get("C") for e in _events(8)}
    if dc.get(4) and dc.get(6):
        r = _row("double_chance")
        one_x, x_two, one_two = dc.get(4), dc.get(6), dc.get(5)
        if swapped:
            one_x, x_two = x_two, one_x   # 1X↔X2 saat orientasi kebalik (12 simetris)
        r["home_odds"], r["away_odds"], r["draw_odds"] = one_x, x_two, one_two
        rows.append(r)

    return rows


def fetch_match_odds(home: str, away: str, league: str = "", match_date=None) -> list[dict]:
    """Resolve + fetch + parse → list dict siap MatchOdds. [] bila tak ketemu/gagal."""
    gid, swap = resolve_game_id(home, away, match_date, league)
    if not gid:
        return []
    d = _get(f"{_LINEFEED}/GetGameZip",
             {"id": gid, "lng": "en", "isSubGames": "true", "GroupEvents": "true",
              "countevents": 250, "grMode": 4})
    v = (d or {}).get("Value") or {}
    if not v.get("GE"):
        logger.info(f"[1xBet] game {gid} tak ada market")
        return []
    rows = _parse_game(v, swap)
    logger.info(f"[1xBet] {home} vs {away}: {len(rows)} markets "
                f"(match='{v.get('O1')} vs {v.get('O2')}', swap={swap})")
    return rows
