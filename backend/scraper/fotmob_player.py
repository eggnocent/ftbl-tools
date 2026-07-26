"""
FotMob player stats scraper.

Sumber UTAMA PlayerStats (menggantikan WhoScored/Sofascore yang rapuh/ke-flag).
Data diambil dari HTML halaman player (Next.js __NEXT_DATA__) — plain HTTP, TANPA
token x-mas. Endpoint /api/playerData lama sudah 404; data live ada di
props.pageProps.fallback['player:{id}'].

Blok yang diambil (ambil semua, jangan sisakan):
- mainLeague.stats        → ringkasan musim (goals/assists/started/matches/minutes/rating/cards)
- firstSeasonStats.statsSection → ~42 deep stats (value + per90 + percentile) musim berjalan
- recentMatches           → log per-match (goals/assists/menit/rating/venue) → venue split + form
- playerInformation       → height/foot/age/country/market value/shirt
- positionDescription     → posisi utama + occurrences
- careerHistory           → senior/youth/NT entries

Output `parse_player()` = dict siap di-upsert ke PlayerStats (lihat routes._save_fotmob_player_stats).
"""
import json
import logging
import re

import requests

logger = logging.getLogger(__name__)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Accept": "text/html,application/xhtml+xml",
    "Referer": "https://www.fotmob.com/",
}
_NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_TIMEOUT = 15

# Mapping localizedTitleId FotMob → kolom PlayerStats (value musim, bukan per90).
# Sisa stat yg tak ke-map tetap tersimpan utuh di season_stats_json.
_STAT_MAP = {
    "goals": "goals",
    "assists": "assists",
    "expected_goals": "xg_total",
    "expected_goals_on_target": "xgot",
    "non_penalty_xg": "npxg",
    "expected_assists": "xa_total",
    "shots": "shots_total",
    "shots_on_target": "shots_on_target_total",
    "headed_shots": "headed_shots_total",
    "chances_created": "chances_created_total",
    "big_chances_created": "big_chances_created_total",
    "accurate_passes": "passes_total",
    "pass_accuracy": "pass_accuracy",
    "accurate_long_balls": "long_balls_total",
    "successful_dribbles": "dribbles_total",
    "dribbles": "dribbles_total",
    "duels_won": "duels_won_total",
    "duels_won_percentage": "duels_won_pct",
    "aerials_won": "aerials_won_total",
    "aerials_won_percentage": "aerial_won_pct",
    "touches": "touches_total",
    "touches_in_opposition_box": "touches_opp_box_total",
    "dispossessed": "dispossessed_total",
    "fouls_won": "fouls_won_total",
    "defensive_actions": "defensive_actions_total",
    "tackles_won": "tackles_total",
    "tackles": "tackles_total",
    "interceptions": "interceptions_total",
    "blocked_scoring_attempt": "blocks_total",
    "recoveries": "recoveries_total",
    "possession_won_final_3rd": "poss_won_final_third_total",
    "fouls_committed": "fouls_total",
    "dribbled_past": "dribbled_past_total",
    "clearances": "clearances_total",
    "clean_sheets": "clean_sheets",
    "goals_conceded": "goals_conceded_on_pitch",
    "expected_goals_conceded": "xg_against_on_pitch",
    "yellow_cards": "yellow_cards",
    "red_cards": "red_cards",
}


def _num(v):
    """Parse '8.95' / '70.4' / 8 → float; None bila gagal."""
    if v is None:
        return None
    try:
        return float(str(v).replace(",", ""))
    except (ValueError, TypeError):
        return None


def fetch_next_data(player_id: int, slug: str = "") -> dict | None:
    """Fetch halaman player → object player dari __NEXT_DATA__. None bila gagal."""
    url = f"https://www.fotmob.com/players/{player_id}" + (f"/{slug}" if slug else "")
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        if r.status_code != 200:
            logger.warning(f"[FotMobPlayer] {player_id} → HTTP {r.status_code}")
            return None
        m = _NEXT_RE.search(r.text)
        if not m:
            logger.warning(f"[FotMobPlayer] {player_id}: __NEXT_DATA__ tak ditemukan")
            return None
        data = json.loads(m.group(1))
        pp = data.get("props", {}).get("pageProps", {})
        P = (pp.get("fallback") or {}).get(f"player:{player_id}") or pp.get("data")
        if not P or not P.get("id"):
            logger.warning(f"[FotMobPlayer] {player_id}: objek player kosong")
            return None
        return P
    except Exception as e:
        logger.warning(f"[FotMobPlayer] {player_id}: fetch gagal: {e}")
        return None


def _walk_stat_items(items: list, out: dict):
    """Rekursif: kumpulkan semua stat leaf {localizedTitleId: {value, per90, percentile, title}}."""
    for it in items or []:
        if it.get("items"):
            _walk_stat_items(it["items"], out)
        elif it.get("localizedTitleId"):
            out[it["localizedTitleId"]] = {
                "title": it.get("title"),
                "value": _num(it.get("statValue")),
                "per90": it.get("per90"),
                "percentile": it.get("percentileRank"),
                "percentile_per90": it.get("percentileRankPer90"),
            }


def _venue_splits(recent: list) -> dict:
    """Hitung split home/away dari recentMatches (goals/assists/rating/menit/apps)."""
    agg = {"home": {"g": 0.0, "a": 0.0, "rt": [], "min": 0, "app": 0},
           "away": {"g": 0.0, "a": 0.0, "rt": [], "min": 0, "app": 0}}
    for m in recent or []:
        if m.get("onBench"):
            continue
        v = "home" if m.get("isHomeTeam") else "away"
        d = agg[v]
        d["g"] += _num(m.get("goals")) or 0
        d["a"] += _num(m.get("assists")) or 0
        rt = _num((m.get("ratingProps") or {}).get("rating"))
        if rt:
            d["rt"].append(rt)
        d["min"] += _num(m.get("minutesPlayed")) or 0
        d["app"] += 1

    def _pack(d):
        app = d["app"] or 0
        per_match = (lambda x: round(x / app, 3) if app else None)
        return {
            "summary": {
                "goals_pg": per_match(d["g"]),
                "assists_pg": per_match(d["a"]),
                "rating": round(sum(d["rt"]) / len(d["rt"]), 2) if d["rt"] else None,
                "appearances": app,
                "minutes": d["min"],
            }
        }
    return {"home": _pack(agg["home"]), "away": _pack(agg["away"])}


def parse_player(P: dict) -> dict:
    """Object FotMob player → record dict (semua field) siap upsert PlayerStats."""
    pid = P.get("id")
    name = P.get("name")
    pos_desc = P.get("positionDescription") or {}
    main_pos = (pos_desc.get("primaryPosition") or {}).get("label") \
        or ((pos_desc.get("positions") or [{}])[0].get("strPos") or {}).get("label")
    prim_team = P.get("primaryTeam") or {}
    ml = P.get("mainLeague") or {}

    # playerInformation → dict by title
    info = {x.get("title"): x.get("value") for x in (P.get("playerInformation") or [])}

    def _info_num(title):
        v = info.get(title)
        return _num(v.get("numberValue")) if isinstance(v, dict) else _num(v)

    # mainLeague.stats (ringkasan)
    summ = {s.get("localizedTitleId"): _num(s.get("value")) for s in (ml.get("stats") or [])}

    # firstSeasonStats deep
    season_items: dict = {}
    fs = P.get("firstSeasonStats") or {}
    _walk_stat_items((fs.get("statsSection") or {}).get("items") or [], season_items)

    def _sv(tid):  # season value
        return (season_items.get(tid) or {}).get("value")

    def _sp90(tid):
        return (season_items.get(tid) or {}).get("per90")

    recent = P.get("recentMatches") or []
    venue = _venue_splits(recent)

    rec = {
        "player_id": pid,
        "player_name": name,
        "team_name": prim_team.get("teamName"),
        "league": ml.get("leagueName"),
        "season": ml.get("season"),
        "source": "fotmob",
        "position": main_pos,
        "age": int(_info_num("Age")) if _info_num("Age") else None,
        # summary musim
        "appearances": int(summ.get("matches_uppercase") or summ.get("matches") or 0) or None,
        "minutes": int(summ.get("minutes_played") or 0) or None,
        "goals": summ.get("goals"),
        "assists": summ.get("assists"),
        "yellow_cards": summ.get("yellow_cards"),
        "red_cards": summ.get("red_cards"),
        "avg_rating": summ.get("rating"),
        # per-90 inti (dari deep stats)
        "xg_pg": _sp90("expected_goals"),
        "xa_pg": _sp90("expected_assists"),
        "shots_pg": _sp90("shots"),
        "key_passes_pg": _sp90("chances_created"),
        "dribbles_pg": _sp90("dribbles") or _sp90("successful_dribbles"),
        "tackles_pg": _sp90("tackles") or _sp90("tackles_won"),
        "interceptions_pg": _sp90("interceptions"),
        "passes_pg": _sp90("accurate_passes"),
        # info pemain
        "height_cm": _info_num("Height"),
        "preferred_foot": (info.get("Preferred foot") or {}).get("fallback") if isinstance(info.get("Preferred foot"), dict) else None,
        "market_value_eur": _info_num("Market value"),
        "shirt_number": int(_info_num("Shirt")) if _info_num("Shirt") else None,
        # split venue (per-tab JSON, kompatibel _get_venue_data)
        "home_stats": json.dumps(venue["home"], ensure_ascii=False),
        "away_stats": json.dumps(venue["away"], ensure_ascii=False),
        "home_goals": venue["home"]["summary"]["goals_pg"],
        "away_goals": venue["away"]["summary"]["goals_pg"],
        "home_rating": venue["home"]["summary"]["rating"],
        "away_rating": venue["away"]["summary"]["rating"],
        "home_appearances": venue["home"]["summary"]["appearances"],
        "away_appearances": venue["away"]["summary"]["appearances"],
        # JSON mentah (jangan sisakan): semua deep stats + log + info + karir
        "season_stats_json": json.dumps(season_items, ensure_ascii=False),
        "shotmap_json": json.dumps(fs.get("shotmap") or [], ensure_ascii=False, default=str),
        "recent_matches_json": json.dumps(recent, ensure_ascii=False, default=str),
        "info_json": json.dumps({
            "playerInformation": P.get("playerInformation"),
            "positionDescription": pos_desc,
            "careerHistory": P.get("careerHistory"),
            "traits": P.get("traits"),
            "injuryInformation": P.get("injuryInformation"),
            "marketValues": P.get("marketValues"),
        }, ensure_ascii=False, default=str),
    }
    # map deep-stat values (musim) ke kolom typed (yg ada di _STAT_MAP)
    for tid, col in _STAT_MAP.items():
        sv = _sv(tid)
        if sv is not None and rec.get(col) is None:
            rec[col] = sv
    # xg_diff (goals - xG, regression signal)
    if rec.get("goals") is not None and rec.get("xg_total") is not None:
        rec["xg_diff"] = round(rec["goals"] - rec["xg_total"], 2)
    return rec


def fetch_player_stats(player_id: int, slug: str = "") -> dict | None:
    """Fetch + parse satu pemain. None bila gagal."""
    P = fetch_next_data(player_id, slug)
    if not P:
        return None
    rec = parse_player(P)
    logger.info(f"[FotMobPlayer] {player_id} {rec.get('player_name')} "
                f"[{rec.get('league')} {rec.get('season')}]: "
                f"G{rec.get('goals')}/xG{rec.get('xg_total')} rating {rec.get('avg_rating')}")
    return rec


def fetch_team_squad(team_id: int) -> list[dict]:
    """Daftar pemain skuad dari halaman team FotMob → [{player_id, name, role}].
    Exclude coach. Squad ada di props.pageProps.fallback['team-{id}'].squad.squad."""
    url = f"https://www.fotmob.com/teams/{team_id}"
    try:
        r = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        if r.status_code != 200:
            logger.warning(f"[FotMobPlayer] squad team {team_id} → HTTP {r.status_code}")
            return []
        m = _NEXT_RE.search(r.text)
        if not m:
            return []
        fb = json.loads(m.group(1)).get("props", {}).get("pageProps", {}).get("fallback", {})
        td = fb.get(f"team-{team_id}") or {}
        groups = (td.get("squad") or {}).get("squad") or []
        out = []
        for g in groups:
            for mem in (g.get("members") or []):
                if (mem.get("role") or {}).get("key") == "coach":
                    continue
                if mem.get("id"):
                    out.append({"player_id": mem["id"], "name": mem.get("name"),
                                "position_group": g.get("title")})
        logger.info(f"[FotMobPlayer] squad team {team_id}: {len(out)} pemain")
        return out
    except Exception as e:
        logger.warning(f"[FotMobPlayer] squad team {team_id} gagal: {e}")
        return []


def save_player_record(rec: dict, db) -> bool:
    """Upsert satu rec ke PlayerStats by (player_id, league, season, source='fotmob').
    Hanya set kolom yang ADA di model (sisanya — yg cuma di JSON — di-skip)."""
    from backend.models.database import PlayerStats
    if not rec or not rec.get("player_id"):
        return False
    cols = {c.name for c in PlayerStats.__table__.columns}
    payload = {k: v for k, v in rec.items() if k in cols and k != "id"}
    # source=fotmob → player_id ADALAH FotMob id. Isi juga fotmob_player_id (str)
    # agar join by-id match FotMobMatchLineupPlayer.fotmob_player_id (predict +
    # detail sheet). Tanpa ini korpus fotmob 0 by-id → name-fallback lambat.
    if "fotmob_player_id" in cols and rec.get("player_id") is not None:
        payload["fotmob_player_id"] = str(rec["player_id"])
    # Stamp waktu scrape → dipakai freshness-skip (hindari re-fetch profil yang baru
    # di-refresh; season stats nyaris tak berubah antar match).
    if "scraped_at" in cols:
        from datetime import datetime as _dt
        payload["scraped_at"] = _dt.utcnow()
    row = (db.query(PlayerStats)
           .filter(PlayerStats.player_id == rec["player_id"],
                   PlayerStats.league == rec.get("league"),
                   PlayerStats.season == rec.get("season"),
                   PlayerStats.source == "fotmob")
           .first())
    if row:
        for k, v in payload.items():
            setattr(row, k, v)
    else:
        db.add(PlayerStats(**payload))
    return True


def scrape_and_save_team(team_id: int, db, delay: float = 1.0) -> int:
    """Scrape seluruh skuad team_id dari FotMob → simpan PlayerStats (source=fotmob).
    Return jumlah pemain tersimpan."""
    import time
    squad = fetch_team_squad(team_id)
    saved = 0
    for i, p in enumerate(squad):
        rec = fetch_player_stats(p["player_id"])
        if rec and save_player_record(rec, db):
            saved += 1
        if i < len(squad) - 1 and delay:
            time.sleep(delay)
    db.commit()
    logger.info(f"[FotMobPlayer] team {team_id}: {saved}/{len(squad)} pemain disimpan")
    return saved
