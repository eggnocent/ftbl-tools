"""FotMob match player-stats fetch, parse, and persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    FotMobMatchLineupPlayer,
    FotMobMatchLineupRaw,
    FotMobMatchPlayerStats,
    FotMobMatchPlayerStatsRaw,
    Match,
    PlayerStats,
)
from backend.services.match_identity_service import MatchIdentityService


@dataclass
class ParsedPlayerStats:
    players: list[dict[str, Any]]
    warnings: list[str]


def fetch_fotmob_match_player_stats(fotmob_match_id: str, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch full FotMob match content, including playerStats."""
    from backend.scraper.fotmob_match import fetch_match_content

    content = fetch_match_content(str(fotmob_match_id))
    if content:
        content.setdefault("fotmob_match_id", str(fotmob_match_id))
    return content


def parse_fotmob_player_stats(raw: dict[str, Any], match_context: dict[str, Any]) -> ParsedPlayerStats:
    content = _content(raw)
    player_stats = content.get("playerStats") or raw.get("playerStats") or {}
    lineup_index = _lineup_index(content, match_context)
    warnings: list[str] = []
    rows: list[dict[str, Any]] = []

    for raw_pid, payload in player_stats.items():
        if not isinstance(payload, dict):
            continue
        player_id = _text(payload.get("id") or raw_pid)
        if not player_id:
            warnings.append("PLAYER_STATS_MISSING_PLAYER_ID")
            continue

        team_id = _text(payload.get("teamId") or payload.get("team_id"))
        side = _side_from_team_id(team_id, match_context) or (lineup_index.get(player_id) or {}).get("side")
        if side not in {"home", "away"}:
            warnings.append(f"PLAYER_STATS_SIDE_UNKNOWN:{player_id}")
            continue
        side_ctx = match_context[side]
        lineup_meta = lineup_index.get(player_id) or {}
        if not lineup_meta.get("from_lineup"):
            warnings.append(f"PLAYER_STATS_WITHOUT_LINEUP_PLAYER:{player_id}")

        metrics = _flatten_player_stats(payload)
        row = {
            "match_id": str(match_context["match_id"]),
            "fotmob_match_id": str(match_context["fotmob_match_id"]),
            "canonical_team_id": int(side_ctx["canonical_team_id"]),
            "fotmob_team_id": str(side_ctx["fotmob_team_id"]),
            "fotmob_player_id": player_id,
            "player_name": payload.get("name") or lineup_meta.get("player_name") or "",
            "side": side,
            "minutes_played": _int(_metric_value(metrics, "Minutes played")),
            "starter": lineup_meta.get("starter"),
            "substitute": lineup_meta.get("substitute"),
            "position": _text(lineup_meta.get("position") or payload.get("usualPosition") or payload.get("usualPositionId")),
            "position_label": _text(lineup_meta.get("position_label")),
            "rating": _float(_metric_value(metrics, "FotMob rating") or _nested(payload, "rating", "num")),
            "goals": _float(_metric_value(metrics, "Goals")),
            "assists": _float(_metric_value(metrics, "Assists")),
            "shots": _float(_metric_value(metrics, "Total shots", "Shots", "Shotmap")),
            "shots_on_target": _float(_metric_value(metrics, "Shots on target")),
            "xg": _float(_metric_value(metrics, "Expected goals (xG)", "Expected goals", "xG")),
            "xa": _float(_metric_value(metrics, "Expected assists (xA)", "Expected assists", "xA")),
            "passes": _float(_metric_total(metrics, "Accurate passes") or _metric_value(metrics, "Passes")),
            "accurate_passes": _float(_metric_value(metrics, "Accurate passes")),
            "pass_accuracy": _pass_accuracy(metrics),
            "chances_created": _float(_metric_value(metrics, "Chances created", "Key passes")),
            "tackles": _float(_metric_value(metrics, "Tackles won", "Tackles")),
            "interceptions": _float(_metric_value(metrics, "Interceptions")),
            "clearances": _float(_metric_value(metrics, "Clearances")),
            "blocks": _float(_metric_value(metrics, "Blocks")),
            "duels_won": _float(_metric_value(metrics, "Duels won", "Ground duels won")),
            "duels_lost": _float(_metric_value(metrics, "Duels lost")),
            "aerials_won": _float(_metric_value(metrics, "Aerial duels won", "Aerials won")),
            "fouls_committed": _float(_metric_value(metrics, "Fouls committed")),
            "fouls_won": _float(_metric_value(metrics, "Was fouled", "Fouls won")),
            "yellow_cards": _float(_metric_value(metrics, "Yellow cards", "Yellow card")),
            "red_cards": _float(_metric_value(metrics, "Red cards", "Red card")),
            "saves": _float(_metric_value(metrics, "Saves")),
            "goals_conceded": _float(_metric_value(metrics, "Goals conceded")),
            "raw_stats_json": {
                "stats": metrics,
                "shotmap": payload.get("shotmap") or [],
                "raw_player": payload,
            },
        }
        rows.append(row)

    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        deduped.setdefault((row["match_id"], row["fotmob_player_id"]), row)
    if len(deduped) != len(rows):
        warnings.append("DUPLICATE_PLAYER_STATS_IN_PROVIDER_PAYLOAD")
    return ParsedPlayerStats(players=list(deduped.values()), warnings=sorted(set(warnings)))


def upsert_fotmob_player_stats_raw(
    db: Session,
    match_id: str | int,
    fotmob_match_id: str | int,
    raw: dict[str, Any],
) -> tuple[FotMobMatchPlayerStatsRaw, bool]:
    now = datetime.utcnow()
    row = db.query(FotMobMatchPlayerStatsRaw).filter(
        FotMobMatchPlayerStatsRaw.match_id == str(match_id),
        FotMobMatchPlayerStatsRaw.fotmob_match_id == str(fotmob_match_id),
    ).first()
    inserted = row is None
    if inserted:
        row = FotMobMatchPlayerStatsRaw(
            match_id=str(match_id),
            fotmob_match_id=str(fotmob_match_id),
            provider="fotmob",
        )
        db.add(row)
    row.raw_json = raw
    row.scraped_at = now
    row.updated_at = now
    db.flush()
    return row, inserted


def upsert_fotmob_match_player_stats(db: Session, rows: list[dict[str, Any]]) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(FotMobMatchPlayerStats).filter(
            FotMobMatchPlayerStats.match_id == str(payload["match_id"]),
            FotMobMatchPlayerStats.fotmob_player_id == str(payload["fotmob_player_id"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = FotMobMatchPlayerStats(
                match_id=str(payload["match_id"]),
                fotmob_player_id=str(payload["fotmob_player_id"]),
            )
            db.add(row)
        for key in _PLAYER_STAT_COLUMNS:
            setattr(row, key, payload.get(key))
        row.source = "fotmob"
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def scrape_player_stats_for_match(db: Session, match_id: str | int, mode: str = "missing_only") -> dict[str, Any]:
    context_result = _match_context(db, match_id)
    if context_result.get("status") != "READY":
        return context_result
    context = context_result["context"]
    fotmob_match_id = context["fotmob_match_id"]

    cached = _cached_player_stats_raw(db, match_id, fotmob_match_id)
    if mode == "missing_only" and cached and _player_stats_count(db, match_id) > 0:
        return {
            "status": "SKIPPED_CACHE_HIT",
            "provider": "fotmob",
            "action": "scrape_player_stats",
            "match_id": str(match_id),
            "fotmob_match_id": str(fotmob_match_id),
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": True,
            "skipped_reason": "SKIPPED_CACHE_HIT",
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            "player_stats_rows_inserted": 0,
            "player_stats_rows_updated": 0,
            **_player_stat_counts(db, match_id),
            "warnings": [],
        }

    raw = None
    provider_fetch_attempted = False
    used_cache = False
    if mode == "missing_only":
        raw = cached or _cached_lineup_raw_with_player_stats(db, match_id, fotmob_match_id)
        used_cache = bool(raw)

    if raw is None:
        provider_fetch_attempted = True
        try:
            raw = fetch_fotmob_match_player_stats(str(fotmob_match_id), force_refresh=(mode == "force_refresh"))
        except Exception as exc:  # pragma: no cover - live provider guard
            db.rollback()
            return _fetch_failed(match_id, fotmob_match_id, str(exc))
    if not raw:
        return _fetch_failed(match_id, fotmob_match_id, "empty_provider_payload")
    if not (_content(raw).get("playerStats") or raw.get("playerStats")):
        return _fetch_failed(match_id, fotmob_match_id, "player_stats_missing_in_provider_payload")

    parsed = parse_fotmob_player_stats(raw, context)
    raw_row, raw_inserted = upsert_fotmob_player_stats_raw(db, match_id, fotmob_match_id, raw)
    player_inserted, player_updated = upsert_fotmob_match_player_stats(db, parsed.players)
    db.commit()

    counts = _row_counts(parsed.players, parsed.warnings)
    status = "SUCCESS" if parsed.players else "FAILED"
    if parsed.players and counts["players_without_lineup"] > 0:
        status = "PARTIAL_SUCCESS"
    return {
        "status": status,
        "provider": "fotmob",
        "action": "scrape_player_stats",
        "match_id": str(match_id),
        "fotmob_match_id": str(fotmob_match_id),
        "provider_fetch_attempted": provider_fetch_attempted,
        "provider_fetch_success": provider_fetch_attempted,
        "used_cache": used_cache,
        "raw_rows_inserted": 1 if raw_inserted else 0,
        "raw_rows_updated": 0 if raw_inserted else 1,
        "player_stats_rows_inserted": player_inserted,
        "player_stats_rows_updated": player_updated,
        **counts,
        "warnings": parsed.warnings,
        "raw_scraped_at": str(raw_row.scraped_at),
    }


def scrape_player_stats_from_profiles_for_match(
    db: Session,
    match_id: str | int,
    mode: str = "missing_only",
    delay_seconds: float = 1.0,
    also_season_stats: bool = False,
    season_only: bool = False,
) -> dict[str, Any]:
    """Scrape season stats from FotMob player profile pages for every lineup player.

    Use for pre-match predicted lineups when the match page doesn't have playerStats yet.
    Stores to FotMobMatchPlayerStats with source='fotmob_player_profile'; all numeric
    fields are season totals (not match-specific). Skips players that already have a row
    unless mode='force_refresh'.

    ``also_season_stats``: dari profile yang sama (satu fetch), UPSERT juga ke tabel
    season ``PlayerStats`` (source='fotmob') — dibaca detail sheet + predict player-join.
    ``season_only``: hanya tulis season PlayerStats; lewati write FotMobMatchPlayerStats
    (dipakai saat match-page path sudah isi FotMobMatchPlayerStats utk match ter-main).
    """
    from backend.scraper.fotmob_player import fetch_player_stats as _fetch_profile
    from backend.scraper.fotmob_player import save_player_record as _save_season

    lineup_rows = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    ).all()
    _match = db.query(Match).filter(Match.id == int(match_id)).first() if also_season_stats else None
    _side_team = {
        "home": getattr(_match, "home_team", None),
        "away": getattr(_match, "away_team", None),
    }
    season_saved = 0
    if not lineup_rows:
        return {
            "status": "MATCH_LINEUP_REQUIRED",
            "provider": "fotmob",
            "action": "scrape_player_stats_from_profiles",
            "match_id": str(match_id),
            "missing": ["fotmob_lineup"],
            "player_stats_rows_inserted": 0,
            "player_stats_rows_updated": 0,
            "players_found": 0,
            "warnings": ["MATCH_LINEUP_REQUIRED"],
        }

    fotmob_match_id = lineup_rows[0].fotmob_match_id or ""
    now = datetime.utcnow()
    inserted = updated = skipped = 0
    warnings: list[str] = []

    # ── Phase 1: tentukan siapa yang perlu di-fetch ──────────────────────────
    # Skip fetch mubazir: (a) FMPS sudah ada (missing_only, jalur non-season_only);
    # (b) season PlayerStats baru di-refresh (FOTMOB_PLAYER_FRESH_DAYS) — season
    # stats nyaris tak berubah antar match → tak perlu re-fetch profil.
    import os as _os
    _fresh_days = float(_os.getenv("FOTMOB_PLAYER_FRESH_DAYS", "3"))
    _fresh_cut = (now - timedelta(days=_fresh_days)) if _fresh_days > 0 else None
    _pids = [str(lp.fotmob_player_id) for lp in lineup_rows if lp.fotmob_player_id]
    # Batch lookup (satu query masing-masing) → hindari N full-scan per pemain.
    _fmps_by_pid: dict[str, Any] = {}
    if not season_only and _pids:
        for r in db.query(FotMobMatchPlayerStats).filter(
            FotMobMatchPlayerStats.match_id == str(match_id),
            FotMobMatchPlayerStats.fotmob_player_id.in_(_pids),
        ).all():
            _fmps_by_pid[str(r.fotmob_player_id)] = r
    _fresh_pids: set[str] = set()
    if also_season_stats and _fresh_cut is not None and mode != "force_refresh" and _pids:
        _fresh_pids = {
            str(x[0]) for x in db.query(PlayerStats.fotmob_player_id).filter(
                PlayerStats.source == "fotmob",
                PlayerStats.fotmob_player_id.in_(_pids),
                PlayerStats.scraped_at >= _fresh_cut,
            ).all()
        }
    to_fetch: list[tuple[Any, str, Any]] = []  # (lp, pid, existing_fmps)
    for lp in lineup_rows:
        if not lp.fotmob_player_id:
            warnings.append(f"NO_PLAYER_ID:{lp.player_name or '?'}")
            continue
        pid = str(lp.fotmob_player_id)
        existing = None if season_only else _fmps_by_pid.get(pid)
        fmps_cached = existing is not None and mode == "missing_only" and not season_only
        season_cached = pid in _fresh_pids
        if season_only:
            # tujuan tunggal = season save → skip bila season sudah fresh
            if season_cached:
                skipped += 1
                continue
        else:
            # skip hanya bila FMPS cached DAN (season tak diminta ATAU season fresh)
            if fmps_cached and (not also_season_stats or season_cached):
                skipped += 1
                continue
        to_fetch.append((lp, pid, existing))

    # ── Phase 2: fetch profil PARALEL (I/O-bound; FotMob player page HTTP tanpa
    # token → aman di-thread). Session DB TIDAK disentuh di sini. ──────────────
    _workers = max(1, int(_os.getenv("FOTMOB_PLAYER_WORKERS", "5")))
    fetched: dict[str, dict] = {}
    if to_fetch:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=_workers) as _ex:
            _futs = {_ex.submit(_fetch_profile, int(pid)): pid for (_lp, pid, _e) in to_fetch}
            for _fut in as_completed(_futs):
                _pid = _futs[_fut]
                try:
                    _prof = _fut.result()
                except Exception as _e:
                    _prof = None
                if _prof:
                    fetched[_pid] = _prof
                else:
                    warnings.append(f"PROFILE_FETCH_FAILED:{_pid}")

    # ── Phase 3: tulis DB SEKUENSIAL (SQLAlchemy session tak thread-safe) ─────
    for lp, pid, existing in to_fetch:
        profile = fetched.get(pid)
        if not profile:
            continue

        # Season PlayerStats (source='fotmob') dari profile yang sama — satu fetch.
        if also_season_stats:
            _srec = dict(profile)
            _srec["team_name"] = _side_team.get(lp.side) or profile.get("team_name")
            try:
                if _save_season(_srec, db):
                    season_saved += 1
            except Exception as _e:  # season save best-effort — jangan gagalkan step
                warnings.append(f"SEASON_SAVE_FAILED:{pid}:{_e}")

        if season_only:
            continue

        payload: dict[str, Any] = {
            "fotmob_match_id": str(fotmob_match_id),
            "canonical_team_id": lp.canonical_team_id,
            "fotmob_team_id": lp.fotmob_team_id,
            "player_name": profile.get("player_name") or lp.player_name,
            "side": lp.side,
            "minutes_played": None,
            "starter": lp.lineup_role == "starter",
            "substitute": lp.lineup_role == "substitute",
            "position": lp.position or profile.get("position"),
            "position_label": lp.position_label,
            "rating": profile.get("avg_rating"),
            "goals": profile.get("goals"),
            "assists": profile.get("assists"),
            "xg": profile.get("xg_total"),
            "xa": profile.get("xa_total"),
            "shots": profile.get("shots_total"),
            "shots_on_target": profile.get("shots_on_target_total"),
            "passes": profile.get("passes_total"),
            "accurate_passes": None,
            "pass_accuracy": profile.get("pass_accuracy"),
            "chances_created": profile.get("chances_created_total"),
            "tackles": profile.get("tackles_total"),
            "interceptions": profile.get("interceptions_total"),
            "clearances": profile.get("clearances_total"),
            "blocks": profile.get("blocks_total"),
            "duels_won": profile.get("duels_won_total"),
            "duels_lost": None,
            "aerials_won": profile.get("aerials_won_total"),
            "fouls_committed": profile.get("fouls_total"),
            "fouls_won": profile.get("fouls_won_total"),
            "yellow_cards": profile.get("yellow_cards"),
            "red_cards": profile.get("red_cards"),
            "saves": None,
            "goals_conceded": None,
            "raw_stats_json": {
                "source": "fotmob_player_profile",
                "season": profile.get("season"),
                "league": profile.get("league"),
                "appearances": profile.get("appearances"),
                "season_minutes": profile.get("minutes"),
                "home_stats": profile.get("home_stats"),
                "away_stats": profile.get("away_stats"),
                "season_stats_json": profile.get("season_stats_json"),
                "recent_matches_json": profile.get("recent_matches_json"),
            },
        }

        is_insert = existing is None
        if is_insert:
            row = FotMobMatchPlayerStats(
                match_id=str(match_id),
                fotmob_player_id=pid,
            )
            db.add(row)
        else:
            row = existing
        for key in _PLAYER_STAT_COLUMNS:
            if key in payload:
                setattr(row, key, payload[key])
        row.source = "fotmob_player_profile"
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1

    db.flush()
    db.commit()

    total = inserted + updated
    _ok = total > 0 or (season_only and season_saved > 0)
    return {
        "status": "SUCCESS" if _ok else ("SKIPPED" if skipped == len(lineup_rows) else "FAILED"),
        "provider": "fotmob",
        "action": "scrape_player_stats_from_profiles",
        "match_id": str(match_id),
        "fotmob_match_id": str(fotmob_match_id),
        "players_processed": len(lineup_rows),
        "player_stats_rows_inserted": inserted,
        "player_stats_rows_updated": updated,
        "players_skipped_cache": skipped,
        "players_found": total,
        "players_with_rating": inserted + updated,
        "players_with_minutes": 0,
        "season_playerstats_saved": season_saved,
        "warnings": warnings,
    }


def duplicate_player_stats(db: Session, match_id: str | int | None = None) -> int:
    q = db.query(
        FotMobMatchPlayerStats.match_id,
        FotMobMatchPlayerStats.fotmob_player_id,
        func.count(FotMobMatchPlayerStats.id).label("n"),
    )
    if match_id is not None:
        q = q.filter(FotMobMatchPlayerStats.match_id == str(match_id))
    return q.group_by(
        FotMobMatchPlayerStats.match_id,
        FotMobMatchPlayerStats.fotmob_player_id,
    ).having(func.count(FotMobMatchPlayerStats.id) > 1).count()


_PLAYER_STAT_COLUMNS = (
    "fotmob_match_id",
    "canonical_team_id",
    "fotmob_team_id",
    "player_name",
    "side",
    "minutes_played",
    "starter",
    "substitute",
    "position",
    "position_label",
    "rating",
    "goals",
    "assists",
    "shots",
    "shots_on_target",
    "xg",
    "xa",
    "passes",
    "accurate_passes",
    "pass_accuracy",
    "chances_created",
    "tackles",
    "interceptions",
    "clearances",
    "blocks",
    "duels_won",
    "duels_lost",
    "aerials_won",
    "fouls_committed",
    "fouls_won",
    "yellow_cards",
    "red_cards",
    "saves",
    "goals_conceded",
    "raw_stats_json",
)


def _match_context(db: Session, match_id: str | int) -> dict[str, Any]:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {"status": "MATCH_NOT_FOUND", "match_id": str(match_id)}
    identity = MatchIdentityService(db)
    deps = identity.prepare_fotmob_match_dependencies(int(match_id))
    if deps.get("status") != "READY":
        return {
            "status": deps.get("status", "TEAM_MAPPING_REQUIRED"),
            "match_id": str(match_id),
            "missing": deps.get("missing", []),
        }
    fotmob_match_id = identity.resolve_match_provider_id(match_id, "fotmob")
    if not fotmob_match_id:
        return {
            "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
            "match_id": str(match_id),
            "missing": ["fotmob_match_id"],
            "candidates": identity.find_fotmob_match_candidates(match_id),
        }
    return {
        "status": "READY",
        "context": {
            "match_id": str(match_id),
            "fotmob_match_id": str(fotmob_match_id),
            "home": {
                "canonical_team_id": deps["home"]["canonical_team_id"],
                "fotmob_team_id": deps["home"]["fotmob_team_id"],
                "team_name": match.home_team,
            },
            "away": {
                "canonical_team_id": deps["away"]["canonical_team_id"],
                "fotmob_team_id": deps["away"]["fotmob_team_id"],
                "team_name": match.away_team,
            },
            "lineup_players": _lineup_players(db, match_id),
        },
    }


def _lineup_players(db: Session, match_id: str | int) -> dict[str, dict[str, Any]]:
    rows = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    ).all()
    return {
        str(row.fotmob_player_id): {
            "from_lineup": True,
            "side": row.side,
            "player_name": row.player_name,
            "starter": row.lineup_role == "starter",
            "substitute": row.lineup_role == "substitute",
            "position": row.position,
            "position_label": row.position_label,
        }
        for row in rows
    }


def _content(raw: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw.get("content"), dict):
        return raw["content"]
    if isinstance(raw.get("props"), dict):
        return raw.get("props", {}).get("pageProps", {}).get("content", {}) or raw
    return raw


def _lineup_index(content: dict[str, Any], match_context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out = dict(match_context.get("lineup_players") or {})
    lineup = content.get("lineup") or {}
    for side, team_key in (("home", "homeTeam"), ("away", "awayTeam")):
        team = lineup.get(team_key) or {}
        for role, key in (("starter", "starters"), ("substitute", "subs")):
            for player in team.get(key) or []:
                pid = _text(player.get("id"))
                if not pid:
                    continue
                out[pid] = {
                    "from_lineup": True,
                    "side": side,
                    "player_name": player.get("name"),
                    "starter": role == "starter",
                    "substitute": role == "substitute",
                    "position": _text(player.get("positionId") or player.get("usualPlayingPositionId")),
                    "position_label": _text(player.get("positionLabel")),
                }
    return out


def _flatten_player_stats(payload: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for group in payload.get("stats") or []:
        for label, metric in (group.get("stats") or {}).items():
            metrics[label] = metric
    return metrics


def _metric_value(metrics: dict[str, Any], *labels: str) -> Any:
    for label in labels:
        metric = metrics.get(label)
        if not isinstance(metric, dict):
            continue
        stat = metric.get("stat") or {}
        if "value" in stat:
            return stat.get("value")
    return None


def _metric_total(metrics: dict[str, Any], label: str) -> Any:
    metric = metrics.get(label)
    if not isinstance(metric, dict):
        return None
    stat = metric.get("stat") or {}
    return stat.get("total")


def _pass_accuracy(metrics: dict[str, Any]) -> float | None:
    direct = _float(_metric_value(metrics, "Pass accuracy", "Pass accuracy (%)"))
    if direct is not None:
        return direct / 100 if direct > 1 else direct
    accurate = _float(_metric_value(metrics, "Accurate passes"))
    total = _float(_metric_total(metrics, "Accurate passes"))
    if accurate is None or not total:
        return None
    return round(accurate / total, 5)


def _side_from_team_id(team_id: str | None, match_context: dict[str, Any]) -> str | None:
    if team_id and team_id == str(match_context.get("home", {}).get("fotmob_team_id")):
        return "home"
    if team_id and team_id == str(match_context.get("away", {}).get("fotmob_team_id")):
        return "away"
    return None


def _cached_player_stats_raw(db: Session, match_id: str | int, fotmob_match_id: str | int) -> dict[str, Any] | None:
    row = db.query(FotMobMatchPlayerStatsRaw).filter(
        FotMobMatchPlayerStatsRaw.match_id == str(match_id),
        FotMobMatchPlayerStatsRaw.fotmob_match_id == str(fotmob_match_id),
    ).first()
    return row.raw_json if row else None


def _cached_lineup_raw_with_player_stats(db: Session, match_id: str | int, fotmob_match_id: str | int) -> dict[str, Any] | None:
    row = db.query(FotMobMatchLineupRaw).filter(
        FotMobMatchLineupRaw.match_id == str(match_id),
        FotMobMatchLineupRaw.fotmob_match_id == str(fotmob_match_id),
    ).first()
    if not row:
        return None
    raw = row.raw_json or {}
    return raw if (_content(raw).get("playerStats") or raw.get("playerStats")) else None


def _player_stats_count(db: Session, match_id: str | int) -> int:
    return int(db.query(func.count(FotMobMatchPlayerStats.id)).filter(
        FotMobMatchPlayerStats.match_id == str(match_id)
    ).scalar() or 0)


def _player_stat_counts(db: Session, match_id: str | int) -> dict[str, int]:
    rows = db.query(FotMobMatchPlayerStats).filter(FotMobMatchPlayerStats.match_id == str(match_id)).all()
    return {
        "players_found": len(rows),
        "players_with_rating": sum(1 for row in rows if row.rating is not None),
        "players_with_minutes": sum(1 for row in rows if row.minutes_played is not None),
        "players_without_lineup": sum(1 for row in rows if row.starter is None and row.substitute is None),
    }


def _row_counts(rows: list[dict[str, Any]], warnings: list[str]) -> dict[str, int]:
    return {
        "players_found": len(rows),
        "players_with_rating": sum(1 for row in rows if row.get("rating") is not None),
        "players_with_minutes": sum(1 for row in rows if row.get("minutes_played") is not None),
        "players_without_lineup": sum(1 for warning in warnings if warning.startswith("PLAYER_STATS_WITHOUT_LINEUP_PLAYER")),
    }


def _fetch_failed(match_id: str | int, fotmob_match_id: str | int, error: str) -> dict[str, Any]:
    return {
        "status": "FAILED",
        "provider": "fotmob",
        "action": "scrape_player_stats",
        "match_id": str(match_id),
        "fotmob_match_id": str(fotmob_match_id),
        "provider_fetch_attempted": True,
        "provider_fetch_success": False,
        "used_cache": False,
        "error": error,
        "raw_rows_inserted": 0,
        "raw_rows_updated": 0,
        "player_stats_rows_inserted": 0,
        "player_stats_rows_updated": 0,
        "players_found": 0,
        "players_with_rating": 0,
        "players_with_minutes": 0,
        "players_without_lineup": 0,
        "warnings": [],
    }


def _nested(payload: dict[str, Any], *keys: str) -> Any:
    current: Any = payload
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "")
        if not value or value == "-":
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    number = _float(value)
    return int(number) if number is not None else None
