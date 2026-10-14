"""
OddsService — orchestrate fetching, saving, dan value bet detection.

Flow:
  1. fetch_and_save_odds(match_id) → ambil dari 1xBet (sumber TUNGGAL; Sofascore-odds
     & The Odds API dinonaktifkan/dormant). fetch_closing_odds juga 1xBet (CLV).
  2. get_odds_summary(match_id)    → return ringkasan odds untuk prompt Ollama
  3. detect_value_bets(match_id)   → bandingkan Ollama confidence vs implied prob
"""

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from sqlalchemy.orm import Session

from backend.core.eu_anchor import eu_level_from_line as _eu_level
from backend.core.eu_quote import resolve_eu_quote
from backend.core.ah_quote import resolve_ah_quote
from backend.core.totals_quote import resolve_totals_quote
from backend.models.database import Match, MatchOdds, MatchLineup, Prediction

logger = logging.getLogger(__name__)

VALUE_BET_THRESHOLD = 0.07   # edge minimum 7% untuk dianggap value bet
ODDS_BOOKMAKER = "1xBet"
ODDS_STALE_AFTER_HOURS = 24
# Lebar window yang dianggap "satu generasi fetch". fetched_at ditulis per-BARIS
# (datetime.now() dipanggil di dalam loop insert) sehingga satu fetch menghasilkan
# timestamp yang beda mikrodetik — window ini mengelompokkannya kembali.
ODDS_SNAPSHOT_WINDOW_MIN = 5


def matches_final_best_bet(prediction_type: str, prediction_value: str, best_bet: dict | None) -> bool:
    """A VALUE badge belongs only to the final executable selection."""
    if not isinstance(best_bet, dict) or best_bet.get('best_bet_eligible') is not True:
        return False
    if prediction_type != best_bet.get('market'):
        return False
    from backend.services.best_bet_aggressive_service import matches_displayed_contract
    return matches_displayed_contract(
        {prediction_type: {'prediction': prediction_value}}, best_bet
    )


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _match_team(db_name: str, api_name: str) -> bool:
    """Fuzzy match nama tim — toleransi perbedaan ejaan (Tottenham vs Tottenham Hotspur, dll)."""
    return _similarity(db_name, api_name) >= 0.75


def save_odds_from_markets(match_id: int, markets: list[dict], db: Session) -> int:
    """
    Simpan list markets yang sudah di-fetch ke tabel match_odds.
    Digunakan ketika odds sudah di-fetch dalam satu sesi browser bersama lineup.
    Return jumlah baris yang disimpan.
    """
    if not markets:
        return 0
    db.query(MatchOdds).filter(MatchOdds.match_id == match_id).delete()
    saved = 0
    for mkt in markets:
        db.add(MatchOdds(
            match_id=match_id,
            source=mkt["source"],
            bookmaker=mkt["bookmaker"],
            market=mkt["market"],
            home_odds=mkt["home_odds"],
            draw_odds=mkt["draw_odds"],
            away_odds=mkt["away_odds"],
            handicap_line=mkt["handicap_line"],
            over_under_line=mkt["over_under_line"],
            fetched_at=datetime.now(timezone.utc),
        ))
        saved += 1
    db.commit()
    logger.info(f"[Odds] Saved {saved} markets for match {match_id} (from unified scrape)")
    return saved


# Markets yang side-dependent (home/away bermakna sisi tim) — kena flip saat
# orientasi event Sofascore terbalik vs Match kita. totals/cards/corners (over/under)
# dan btts (yes/no) TIDAK side-dependent.
_SIDE_DEPENDENT_MARKETS = {"h2h", "h2h_ht", "spreads", "dnb", "double_chance", "first_to_score"}


def _orientation_swapped(match, event_id: int) -> bool | None:
    """True bila home/away event Sofascore TERBALIK vs Match kita.

    Fuzzy matcher event-id sengaja menerima orientasi kebalik (ESPN vs Sofascore
    kadang beda home/away, terutama NT friendlies) tapi odds dulu disimpan apa
    adanya → terbalik. Return None bila tak bisa dicek (challenge/error) → caller
    simpan apa adanya (perilaku lama).
    """
    try:
        from difflib import SequenceMatcher
        from backend.scraper.sofascore_http import make_session, api_get
        with make_session() as s:
            ev = (api_get(s, f"/event/{event_id}") or {}).get("event") or {}
        sh = (ev.get("homeTeam") or {}).get("name") or ""
        sa = (ev.get("awayTeam") or {}).get("name") or ""
        if not sh or not sa:
            return None

        def _sim(a: str, b: str) -> float:
            a, b = a.lower().strip(), b.lower().strip()
            r = SequenceMatcher(None, a, b).ratio()
            if a in b or b in a:
                r = max(r, 0.85)
            return r

        normal = _sim(match.home_team, sh) + _sim(match.away_team, sa)
        swapped = _sim(match.home_team, sa) + _sim(match.away_team, sh)
        return swapped > normal + 0.1  # margin — flip hanya bila JELAS terbalik
    except Exception as e:
        logger.warning(f"[Odds] orientation check gagal (match {match.id}): {e} — simpan apa adanya")
        return None


def _flip_market_orientation(markets: list[dict]) -> list[dict]:
    """Balik orientasi markets (home↔away; garis AH dinegasikan)."""
    out = []
    for mkt in markets:
        m = dict(mkt)
        if m.get("market") in _SIDE_DEPENDENT_MARKETS:
            m["home_odds"], m["away_odds"] = mkt.get("away_odds"), mkt.get("home_odds")
            if m.get("market") == "spreads" and m.get("handicap_line") is not None:
                m["handicap_line"] = -float(m["handicap_line"])
        out.append(m)
    return out


def _resolve_event_id(match, db: Session) -> int | None:
    """Ambil sofascore_event_id untuk satu match. Decouple odds dari lineup:
    - kalau MatchLineup sudah punya event_id → pakai itu (cache);
    - kalau belum → resolve on-demand via find_event_id (fuzzy team+date) lalu
      simpan ke MatchLineup stub agar tak resolve ulang + dipakai lineup scrape nanti.
    Odds TIDAK lagi butuh lineup discrape lebih dulu.
    """
    lineup = db.query(MatchLineup).filter(MatchLineup.match_id == match.id).first()
    if lineup and lineup.sofascore_event_id:
        return lineup.sofascore_event_id
    if not match.match_date:
        logger.warning(f"[Odds] Match {match.id}: tak ada match_date → tak bisa resolve event_id")
        return None
    from backend.scraper.sofascore import find_event_id
    event_id = find_event_id(match.home_team, match.away_team, match.match_date)
    if not event_id:
        logger.warning(
            f"[Odds] Match {match.id}: event_id Sofascore tak ditemukan "
            f"({match.home_team} vs {match.away_team})"
        )
        return None
    if not lineup:
        lineup = MatchLineup(match_id=match.id)
        db.add(lineup)
    lineup.sofascore_event_id = event_id
    db.commit()
    logger.info(f"[Odds] Match {match.id}: event_id={event_id} di-resolve on-demand + di-cache")
    return event_id


def fetch_and_save_odds(match_id: int, db: Session) -> int:
    """
    Fetch odds dari 1xBet (SATU-SATUNYA sumber) dan simpan ke tabel match_odds.
    1xBet self-resolve game_id (fuzzy team+tanggal via Web_SearchZip) + handle
    orientasi internal → tak butuh Sofascore event_id maupun orientation-flip.
    Return jumlah baris yang disimpan.

    Catatan: jalur Sofascore-odds (scrape_sofascore_odds + _orientation_swapped/
    _flip_market_orientation/_resolve_event_id) dan The Odds API sengaja DI-
    NONAKTIFKAN (dormant) — kode disisakan tapi tak dipanggil. No fallback by design.
    """
    from backend.scraper.oneXbet_odds import fetch_match_odds as _1xbet_odds

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        logger.error(f"Match {match_id} tidak ditemukan")
        return 0

    # ── Sumber tunggal: 1xBet (HTTP JSON LineFeed, no-signing/no-flag; market:
    #    1X2 + AH/EU-HDP ladder + total ladder + BTTS + double-chance). Orientasi
    #    ditangani internal di fetch_match_odds (swap saat resolve game_id). ──
    markets: list[dict] = []
    try:
        markets = _1xbet_odds(match.home_team, match.away_team, match.league, match.match_date)
        if markets:
            logger.info(f"[Odds] Match {match_id}: 1xBet → {len(markets)} markets")
    except Exception as e:
        logger.warning(f"[Odds] 1xBet fetch gagal (non-critical): {e}")

    if not markets:
        logger.warning(f"[Odds] Match {match_id}: tak ada odds dari sumber mana pun — odds lama dipertahankan")
        return 0

    # Hapus odds lama HANYA setelah ada markets baru (jangan kosongkan saat semua gagal)
    db.query(MatchOdds).filter(MatchOdds.match_id == match_id).delete()
    saved = 0
    for mkt in markets:
        db.add(MatchOdds(
            match_id=match_id,
            source=mkt["source"],
            bookmaker=mkt["bookmaker"],
            market=mkt["market"],
            home_odds=mkt["home_odds"],
            draw_odds=mkt["draw_odds"],
            away_odds=mkt["away_odds"],
            handicap_line=mkt["handicap_line"],
            over_under_line=mkt["over_under_line"],
            fetched_at=datetime.now(timezone.utc),
        ))
        saved += 1

    db.commit()
    _src = markets[0].get("source", "?") if markets else "?"
    logger.info(f"[Odds] Saved {saved} markets for match {match_id} (source={_src})")
    return saved


def get_odds_summary(
    match_id: int,
    db: Session,
    *,
    as_of: datetime | None = None,
) -> dict | None:
    """
    Return ringkasan odds yang diformat untuk Ollama prompt.
    {
        "h2h":    {"home": 2.10, "draw": 3.40, "away": 3.20, "count": 5,
                   "implied_home": 0.476, "implied_draw": 0.294, "implied_away": 0.312},
        "totals": {"line": 2.5, "over": 1.85, "under": 1.95,
                   "implied_over": 0.541, "implied_under": 0.513},
        "spreads":{"line": -0.5, "home": 1.90, "away": 1.90,
                   "implied_home": 0.526, "implied_away": 0.526},
        "fetched_at": "...",
        "bookmaker_count": N,
    }
    """
    query = db.query(MatchOdds).filter(MatchOdds.match_id == match_id)
    if as_of is not None:
        # Historical callers pass an UTC-naive cutoff because MatchOdds is
        # stored UTC-naive.  Unknown timestamps are deliberately excluded: a
        # quote whose observation time cannot be proven pre-kickoff is not
        # admissible execution/market evidence.
        query = query.filter(
            MatchOdds.fetched_at.isnot(None),
            MatchOdds.fetched_at <= as_of,
        )
    odds = query.all()
    if not odds:
        return None

    by_market: dict[str, list[MatchOdds]] = {}
    for o in odds:
        by_market.setdefault(o.market, []).append(o)

    # --- Ambil hanya generasi fetch TERBARU, per (market, garis) ---
    # FIX (audit kelas-1 #3): fungsi ini me-_avg SEMUA baris MatchOdds sebuah match.
    # `fetch_and_save_odds` delete-then-insert (satu generasi saja) sehingga aman, TAPI
    # `fetch_closing_odds` APPEND baris baru tanpa menghapus yang lama → tanpa filter ini
    # satu market bisa mencampur kuotasi open & close dalam satu rata-rata.
    #
    # Granularitasnya per-GARIS, bukan per-market: bandar lazim memangkas garis pinggir
    # menjelang kickoff, jadi filter per-market akan MENGHAPUS garis yang hanya ada di
    # generasi lama → ladder terpotong. Itu jauh lebih merusak daripada masalah yang mau
    # diperbaiki: `spreads` = `spreads_lines[0]` (garis terdalam) ikut pindah, dan semua
    # interpolasi hilir (`_build_spreads_implied` neighbor-averaging, `_ah_implied_at`,
    # `_ah_line_implied` anchor EU, `_ou_implied_pct`, `market_implied_lambdas`)
    # mengasumsikan ladder utuh. Per-garis: tiap garis memakai kuotasi TERBARU miliknya
    # sendiri, garis yang tak diquote ulang tetap hidup dengan harga terakhirnya.
    #
    # Window 5 menit mengelompokkan satu generasi: `fetched_at` ditulis per-BARIS
    # (`datetime.now()` di dalam loop konstruksi) sehingga satu fetch menghasilkan
    # timestamp beda mikrodetik — terukur di korpus: rentang tulis terlama dalam satu
    # generasi ≈ 0,03 detik, ~10.000× di bawah window.
    _by_line: dict[tuple, list[MatchOdds]] = {}
    for _o in odds:
        _by_line.setdefault((_o.market, _o.over_under_line, _o.handicap_line), []).append(_o)
    _keep: set[int] = set()
    for _rows in _by_line.values():
        if any(r.fetched_at is None for r in _rows):
            _keep.update(id(r) for r in _rows)   # tak bisa dipisah → perilaku lama
            continue
        _floor = max(r.fetched_at for r in _rows) - timedelta(minutes=ODDS_SNAPSHOT_WINDOW_MIN)
        _keep.update(id(r) for r in _rows if r.fetched_at >= _floor)
    for _mkt, _rows in by_market.items():
        by_market[_mkt] = [r for r in _rows if id(r) in _keep]

    result = {}
    fetched_at = max((o.fetched_at for o in odds), default=None)

    # --- h2h ---
    if "h2h" in by_market:
        rows = by_market["h2h"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        draw_avg = _avg([r.draw_odds for r in rows if r.draw_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        if home_avg and draw_avg and away_avg:
            imp_h = 1 / home_avg
            imp_d = 1 / draw_avg
            imp_a = 1 / away_avg
            total = imp_h + imp_d + imp_a
            sh_h, sh_d, sh_a = _shin_devig([imp_h, imp_d, imp_a])
            result["h2h"] = {
                "home": home_avg, "draw": draw_avg, "away": away_avg,
                "count": len(rows),
                "implied_home": round(sh_h, 4),
                "implied_draw": round(sh_d, 4),
                "implied_away": round(sh_a, 4),
                "vig_pct": round((total - 1) * 100, 2),
            }

    # --- totals (Over/Under goals) — semua line, diindex per line value ---
    if "totals" in by_market:
        rows = by_market["totals"]
        # Group by line
        lines_map: dict = {}
        for r in rows:
            lv = r.over_under_line
            if lv is None:
                continue
            if lv not in lines_map:
                lines_map[lv] = []
            lines_map[lv].append(r)
        totals_lines = []
        for lv in sorted(lines_map.keys()):
            lrows = lines_map[lv]
            over_avg  = _avg([r.home_odds for r in lrows if r.home_odds])
            under_avg = _avg([r.away_odds for r in lrows if r.away_odds])
            if over_avg and under_avg:
                sh_o, sh_u = _shin_devig([1 / over_avg, 1 / under_avg])
                line_fetched_at = max((r.fetched_at for r in lrows if r.fetched_at is not None), default=None)
                totals_lines.append({
                    "line": lv, "over": over_avg, "under": under_avg,
                    "implied_over":  round(sh_o, 4),
                    "implied_under": round(sh_u, 4),
                    "fetched_at": line_fetched_at.isoformat() if line_fetched_at else None,
                })
        if totals_lines:
            # Untuk backward compat: key "totals" tetap pakai line 2.5 jika ada
            main = next((t for t in totals_lines if t["line"] == 2.5), totals_lines[0])
            result["totals"]       = main
            result["totals_lines"] = totals_lines   # semua line untuk prompt

    # --- spreads (Asian Handicap) — semua line ---
    if "spreads" in by_market:
        rows = by_market["spreads"]
        lines_map = {}
        for r in rows:
            lv = r.handicap_line
            if lv is None:
                continue
            if lv not in lines_map:
                lines_map[lv] = []
            lines_map[lv].append(r)
        _raw_by_line: dict[float, tuple[float, float]] = {}
        for lv in sorted(lines_map.keys()):
            lrows = lines_map[lv]
            home_avg = _avg([r.home_odds for r in lrows if r.home_odds])
            away_avg = _avg([r.away_odds for r in lrows if r.away_odds])
            if home_avg and away_avg:
                _raw_by_line[lv] = (home_avg, away_avg)
        _imp_by_line = _build_spreads_implied(_raw_by_line)
        spreads_lines = []
        for lv in sorted(_raw_by_line.keys()):
            home_avg, away_avg = _raw_by_line[lv]
            imp_h, imp_a = _imp_by_line[lv]
            spreads_lines.append({
                "line": lv, "home": home_avg, "away": away_avg,
                "implied_home": imp_h,
                "implied_away": imp_a,
            })
        if spreads_lines:
            result["spreads"]       = spreads_lines[0]   # backward compat
            result["spreads_lines"] = spreads_lines

    # --- double_chance ---
    if "double_chance" in by_market:
        rows = by_market["double_chance"]
        dc = {}
        for key, field in [("1X", "home_odds"), ("X2", "away_odds"), ("12", "draw_odds")]:
            vals = [getattr(r, field) for r in rows if getattr(r, field)]
            avg  = _avg(vals)
            if avg:
                dc[key] = avg
        if dc:
            result["double_chance"] = dc

    # --- draw_no_bet ---
    if "dnb" in by_market:
        rows = by_market["dnb"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        if home_avg and away_avg:
            result["dnb"] = {"home": home_avg, "away": away_avg}

    # --- first half 1X2 ---
    if "h2h_ht" in by_market:
        rows = by_market["h2h_ht"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        draw_avg = _avg([r.draw_odds for r in rows if r.draw_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        if home_avg and draw_avg and away_avg:
            imp_h = 1 / home_avg; imp_d = 1 / draw_avg; imp_a = 1 / away_avg
            tot   = imp_h + imp_d + imp_a
            result["h2h_ht"] = {
                "home": home_avg, "draw": draw_avg, "away": away_avg,
                "implied_home": round(imp_h / tot, 4),
                "implied_draw": round(imp_d / tot, 4),
                "implied_away": round(imp_a / tot, 4),
            }

    # --- cards over/under ---
    if "cards_ou" in by_market:
        rows = by_market["cards_ou"]
        lines_map = {}
        for r in rows:
            lv = r.over_under_line
            if lv is None:
                continue
            if lv not in lines_map:
                lines_map[lv] = []
            lines_map[lv].append(r)
        cards_lines = []
        for lv in sorted(lines_map.keys()):
            lrows = lines_map[lv]
            over_avg  = _avg([r.home_odds for r in lrows if r.home_odds])
            under_avg = _avg([r.away_odds for r in lrows if r.away_odds])
            if over_avg and under_avg:
                imp_o = 1 / over_avg; imp_u = 1 / under_avg; tot = imp_o + imp_u
                cards_lines.append({
                    "line": lv, "over": over_avg, "under": under_avg,
                    "implied_over":  round(imp_o / tot, 4),
                    "implied_under": round(imp_u / tot, 4),
                })
        if cards_lines:
            result["cards_ou"] = cards_lines[0]

    # --- corners over/under ---
    if "corners_ou" in by_market:
        rows = by_market["corners_ou"]
        lines_map = {}
        for r in rows:
            lv = r.over_under_line
            if lv is None:
                continue
            if lv not in lines_map:
                lines_map[lv] = []
            lines_map[lv].append(r)
        corners_lines = []
        for lv in sorted(lines_map.keys()):
            lrows = lines_map[lv]
            over_avg  = _avg([r.home_odds for r in lrows if r.home_odds])
            under_avg = _avg([r.away_odds for r in lrows if r.away_odds])
            if over_avg and under_avg:
                imp_o = 1 / over_avg; imp_u = 1 / under_avg; tot = imp_o + imp_u
                corners_lines.append({
                    "line": lv, "over": over_avg, "under": under_avg,
                    "implied_over":  round(imp_o / tot, 4),
                    "implied_under": round(imp_u / tot, 4),
                })
        if corners_lines:
            result["corners_ou"] = corners_lines[0]

    # --- btts ---
    if "btts" in by_market:
        rows     = by_market["btts"]
        yes_avg  = _avg([r.home_odds for r in rows if r.home_odds])
        no_avg   = _avg([r.away_odds for r in rows if r.away_odds])
        if yes_avg and no_avg:
            sh_y, sh_n = _shin_devig([1 / yes_avg, 1 / no_avg])
            result["btts"] = {
                "home_odds":    yes_avg,
                "away_odds":    no_avg,
                "implied_yes":  round(sh_y, 4),
                "implied_no":   round(sh_n, 4),
            }

    # --- first to score ---
    if "first_to_score" in by_market:
        rows = by_market["first_to_score"]
        home_avg = _avg([r.home_odds for r in rows if r.home_odds])
        away_avg = _avg([r.away_odds for r in rows if r.away_odds])
        no_goal  = _avg([r.draw_odds for r in rows if r.draw_odds])
        if home_avg:
            result["first_to_score"] = {
                "home": home_avg, "away": away_avg, "no_goal": no_goal
            }

    if not result:
        return None

    result["fetched_at"]       = fetched_at.isoformat() if fetched_at else None
    result["bookmaker_count"]  = len(set(o.bookmaker for o in odds))
    # Best Bet uses single-bookmaker physical quotes, never the display average.
    exact = {}
    for row in odds:
        if not _is_1xbet(row) or row.fetched_at is None:
            continue
        if row.market not in {'h2h', 'btts', 'double_chance', 'totals', 'spreads'}:
            continue
        line = row.over_under_line if row.market == 'totals' else row.handicap_line if row.market == 'spreads' else None
        key = (row.market, line)
        if key not in exact or (row.fetched_at, row.id or 0) > (exact[key].fetched_at, exact[key].id or 0):
            exact[key] = row
    result['exact_best_bet_quotes'] = [{
        'market':row.market, 'line':line, 'home':row.home_odds, 'draw':row.draw_odds,
        'away':row.away_odds, 'bookmaker':'1xBet', 'observed_at':row.fetched_at.isoformat(),
        'market_state':'UNKNOWN', 'quote_row_id':row.id,
    } for (_,line),row in exact.items()]
    return result


def _parse_model_prob(pred) -> float | None:
    """
    Ekstrak model probability P(pick) dari reasoning string. Format: 'model=X.X%'.
    Nilai ini P(pick) hasil PySelect — BUKAN confidence (calibrated score).

    Diambil kemunculan TERAKHIR. Jalur cross-market (BTTS Yes→No, O/U Under→Over)
    menulis ulang model/implied/edge pasca-flip di ekor reasoning, jadi token terakhir
    milik pick final; `re.search` lama mengambil token PERTAMA (nilai pra-flip).

    FIX (audit kelas-1 #2): dulu fungsi ini SELALU meng-invert nilai untuk pick BTTS
    "No" — warisan era ketika reasoning menyimpan p_btts_yes. Sejak market_service
    menulis model_pct PER-PICK (`market_service.py:1323`), inversi itu membandingkan
    P(Yes) vs implied_no → edge BTTS No meleset 2×|P(No)−50| pp, cukup untuk mem-flag
    bet kalah sebagai value bet.

    Inversi kini dipertahankan HANYA untuk baris LEGACY, yaitu baris yang ditulis
    sebelum jalur flip menulis ulang `model=`: tag cross ada TAPI tak ada token `model=`
    sesudahnya → token satu-satunya masih milik pick PRA-flip, jadi komplemennya yang
    benar. Berlaku simetris untuk BTTS `[cross→No` (53 baris korpus) dan O/U
    `[cross→Over` (4 baris pra-rewrite 2026-07-03; 2 baris format baru tak kena).
    """
    reasoning = pred.reasoning or ''
    matches = list(re.finditer(r'model=(\d+\.?\d*)%', reasoning))
    if not matches:
        return None
    last = matches[-1]
    prob = float(last.group(1)) / 100.0

    _pv = (pred.prediction_value or "").lower()
    _legacy_flips = (
        ("[cross→No",   pred.prediction_type == "btts" and "no" in _pv),
        ("[cross→Over", pred.prediction_type == "over_under" and "over" in _pv),
    )
    for _tag, _applies in _legacy_flips:
        if not _applies:
            continue
        _pos = reasoning.find(_tag)
        if _pos != -1 and last.start() < _pos:
            prob = 1.0 - prob
            break
    return prob


def detect_value_bets(match_id: int, db: Session) -> list[dict]:
    """
    Bandingkan model probability vs market implied probability.
    Update kolom is_value_bet + value_bet_edge di tabel predictions.
    Return list value bets yang terdeteksi.
    """
    summary = get_odds_summary(match_id, db)
    if not summary:
        return []

    predictions = db.query(Prediction).filter(Prediction.match_id == match_id).all()
    value_bets  = []
    match = db.query(Match).filter(Match.id == match_id).first()
    try:
        final_bet = json.loads(match.best_bet) if match and match.best_bet else None
    except (TypeError, ValueError):
        final_bet = None

    # ── NT x-confed market-divergence guard (audit 15769) ─────────────────────
    # Suppress value-bet saat model 1x2 divergen jauh dari pasar di NT lintas-
    # konfederasi (DC-NT over-correction → phantom edge). Arah pick tak diubah;
    # confidence di-cap terpisah di market_service. Authoritative is_value_bet=False.
    # #1 MARKET-FAMILY-SPECIFIC: suppress PER-MARKET, bukan global. market_service
    # hanya men-tag market yang di-suppress (SIDE selalu; TOTAL hanya bila rapuh/
    # un-anchored). Jadi cek tag di reasoning MASING-MASING prediksi → totals yang
    # dipertahankan (tanpa tag) tetap boleh jadi value bet.
    _GUARD_TAGS = ("[NT-MKT-ANCHOR", "[NT-MKT-DEFER", "[NT-XCONF-DIVERGENCE")
    _any_tag = any(any(t in (p.reasoning or "") for t in _GUARD_TAGS) for p in predictions)
    # Fallback: path TANPA tag (mis. LLM-off backtest) → recompute divergence 1x2;
    # bila fired, suppress SIDE family saja (divergence = sinyal arah, bukan totals).
    _fallback_div_fired = False
    _SIDE_FAMILY = {"1x2", "asian_handicap", "eu_handicap", "double_chance"}
    try:
        from backend.services.market_service import nt_xconf_market_divergence
        _match = db.query(Match).filter(Match.id == match_id).first()
        _h2h_s = summary.get("h2h") if summary else None
        if not _any_tag and _match and _h2h_s and _h2h_s.get("implied_home") is not None:
            _p1x2 = next((p for p in predictions if p.prediction_type == "1x2"), None)
            _mch = re.search(r"H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%",
                             (_p1x2.reasoning or "") if _p1x2 else "")
            if _mch:
                _model_hda = {"Home": float(_mch.group(1)), "Draw": float(_mch.group(2)),
                              "Away": float(_mch.group(3))}
                _mkt_hda = {"Home": _h2h_s["implied_home"] * 100,
                            "Draw": _h2h_s.get("implied_draw", 0.0) * 100,
                            "Away": _h2h_s["implied_away"] * 100}
                _fallback_div_fired, _div_pp = nt_xconf_market_divergence(
                    _match.home_team, _match.away_team, _match.league, _model_hda, _mkt_hda
                )
                if _fallback_div_fired:
                    logger.info(
                        f"[NT-XConf] Match {match_id}: value-bet SIDE-family di-suppress "
                        f"(fallback divergence {_div_pp:+.1f}pp, no tag)"
                    )
    except Exception as _e:
        logger.warning(f"[NT-XConf] divergence guard skipped (non-critical): {_e}")

    def _is_guard_suppressed(pred) -> bool:
        if any(t in (pred.reasoning or "") for t in _GUARD_TAGS):
            return True   # market_service men-tag market ini sbg suppressed
        return _fallback_div_fired and pred.prediction_type in _SIDE_FAMILY

    for pred in predictions:
        # `is_gated` is a structural selector decision.  An attractive market
        # edge remains useful audit context, but never becomes an actionable
        # value bet or appears in the returned value-bet collection.
        if pred.is_gated:
            if pred.is_value_bet:
                logger.info(
                    "[ValueBet] %s %s suppressed: prediction is structurally gated",
                    pred.prediction_type,
                    pred.prediction_value,
                )
            pred.is_value_bet = False
            continue

        implied_prob   = None
        pred_value     = (pred.prediction_value or "").lower()

        if pred.prediction_type == "1x2" and "h2h" in summary:
            h2h = summary["h2h"]
            if "home" in pred_value:
                implied_prob = h2h["implied_home"]
            elif "draw" in pred_value:
                implied_prob = h2h["implied_draw"]
            elif "away" in pred_value:
                implied_prob = h2h["implied_away"]

        elif pred.prediction_type == "over_under" and (
            "totals_lines" in summary or "totals" in summary
        ):
            # Match ke predicted line (e.g. "Under 3.5" → line=3.5), bukan selalu pakai 2.5.
            # Exact quote wajib untuk value bet; interpolasi hanya informatif.
            _lm = re.search(r'(\d+\.?\d*)', pred_value)
            _target_line = float(_lm.group(1)) if _lm else 2.5
            _direction = "Over" if "over" in pred_value else "Under"
            _quote = resolve_totals_quote(
                _target_line,
                _direction,
                summary.get("totals"),
                summary.get("totals_lines"),
            )
            if _quote["executable"]:
                implied_prob = _quote["implied_prob"]
            else:
                logger.info(
                    f"[ValueBet] O/U {pred.prediction_value}: quote source={_quote['source']} "
                    "is not executable; skip edge"
                )

        elif pred.prediction_type == "eu_handicap":
            # EU can be value-bet only through an exact executable equivalent:
            # Double Chance (+1), 1X2 (legacy 0), or AH half-line (-1/-2).
            _side = "Home" if "home" in pred_value else ("Away" if "away" in pred_value else None)
            _m = re.search(r'([+-]?\d+\.?\d*)', pred.prediction_value or "")
            _n = _eu_level(_m.group(1)) if _m else None
            if _side and _n is not None:
                _quote = resolve_eu_quote(_side, _n, summary)
                if _quote["executable"]:
                    implied_prob = _quote["implied_prob"]
                else:
                    logger.debug(
                        f"[ValueBet] EU {pred.prediction_value}: {_quote['status']} "
                        "→ exact quote unavailable, skip"
                    )

        elif pred.prediction_type == "asian_handicap":
            # Sebuah quote AH hanya executable bila ada di garis pilihan persis.
            # Interpolasi/clamp menciptakan kontrak taruhan berbeda, sehingga tidak
            # boleh dipakai untuk edge/value-bet ataupun menimpa derived fields.
            _side = "Home" if "home" in pred_value else ("Away" if "away" in pred_value else None)
            _m = re.search(r'([+-]?\d+\.?\d*)', pred.prediction_value or "")
            if _side and _m:
                _quote = resolve_ah_quote(
                    _side,
                    float(_m.group(1)),
                    summary.get("spreads"),
                    summary.get("spreads_lines"),
                )
                if _quote["executable"]:
                    implied_prob = _quote["implied_prob"]
                else:
                    logger.info(
                        "[ValueBet] AH %s: exact quote unavailable; skip edge",
                        pred.prediction_value,
                    )

        elif pred.prediction_type == "btts" and "btts" in summary:
            btts = summary["btts"]
            if "yes" in pred_value:
                implied_prob = btts["implied_yes"]
            elif "no" in pred_value:
                implied_prob = btts["implied_no"]

        elif pred.prediction_type == "double_chance" and "double_chance" in summary:
            # odds mentah {1X,X2,12} → de-vig sum-2 (3 selection overlap, Σ=2)
            _dc = summary["double_chance"]
            _sel = (pred.prediction_value or "").strip().upper()
            _want = _dc.get(_sel)
            if _want:
                _vals = [_dc.get(k) for k in ("1X", "X2", "12")]
                if all(_vals):
                    _bsum = sum(1.0 / v for v in _vals)
                    implied_prob = (1.0 / _want) * 2.0 / _bsum if _bsum > 0 else 1.0 / _want
                else:
                    implied_prob = 1.0 / _want

        if implied_prob is not None:
            # Gunakan model probability (P(pick) dari PySelect), bukan confidence (calibrated score)
            if pred.prediction_type == "over_under" and pred.probability_policy_version:
                # Versioned rows never fall back to reasoning/confidence.
                model_prob = pred.model_probability
                if model_prob is None or not math.isfinite(model_prob) or not 0 <= model_prob <= 1:
                    pred.is_value_bet = False
                    pred.value_bet_edge = None
                    pred.market_implied_prob = implied_prob
                    continue
            else:
                # Explicit compatibility path for unversioned historical rows.
                model_prob = _parse_model_prob(pred)
                if model_prob is None:
                    model_prob = pred.confidence or 0.0
            edge = model_prob - implied_prob
            is_value = (edge >= VALUE_BET_THRESHOLD
                        and not _is_guard_suppressed(pred)
                        and matches_final_best_bet(
                            pred.prediction_type, pred.prediction_value, final_bet))

            pred.market_implied_prob = round(implied_prob, 4)
            pred.value_bet_edge      = round(edge, 4)
            pred.is_value_bet        = is_value

            if is_value:
                value_bets.append({
                    "prediction_type": pred.prediction_type,
                    "prediction_value": pred.prediction_value,
                    "confidence": pred.confidence or 0.0,
                    "implied_prob": implied_prob,
                    "edge": round(edge * 100, 1),  # dalam %
                })
        elif pred.prediction_type == "over_under":
            # Clear stale derived fields when the selected line has no executable quote.
            pred.market_implied_prob = None
            pred.value_bet_edge = 0.0
            pred.is_value_bet = False
        elif pred.prediction_type in {"asian_handicap", "eu_handicap"}:
            # AH is not a value bet without an exact selected-line quote.  Use
            # null instead of an artificial zero so reports can distinguish an
            # unknown price from a measured no-edge price.  EU obeys the same
            # rule via its exact equivalent contract resolver.
            pred.market_implied_prob = None
            pred.value_bet_edge = None
            pred.is_value_bet = False
        else:
            # A previously flagged binary market must not keep its old badge
            # when its reference quote has disappeared.
            pred.market_implied_prob = None
            pred.value_bet_edge = None
            pred.is_value_bet = False

    db.commit()
    logger.info(f"Value bets detected for match {match_id}: {len(value_bets)}")
    return value_bets


def get_raw_odds(match_id: int, db: Session) -> list[dict]:
    """Return semua baris odds untuk ditampilkan di UI."""
    odds = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
    return [
        {
            "id":              o.id,
            "source":          o.source,
            "bookmaker":       o.bookmaker,
            "market":          o.market,
            "home_odds":       o.home_odds,
            "draw_odds":       o.draw_odds,
            "away_odds":       o.away_odds,
            "handicap_line":   o.handicap_line,
            "over_under_line": o.over_under_line,
            "fetched_at":      o.fetched_at.isoformat() if o.fetched_at else None,
        }
        for o in odds
    ]


def build_1xbet_odds_summary(
    db: Session,
    match_id: int | str,
    *,
    stale_after_hours: int = ODDS_STALE_AFTER_HOURS,
) -> dict:
    """Read latest single-book 1xBet odds snapshot for match detail context."""
    rows = [
        row for row in db.query(MatchOdds).filter(MatchOdds.match_id == int(match_id)).all()
        if _is_1xbet(row)
    ]
    if not rows:
        return {
            "status": "NOT_AVAILABLE",
            "bookmaker": ODDS_BOOKMAKER,
            "latest_snapshot_at": None,
            "markets_available": [],
            "markets": {},
            "warnings": ["ODDS_1XBET_MISSING"],
        }

    dated_rows = [row for row in rows if row.fetched_at is not None]
    if not dated_rows:
        return {
            "status": "INVALID",
            "bookmaker": ODDS_BOOKMAKER,
            "latest_snapshot_at": None,
            "markets_available": sorted({_market_label(row.market) for row in rows}),
            "markets": {},
            "warnings": ["ODDS_1XBET_SNAPSHOT_AT_MISSING"],
        }

    latest_snapshot = max(row.fetched_at for row in dated_rows)
    snapshot_floor = latest_snapshot - timedelta(minutes=5)
    snapshot_rows = [
        row for row in dated_rows
        if row.fetched_at >= snapshot_floor
    ]
    markets = _latest_1xbet_markets(snapshot_rows)
    market_labels = _market_labels(snapshot_rows)
    warnings: list[str] = []
    status = "AVAILABLE"
    age_hours = _snapshot_age_hours(latest_snapshot)
    if age_hours is not None and age_hours > stale_after_hours:
        status = "STALE"
        warnings.append("ODDS_1XBET_STALE")
    if not markets:
        status = "INVALID"
        warnings.append("ODDS_1XBET_NO_VALID_MARKETS")
    return {
        "status": status,
        "bookmaker": ODDS_BOOKMAKER,
        "latest_snapshot_at": latest_snapshot.isoformat(),
        "snapshot_at": latest_snapshot.isoformat(),
        "source": _latest_source(snapshot_rows),
        "markets_available": market_labels,
        "markets": markets,
        "warnings": sorted(set(warnings)),
    }


def _is_1xbet(row: MatchOdds) -> bool:
    bookmaker = _normalize_bookmaker(row.bookmaker)
    source = _normalize_bookmaker(row.source)
    return bookmaker == "1xbet" or source == "1xbet"


def _normalize_bookmaker(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _latest_1xbet_markets(rows: list[MatchOdds]) -> dict:
    markets: dict[str, dict] = {}
    h2h = _latest_market_row(rows, "h2h", require=("home_odds", "draw_odds", "away_odds"))
    if h2h:
        overround = _overround(h2h.home_odds, h2h.draw_odds, h2h.away_odds)
        markets["1x2"] = {
            "home": h2h.home_odds,
            "draw": h2h.draw_odds,
            "away": h2h.away_odds,
            "overround": overround,
            "implied_probability": {
                "home": _implied(h2h.home_odds),
                "draw": _implied(h2h.draw_odds),
                "away": _implied(h2h.away_odds),
            },
        }

    # --- Over/Under: full ladder + main line 2.5 ---
    ou_rows = [row for row in rows if row.market == "totals" and row.over_under_line is not None]
    if ou_rows:
        by_line: dict[float, MatchOdds] = {}
        for row in sorted(ou_rows, key=lambda r: r.fetched_at or datetime.min):
            by_line[row.over_under_line] = row  # latest wins per line
        ou_ladder = []
        for lv, row in sorted(by_line.items()):
            if row.home_odds and row.away_odds:
                ou_ladder.append({
                    "line": lv,
                    "over": row.home_odds,
                    "under": row.away_odds,
                    "implied_over": round(_implied(row.home_odds), 4),
                    "implied_under": round(_implied(row.away_odds), 4),
                })
        if ou_ladder:
            main = next((t for t in ou_ladder if t["line"] == 2.5), ou_ladder[0])
            markets["over_under"] = {
                "over_2_5": main["over"],
                "under_2_5": main["under"],
                "implied_probability": {
                    "over_2_5": main["implied_over"],
                    "under_2_5": main["implied_under"],
                },
                "main_line": main["line"],
                "ladder": ou_ladder,
            }

    btts = _latest_market_row(rows, "btts", require=("home_odds", "away_odds"))
    if btts:
        markets["btts"] = {
            "yes": btts.home_odds,
            "no": btts.away_odds,
            "implied_probability": {
                "yes": _implied(btts.home_odds),
                "no": _implied(btts.away_odds),
            },
        }

    # --- Asian Handicap: full ladder with odds ---
    ah_rows = [row for row in rows if row.market == "spreads" and row.handicap_line is not None]
    if ah_rows:
        by_line_ah: dict[float, MatchOdds] = {}
        for row in sorted(ah_rows, key=lambda r: r.fetched_at or datetime.min):
            by_line_ah[row.handicap_line] = row
        ah_ladder = []
        for lv, row in sorted(by_line_ah.items()):
            if row.home_odds and row.away_odds:
                ah_ladder.append({
                    "line": lv,
                    "home": row.home_odds,
                    "away": row.away_odds,
                    "implied_home": round(_implied(row.home_odds), 4),
                    "implied_away": round(_implied(row.away_odds), 4),
                })
        if ah_ladder:
            # main line = closest to 0 (or least extreme)
            main_ah = min(ah_ladder, key=lambda t: abs(t["line"]))
            markets["asian_handicap"] = {
                "main_line": main_ah["line"],
                "home": main_ah["home"],
                "away": main_ah["away"],
                "implied_home": main_ah["implied_home"],
                "implied_away": main_ah["implied_away"],
                "lines": [t["line"] for t in ah_ladder],
                "ladder": ah_ladder,
            }

    # --- EU Handicap: derived from AH ladder + 1x2 + double_chance ---
    eu_lines: list[dict] = []
    h2h_row = _latest_market_row(rows, "h2h", require=("home_odds", "draw_odds", "away_odds"))
    dc_row = _latest_market_row(rows, "double_chance")
    if h2h_row:
        # EU 0 = 1x2 outright
        eu_lines.append({
            "line": 0,
            "home": h2h_row.home_odds,
            "draw": h2h_row.draw_odds,
            "away": h2h_row.away_odds,
            "label": "EU 0 (1X2)",
            "source": "1x2",
        })
    if dc_row:
        # EU +1 ≈ double_chance (1X=home, X2=away, 12=no-draw)
        if dc_row.home_odds:
            eu_lines.append({"line": 1, "home": dc_row.home_odds, "away": dc_row.away_odds,
                              "label": "EU +1 (1X / X2)", "source": "double_chance"})
    # EU -1/-2 from AH -1.5/-2.5
    if ah_rows and by_line_ah:
        for eu_line, ah_line in [(-1, -1.5), (-2, -2.5)]:
            row = by_line_ah.get(ah_line)
            if row and row.home_odds and row.away_odds:
                eu_lines.append({
                    "line": eu_line,
                    "home": row.home_odds,
                    "away": row.away_odds,
                    "label": f"EU {eu_line} (AH {ah_line})",
                    "source": f"ah_{ah_line}",
                })
    if eu_lines:
        eu_lines.sort(key=lambda t: t["line"])
        markets["eu_handicap"] = {"lines": eu_lines}

    dc = _latest_market_row(rows, "double_chance")
    if dc:
        markets["double_chance"] = {
            "1x": dc.home_odds,
            "12": dc.draw_odds,
            "x2": dc.away_odds,
        }
    return markets


def _latest_market_row(rows: list[MatchOdds], market: str, require: tuple[str, ...] = ()) -> MatchOdds | None:
    candidates = [row for row in rows if row.market == market]
    candidates.sort(key=lambda row: row.fetched_at or datetime.min, reverse=True)
    for row in candidates:
        if all(getattr(row, attr) is not None for attr in require):
            return row
    return candidates[0] if candidates and not require else None


def _line_market_row(
    rows: list[MatchOdds],
    market: str,
    *,
    line_attr: str,
    line_value: float,
) -> MatchOdds | None:
    candidates = [
        row for row in rows
        if row.market == market
        and getattr(row, line_attr) is not None
        and abs(float(getattr(row, line_attr)) - line_value) < 0.001
    ]
    candidates.sort(key=lambda row: row.fetched_at or datetime.min, reverse=True)
    return candidates[0] if candidates else None


def _market_labels(rows: list[MatchOdds]) -> list[str]:
    order = ["1X2", "OVER_UNDER", "BTTS", "AH", "DC"]
    labels = {_market_label(row.market) for row in rows}
    return [label for label in order if label in labels]


def _market_label(market: str | None) -> str:
    return {
        "h2h": "1X2",
        "totals": "OVER_UNDER",
        "btts": "BTTS",
        "spreads": "AH",
        "double_chance": "DC",
    }.get(market or "", (market or "UNKNOWN").upper())


def _latest_source(rows: list[MatchOdds]) -> str | None:
    row = max(rows, key=lambda item: item.fetched_at or datetime.min, default=None)
    return row.source if row else None


def _snapshot_age_hours(snapshot_at: datetime | None) -> float | None:
    if snapshot_at is None:
        return None
    normalized = snapshot_at
    if normalized.tzinfo is not None:
        normalized = normalized.astimezone(timezone.utc).replace(tzinfo=None)
    return (datetime.utcnow() - normalized).total_seconds() / 3600


def _implied(odds_decimal: float | None) -> float | None:
    if not odds_decimal:
        return None
    return round(1.0 / float(odds_decimal), 5)


def _overround(*odds_values: float | None) -> float | None:
    implied = [_implied(value) for value in odds_values]
    if any(value is None for value in implied):
        return None
    return round(sum(float(value) for value in implied), 5)


def _avg(vals: list) -> float | None:
    clean = [v for v in vals if v is not None]
    return round(sum(clean) / len(clean), 3) if clean else None


def _shin_devig(raw_probs: list[float]) -> list[float]:
    """De-vig via Shin (1992/1993) — koreksi favourite-longshot bias.

    Normalisasi proporsional (pi/total) salah secara empiris: margin bandar tidak
    rata — longshot di-shave lebih tebal, sehingga implied longshot ke-overestimate.
    Shin memodelkan proporsi insider z; p_i = (sqrt(z² + 4(1−z)·pi_i²/B) − z) / (2(1−z))
    dengan z dicari (bisection) agar Σp_i = 1. B = Σpi (booksum).

    Fallback ke proporsional bila booksum ≤ 1 (tak ada vig/arb) atau gagal konvergen.
    """
    import math as _math
    B = sum(raw_probs)
    if B <= 1.0 or any(p <= 0 for p in raw_probs):
        t = B or 1.0
        return [p / t for p in raw_probs]

    def _probs(z: float) -> list[float]:
        return [
            (_math.sqrt(z * z + 4.0 * (1.0 - z) * (p * p) / B) - z) / (2.0 * (1.0 - z))
            for p in raw_probs
        ]

    lo, hi = 0.0, 0.5
    # Σp(z=0) = sqrt(B) > 1; Σp turun monoton terhadap z → bisection
    for _ in range(60):
        mid = (lo + hi) / 2
        if sum(_probs(mid)) > 1.0:
            lo = mid
        else:
            hi = mid
    out = _probs((lo + hi) / 2)
    s = sum(out) or 1.0
    return [p / s for p in out]


def _build_spreads_implied(
    raw_by_line: dict[float, tuple[float, float]],
) -> dict[float, tuple[float, float]]:
    """Implied per garis AH dari raw odds ladder — neighbor-averaging (audit AH #1, 2026-07-04).

    Dulu: `_ah_implied_prob` per-garis dgn refund-rate KONSTAN (integer p_ref=0.28
    dari Hegarty & Whelan) diterapkan ke SEMUA garis integer — padahal 28% itu
    rata-rata di MAIN line (P(push) tinggi); di garis dalam P(push)≈0 → implied
    terdistorsi masif (verif 15807: −6.0 raw 6.5%→18.7%; 0.0 raw 92.7%→80.8%) dan
    ladder NON-MONOTONIK (validasi korpus: 62 violasi di 55/62 match ber-ladder) —
    padahal semua interpolasi hilir (_ah_implied_at, _ah_line_implied anchor EU,
    market_implied_lambdas, detect_value_bets) mengasumsikan monotonik.

    Kini: identitas quarter-ball EKSAK di ruang prob efektif (margin diskrit):
      eff(L_int)     = P(m≥−L+1) + 0.5·P(m=−L) = avg(eff(L−0.5), eff(L+0.5))
      eff(L_quarter) = avg(eff(L−0.25), eff(L+0.25))   [definisi split-stake]
    Garis .5 tanpa refund → normalisasi murni valid → jadi BASIS; integer/quarter
    diturunkan dari kuotasi pasar sendiri di tetangga (tanpa konstanta refund).
    Cross-check korpus: di main line, neighbor-avg vs H&W beda ≤0.46pp (konstanta
    0.28 memang valid DI SANA saja). Fallback per-garis ke `_ah_implied_prob`
    (konstanta H&W) hanya bila tetangga tak diquote — lalu DI-CLAMP oleh bracket
    nilai tetangga terdekat yang market-derived (estimasi model-vig tidak boleh
    melanggar urutan yang diberikan pasar; menghapus violasi residual di ekstrem
    ladder, mis. −6.0 fallback vs −5.5 pure).
    """
    imp: dict[float, tuple[float, float]] = {}
    fallback_lines: set[float] = set()
    for lv, (ho, ao) in raw_by_line.items():          # pass 1: half-ball (basis)
        if round(abs(lv) % 1, 2) == 0.5:
            ih = (1 / ho) / (1 / ho + 1 / ao)
            imp[lv] = (round(ih, 4), round(1 - ih, 4))
    for _passfrac, _step in ((0.0, 0.5), (0.25, 0.25), (0.75, 0.25)):
        for lv, (ho, ao) in raw_by_line.items():      # pass 2: integer; pass 3: quarter
            if lv in imp or round(abs(lv) % 1, 2) != _passfrac:
                continue
            lo, hi = round(lv - _step, 2), round(lv + _step, 2)
            if lo in imp and hi in imp:
                ih = round((imp[lo][0] + imp[hi][0]) / 2, 4)
                imp[lv] = (ih, round(1 - ih, 4))
            else:
                imp[lv] = _ah_implied_prob(ho, ao, lv)
                fallback_lines.add(lv)
    for lv, (ho, ao) in raw_by_line.items():          # catch-all: frac non-standar
        if lv not in imp:
            imp[lv] = _ah_implied_prob(ho, ao, lv)
            fallback_lines.add(lv)
    # Clamp fallback: implied_home harus non-decreasing dlm line. Nilai market-derived
    # (half/neighbor-avg) tidak disentuh; hanya estimasi fallback yang dipaksa masuk
    # bracket [max(bawah), min(atas)] dari garis non-fallback.
    if fallback_lines:
        _sorted = sorted(imp.keys())
        for lv in fallback_lines:
            lows = [imp[o][0] for o in _sorted if o < lv and o not in fallback_lines]
            highs = [imp[o][0] for o in _sorted if o > lv and o not in fallback_lines]
            ih = imp[lv][0]
            if lows:
                ih = max(ih, max(lows))
            if highs:
                ih = min(ih, min(highs))
            ih = round(ih, 4)
            if ih != imp[lv][0]:
                imp[lv] = (ih, round(1 - ih, 4))
    return imp


def _ah_implied_prob(home_avg: float, away_avg: float, line_value: float) -> tuple[float, float]:
    """
    Kalkulasi implied probability AH yang benar berdasarkan Hegarty & Whelan (2023/2024).

    Formula standar (1/O normalisasi) hanya valid untuk .5-ball (no refund).
    Untuk lines dengan refund, formula standard MELEBIH-ESTIMASI implied probability
    dan MEREMEHKAN edge sebenarnya.

    Refund rates dari data 84k+ pertandingan (Hegarty & Whelan 2024):
      Integer  (.00): P_refund ≈ 0.28  (full refund jika skor tepat di line)
      .25-ball (.25): P_partial ≈ 0.145 (half stake refund)
      .75-ball (.75): P_partial ≈ 0.130 (half stake refund, sisi berlawanan)
      .5-ball  (.50): P_refund = 0 (no refund — standard formula berlaku)

    Effective probability memperhitungkan push sebagai 0.5x stake kembali:
      eff_home = (1 - P_ref) × O_away/(O_home+O_away) + P_ref × 0.5
      eff_away = (1 - P_ref) × O_home/(O_home+O_away) + P_ref × 0.5

    Untuk equal odds (O_home=O_away), hasilnya identik dengan formula standard.
    Perbedaan muncul untuk unequal odds (favourite side), di mana formula ini
    menghasilkan implied probability lebih RENDAH (~1-1.5pp) → edge lebih TINGGI.
    """
    try:
        frac = round(abs(float(line_value)) % 1, 2)
    except (ValueError, TypeError):
        frac = 0.5  # fallback ke standard

    if frac == 0.5:
        # .5-ball: standard formula (no refund)
        imp_h = 1 / home_avg
        imp_a = 1 / away_avg
        total = imp_h + imp_a
        return round(imp_h / total, 4), round(imp_a / total, 4)

    # Tentukan probabilitas refund berdasarkan tipe line
    if frac == 0.0:
        p_ref = 0.28    # integer: full refund ~28%
    elif frac == 0.25:
        p_ref = 0.145   # .25-ball: half-stake partial refund ~14.5%
    elif frac == 0.75:
        p_ref = 0.130   # .75-ball: half-stake partial refund ~13%
    else:
        # Unknown fraction — fallback ke standard
        imp_h = 1 / home_avg
        imp_a = 1 / away_avg
        total = imp_h + imp_a
        return round(imp_h / total, 4), round(imp_a / total, 4)

    # Hegarty-Whelan formula: eff_prob = P_win + P_refund × 0.5
    denom = home_avg + away_avg
    eff_h = (1 - p_ref) * away_avg / denom + p_ref * 0.5
    eff_a = (1 - p_ref) * home_avg / denom + p_ref * 0.5
    # eff_h + eff_a = (1-p_ref) + p_ref = 1 → already normalized
    return round(eff_h, 4), round(eff_a, 4)


# ── CLV (Closing Line Value) ─────────────────────────────────────────────────
# SINGLE_BOOK mode (keputusan user 2026-06-14): odds full dari 1xBet, tak ada sumber
# sharp/consensus independen. CLV = book_CLV (gerak harga 1xBet entry→close), BUKAN sharp CLV.
ODDS_REFERENCE_MODE = "SINGLE_BOOK"
ODDS_REFERENCE_META = {
    "odds_reference_mode": ODDS_REFERENCE_MODE,
    "independent_anchor_available": False,
    "anchor_source": "1xBet",
    "execution_source": "1xBet",
    "clv_caveat": ("book_CLV = line movement di 1xBet (entry→close), BUKAN bukti mengalahkan "
                   "sharp/consensus market — tak ada sumber sharp."),
}


def build_clv_snapshot(summary: dict | None) -> dict:
    """Freeze the exact odds fields needed by generic CLV.

    Totals retain their full ladder so a non-main selected line can never be
    measured against the backwards-compatible main 2.5 quote.
    """
    snapshot: dict = {}
    for market_key in ("h2h", "spreads", "totals", "btts"):
        market = (summary or {}).get(market_key)
        if not isinstance(market, dict):
            continue
        fields = {
            key: value for key, value in market.items()
            if key.startswith("implied_") or key in ("line", "vig_pct")
        }
        if fields:
            snapshot[market_key] = fields
    totals_lines = []
    for item in (summary or {}).get("totals_lines") or []:
        if not isinstance(item, dict):
            continue
        fields = {
            key: item[key] for key in (
                "line", "over", "under", "implied_over", "implied_under", "fetched_at",
            ) if key in item
        }
        if fields:
            totals_lines.append(fields)
    if totals_lines:
        snapshot["totals_lines"] = totals_lines
    if snapshot:
        snapshot["fetched_at"] = (summary or {}).get("fetched_at")
    return snapshot


def fetch_closing_odds(match_id: int, db: Session) -> int:
    """
    Re-fetch odds (closing snapshot) dan simpan ke Prediction.odds_at_close.
    Dipanggil menjelang / saat kickoff untuk mendapat closing line.
    Return jumlah prediction rows yang di-update.
    """
    import json as _json
    from backend.scraper.oneXbet_odds import fetch_match_odds as _1xbet_odds

    match = db.query(Match).filter(Match.id == match_id).first()
    if not match:
        return 0
    # Sumber tunggal 1xBet (orientasi self-handled). Open & close kini sama-sama
    # 1xBet → CLV line-to-line konsisten (dulu open bisa 1xBet, close Sofascore).
    markets = _1xbet_odds(match.home_team, match.away_team, match.league, match.match_date)
    if not markets:
        logger.warning(f"[CLV] Match {match_id}: no closing odds returned (1xBet)")
        return 0

    # O/U evidence uses only this fetch batch, never the historical summary.
    batch_at = datetime.now(timezone.utc)
    ou_batch = {"totals_lines": []}
    for item in markets:
        if item.get("market") == "totals" and item.get("home_odds") and item.get("away_odds"):
            over, under = float(item["home_odds"]), float(item["away_odds"])
            if over > 1 and under > 1:
                po, pu = _shin_devig([1 / over, 1 / under])
                ou_batch["totals_lines"].append({"line": item.get("over_under_line"),
                    "over": over, "under": under, "implied_over": po, "implied_under": pu,
                    "fetched_at": batch_at.isoformat(), "market_state": item.get("market_state", "UNKNOWN")})

    # Simpan ke MatchOdds juga (baris baru, beda fetched_at)
    for mkt in markets:
        db.add(MatchOdds(
            match_id=match_id,
            source=mkt["source"],
            bookmaker=mkt["bookmaker"],
            market=mkt["market"],
            home_odds=mkt["home_odds"],
            draw_odds=mkt["draw_odds"],
            away_odds=mkt["away_odds"],
            handicap_line=mkt["handicap_line"],
            over_under_line=mkt["over_under_line"],
            fetched_at=datetime.now(timezone.utc),
        ))

    # WAJIB commit dulu: `SessionLocal` dibuat dengan `autoflush=False`
    # (`models/database.py`), jadi `get_odds_summary` — yang query lewat DB — TIDAK
    # akan melihat baris closing yang baru di-`add()` di atas. Tanpa ini snapshot
    # "closing" sebenarnya berisi generasi OPEN (terbukti: satu-satunya match ber-
    # `odds_at_close` di korpus punya 5/5 baris identik byte-per-byte dengan
    # `odds_at_prediction`, padahal harga 1xBet-nya memang bergerak) → CLV ≡ 0.
    # Pakai commit(), BUKAN flush(): `expire_on_commit` default True me-reload
    # `fetched_at` sebagai naive, sedangkan objek pasca-flush menyimpan nilai aware
    # (`datetime.now(timezone.utc)`) sementara baris DB naive → perbandingan
    # `max(fetched_at)` di `get_odds_summary` melempar TypeError.
    db.commit()

    # Build closing snapshot (sama format dengan odds_at_prediction)
    close_summary = get_odds_summary(match_id, db)
    if not close_summary:
        return 0

    _close_snap = build_clv_snapshot(close_summary)
    # Stempel dari snapshot yang BENAR-BENAR dibaca, bukan jam sekarang — kalau tidak,
    # payload basi ikut tampak segar dan kebasian tak terdeteksi dari JSON tersimpan.
    _close_snap["fetched_at"] = _close_snap.get("fetched_at") or datetime.now(timezone.utc).isoformat()
    _close_json = _json.dumps(_close_snap, ensure_ascii=False)

    updated = db.query(Prediction).filter(
        Prediction.match_id == match_id,
    ).update(
        {Prediction.odds_at_close: _close_json},
        synchronize_session="fetch",
    )
    db.commit()
    try:
        from backend.services.ou_forward_evaluation_service import capture_closing_snapshots
        ou_result = capture_closing_snapshots(db, match=match, closing_odds=ou_batch)
        logger.info(
            "[OU-FwdEval] closing match %s: valid=%s retry=%s missing=%s outside_window=%s",
            match_id, ou_result["valid"], ou_result["retry_pending"],
            ou_result["missing_exact_quote"], ou_result["outside_window"],
        )
    except Exception as exc:
        # Closing odds remains useful for the existing generic CLV path even
        # when the isolated exact-line evaluator cannot persist its record.
        logger.warning("[OU-FwdEval] closing snapshot failed match %s: %s", match_id, exc)
    try:
        from backend.services.ah_forward_evaluation_service import capture_closing_snapshot
        ah_result = capture_closing_snapshot(db, match=match, closing_odds=close_summary)
        logger.info(
            "[AH-FwdEval] closing match %s: valid=%s missing=%s outside_window=%s",
            match_id, ah_result["valid"], ah_result["missing_exact_quote"], ah_result["outside_window"],
        )
    except Exception as exc:
        logger.warning("[AH-FwdEval] closing snapshot failed match %s: %s", match_id, exc)
    try:
        from backend.services.btts_forward_evaluation_service import capture_closing_snapshots
        btts_result = capture_closing_snapshots(db, match=match, closing_odds=close_summary)
        logger.info(
            "[BTTS-FwdEval] closing match %s: valid=%s retry=%s missing=%s outside_window=%s",
            match_id, btts_result["valid"], btts_result["retry_pending"],
            btts_result["missing_exact_quote"], btts_result["outside_window"],
        )
    except Exception as exc:
        logger.warning("[BTTS-FwdEval] closing snapshot failed match %s: %s", match_id, exc)
    try:
        from backend.services.best_bet_forward_evaluation_service import capture_closing_snapshots
        bb_result = capture_closing_snapshots(db, match=match, closing_odds=close_summary)
        logger.info(
            "[BestBet-Econ] closing match %s: updated=%s missing=%s",
            match_id, bb_result["updated"], bb_result["missing_exact_quote"],
        )
    except Exception as exc:
        logger.warning("[BestBet-Econ] closing snapshot failed match %s: %s", match_id, exc)
    logger.info(f"[CLV] Closing odds saved for match {match_id}: {updated} predictions updated")
    return updated


def compute_clv(match_id: int, db: Session) -> dict | None:
    """
    CLV = implied_at_close − implied_at_prediction per market per prediction.
    Positif → kita dapat odds lebih baik dari closing (market moved toward us).
    Return dict keyed by prediction_type → {clv_pp, implied_open, implied_close}.
    """
    import json as _json

    preds = db.query(Prediction).filter(Prediction.match_id == match_id).all()
    if not preds:
        return None

    result = {}
    for pred in preds:
        if not pred.odds_at_prediction or not pred.odds_at_close:
            continue
        try:
            snap_open = _json.loads(pred.odds_at_prediction)
            snap_close = _json.loads(pred.odds_at_close)
        except (ValueError, TypeError):
            continue

        imp_open = _get_relevant_implied(pred.prediction_type, pred.prediction_value, snap_open)
        imp_close = _get_relevant_implied(pred.prediction_type, pred.prediction_value, snap_close)

        if imp_open is not None and imp_close is not None:
            # SINGLE_BOOK book_CLV: gerak harga 1xBet entry→close (BUKAN sharp CLV — tak ada
            # sumber sharp/consensus). >0 = entry kita lebih baik dari closing 1xBet sendiri.
            clv_pp = round((imp_close - imp_open) * 100, 2)
            result[pred.prediction_type] = {
                "book_clv_pp": clv_pp,      # SINGLE_BOOK (1xBet entry→close)
                "clv_pp": clv_pp,           # alias back-compat
                "implied_open": round(imp_open * 100, 2),
                "implied_close": round(imp_close * 100, 2),
                "prediction_value": pred.prediction_value,
                "positive": clv_pp > 0,
            }

    if not result:
        return None
    return {**result, "_meta": ODDS_REFERENCE_META}


def _get_relevant_implied(pred_type: str, pred_value: str, snap: dict) -> float | None:
    """Extract implied probability yang relevan dari odds snapshot berdasarkan prediction type."""
    pred_lower = (pred_value or "").lower().strip()

    if pred_type == "1x2":
        h2h = snap.get("h2h", {})
        if "home" in pred_lower:
            return h2h.get("implied_home")
        elif "draw" in pred_lower:
            return h2h.get("implied_draw")
        elif "away" in pred_lower:
            return h2h.get("implied_away")

    elif pred_type == "asian_handicap":
        # Legacy snapshots retain only the main AH line, not the raw exact
        # selected-line quote.  Returning it here would silently turn a
        # different handicap into a fake CLV observation.  Exact AH CLV is
        # recorded in AhForwardEvaluation instead.
        return None

    elif pred_type == "over_under":
        _match = re.search(r"(\d+\.?\d*)", pred_lower)
        _line = float(_match.group(1)) if _match else None
        _key = "implied_over" if "over" in pred_lower else ("implied_under" if "under" in pred_lower else None)
        if _line is None or _key is None:
            return None
        for item in snap.get("totals_lines", []) or []:
            try:
                if abs(float(item.get("line")) - _line) < 1e-9:
                    value = item.get(_key)
                    return float(value) if value is not None else None
            except (TypeError, ValueError):
                continue
        totals = snap.get("totals", {})
        try:
            if abs(float(totals.get("line")) - _line) < 1e-9:
                value = totals.get(_key)
                return float(value) if value is not None else None
        except (TypeError, ValueError):
            pass
        return None

    elif pred_type == "btts":
        btts = snap.get("btts", {})
        if "yes" in pred_lower:
            return btts.get("implied_yes")
        elif "no" in pred_lower:
            return btts.get("implied_no")

    return None


def compute_clv_summary(db: Session, lookback_days: int = 90) -> dict:
    """Aggregate CLV across all matches with both open and close snapshots."""
    import json as _json
    from datetime import timedelta

    cutoff = datetime.utcnow() - timedelta(days=lookback_days)
    preds = db.query(Prediction).filter(
        Prediction.created_at >= cutoff,
        Prediction.odds_at_prediction.isnot(None),
        Prediction.odds_at_close.isnot(None),
    ).all()

    per_market: dict[str, list[float]] = {}
    all_clvs: list[float] = []

    for pred in preds:
        try:
            snap_open = _json.loads(pred.odds_at_prediction)
            snap_close = _json.loads(pred.odds_at_close)
        except (ValueError, TypeError):
            continue

        imp_open = _get_relevant_implied(pred.prediction_type, pred.prediction_value, snap_open)
        imp_close = _get_relevant_implied(pred.prediction_type, pred.prediction_value, snap_close)

        if imp_open is not None and imp_close is not None:
            clv = round((imp_close - imp_open) * 100, 2)
            per_market.setdefault(pred.prediction_type, []).append(clv)
            all_clvs.append(clv)

    def _stats(vals):
        if not vals:
            return None
        import statistics
        return {
            "n": len(vals),
            "mean_pp": round(statistics.mean(vals), 2),
            "median_pp": round(statistics.median(vals), 2),
            "positive_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1),
        }

    return {
        "lookback_days": lookback_days,
        "metric": "book_CLV",   # SINGLE_BOOK (1xBet entry→close), bukan sharp CLV
        **ODDS_REFERENCE_META,
        "total_predictions": len(all_clvs),
        "overall": _stats(all_clvs),
        "per_market": {k: _stats(v) for k, v in per_market.items()},
    }
