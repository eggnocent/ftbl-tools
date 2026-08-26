"""FotMob lineup fetch, parse, and persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    FotMobMatchLineup,
    FotMobMatchLineupPlayer,
    FotMobMatchLineupRaw,
    Match,
)
from backend.services.match_identity_service import MatchIdentityService


@dataclass
class ParsedLineup:
    teams: list[dict[str, Any]]
    players: list[dict[str, Any]]
    warnings: list[str]


def fetch_fotmob_match_lineup(fotmob_match_id: str, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch FotMob match lineup via the existing FotMob match scraper."""
    from backend.scraper.fotmob_match import scrape_match

    raw = scrape_match(int(fotmob_match_id), swapped=False)
    if raw:
        raw.setdefault("fotmob_match_id", str(fotmob_match_id))
    return raw


def parse_fotmob_lineup(raw: dict[str, Any], match_context: dict[str, Any]) -> ParsedLineup:
    warnings: list[str] = []
    sides = _lineup_sides(raw)
    teams: list[dict[str, Any]] = []
    players: list[dict[str, Any]] = []

    for side in ("home", "away"):
        ctx = match_context[side]
        payload = sides.get(side) or {}
        teams.append({
            "match_id": str(match_context["match_id"]),
            "fotmob_match_id": str(match_context["fotmob_match_id"]),
            "canonical_team_id": int(ctx["canonical_team_id"]),
            "fotmob_team_id": str(ctx["fotmob_team_id"]),
            "team_name": ctx["team_name"],
            "side": side,
            "formation": payload.get("formation"),
            "coach_name": _coach_name(payload),
            **_manager_payload(payload),
        })

        # 'missing' (injured/suspended) diproses DULU → menang dedup atas
        # starter/substitute: lineup pre-match sering "lastStarting11" (XI match
        # LALU) yang masih memuat pemain yg kini suspended/injured → harus tampil
        # di seksi injured, bukan jadi starter basi. Lineup CONFIRMED tak overlap.
        for role, key in (("missing", "missing"), ("starter", "starting"), ("substitute", "bench")):
            for raw_player in payload.get(key) or []:
                parsed = _parse_player(raw_player, role)
                if not parsed.get("fotmob_player_id"):
                    warnings.append(f"missing_fotmob_player_id:{side}:{parsed.get('player_name') or '?'}")
                    continue
                players.append({
                    "match_id": str(match_context["match_id"]),
                    "fotmob_match_id": str(match_context["fotmob_match_id"]),
                    "canonical_team_id": int(ctx["canonical_team_id"]),
                    "fotmob_team_id": str(ctx["fotmob_team_id"]),
                    "side": side,
                    **parsed,
                })

    deduped: dict[tuple[str, str], dict[str, Any]] = {}
    for player in players:
        key = (player["match_id"], player["fotmob_player_id"])
        deduped.setdefault(key, player)
    if len(deduped) != len(players):
        warnings.append("duplicate_players_in_provider_payload")
    return ParsedLineup(teams=teams, players=list(deduped.values()), warnings=warnings)


def upsert_fotmob_lineup_raw(
    db: Session,
    match_id: str | int,
    fotmob_match_id: str | int,
    raw: dict[str, Any],
) -> tuple[FotMobMatchLineupRaw, bool]:
    now = datetime.utcnow()
    row = db.query(FotMobMatchLineupRaw).filter(
        FotMobMatchLineupRaw.match_id == str(match_id),
        FotMobMatchLineupRaw.fotmob_match_id == str(fotmob_match_id),
    ).first()
    inserted = row is None
    if inserted:
        row = FotMobMatchLineupRaw(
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


def upsert_fotmob_match_lineups(
    db: Session,
    rows: list[dict[str, Any]],
) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(FotMobMatchLineup).filter(
            FotMobMatchLineup.match_id == str(payload["match_id"]),
            FotMobMatchLineup.canonical_team_id == int(payload["canonical_team_id"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = FotMobMatchLineup(
                match_id=str(payload["match_id"]),
                canonical_team_id=int(payload["canonical_team_id"]),
            )
            db.add(row)
        for key in (
            "fotmob_match_id",
            "fotmob_team_id",
            "team_name",
            "side",
            "formation",
            "coach_name",
            "manager_name",
            "fotmob_manager_id",
            "manager_profile_url",
            "manager_raw_json",
        ):
            setattr(row, key, payload.get(key))
        row.source = "fotmob"
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def upsert_fotmob_lineup_players(
    db: Session,
    rows: list[dict[str, Any]],
) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(FotMobMatchLineupPlayer).filter(
            FotMobMatchLineupPlayer.match_id == str(payload["match_id"]),
            FotMobMatchLineupPlayer.fotmob_player_id == str(payload["fotmob_player_id"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = FotMobMatchLineupPlayer(
                match_id=str(payload["match_id"]),
                fotmob_player_id=str(payload["fotmob_player_id"]),
            )
            db.add(row)
        for key in (
            "fotmob_match_id",
            "canonical_team_id",
            "fotmob_team_id",
            "player_name",
            "side",
            "lineup_role",
            "shirt_number",
            "position",
            "position_label",
            "grid_position",
            "is_captain",
            "rating",
            "minutes_played",
            "raw_json",
        ):
            value = payload.get(key)
            if key == "is_captain" and value is None:
                value = False
            setattr(row, key, value)
        row.source = "fotmob"
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def scrape_lineup_for_match(db: Session, match_id: str | int, mode: str = "missing_only") -> dict[str, Any]:
    context_result = _match_context(db, match_id)
    if context_result.get("status") != "READY":
        return context_result
    context = context_result["context"]
    fotmob_match_id = context["fotmob_match_id"]

    if mode == "missing_only" and _has_cached_lineup(db, match_id, fotmob_match_id):
        return {
            "status": "SKIPPED_CACHE_HIT",
            "provider": "fotmob",
            "action": "scrape_lineup",
            "match_id": str(match_id),
            "fotmob_match_id": str(fotmob_match_id),
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": True,
            "skipped_reason": "SKIPPED_CACHE_HIT",
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            "lineup_team_rows_inserted": 0,
            "lineup_team_rows_updated": 0,
            "lineup_player_rows_inserted": 0,
            "lineup_player_rows_updated": 0,
            "players_found": _lineup_player_count(db, match_id),
            "starters_found": _lineup_player_count(db, match_id, "starter"),
            "substitutes_found": _lineup_player_count(db, match_id, "substitute"),
            "warnings": [],
        }

    try:
        raw = fetch_fotmob_match_lineup(str(fotmob_match_id), force_refresh=(mode == "force_refresh"))
    except Exception as exc:  # pragma: no cover - live provider guard
        db.rollback()
        return _fetch_failed(match_id, fotmob_match_id, str(exc))
    if not raw:
        return _fetch_failed(match_id, fotmob_match_id, "empty_provider_payload")

    parsed = parse_fotmob_lineup(raw, context)
    raw_row, raw_inserted = upsert_fotmob_lineup_raw(db, match_id, fotmob_match_id, raw)
    team_inserted, team_updated = upsert_fotmob_match_lineups(db, parsed.teams)
    player_inserted, player_updated = upsert_fotmob_lineup_players(db, parsed.players)
    db.commit()

    starters = sum(1 for player in parsed.players if player["lineup_role"] == "starter")
    substitutes = sum(1 for player in parsed.players if player["lineup_role"] == "substitute")
    status = "SUCCESS" if len(parsed.teams) == 2 and parsed.players else "PARTIAL_SUCCESS"
    warnings = list(parsed.warnings)
    if len(parsed.teams) != 2:
        warnings.append("lineup_team_sides_incomplete")
    if not parsed.players:
        warnings.append("lineup_players_empty")
    return {
        "status": status,
        "provider": "fotmob",
        "action": "scrape_lineup",
        "match_id": str(match_id),
        "fotmob_match_id": str(fotmob_match_id),
        "provider_fetch_attempted": True,
        "provider_fetch_success": True,
        "used_cache": False,
        "raw_rows_inserted": 1 if raw_inserted else 0,
        "raw_rows_updated": 0 if raw_inserted else 1,
        "lineup_team_rows_inserted": team_inserted,
        "lineup_team_rows_updated": team_updated,
        "lineup_player_rows_inserted": player_inserted,
        "lineup_player_rows_updated": player_updated,
        "players_found": len(parsed.players),
        "starters_found": starters,
        "substitutes_found": substitutes,
        "warnings": warnings,
        "raw_scraped_at": str(raw_row.scraped_at),
    }


def duplicate_lineup_players(db: Session, match_id: str | int | None = None) -> int:
    q = db.query(
        FotMobMatchLineupPlayer.match_id,
        FotMobMatchLineupPlayer.fotmob_player_id,
        func.count(FotMobMatchLineupPlayer.id).label("n"),
    )
    if match_id is not None:
        q = q.filter(FotMobMatchLineupPlayer.match_id == str(match_id))
    return q.group_by(
        FotMobMatchLineupPlayer.match_id,
        FotMobMatchLineupPlayer.fotmob_player_id,
    ).having(func.count(FotMobMatchLineupPlayer.id) > 1).count()


def _match_context(db: Session, match_id: str | int) -> dict[str, Any]:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {"status": "MATCH_NOT_FOUND", "match_id": str(match_id)}
    deps = MatchIdentityService(db).prepare_fotmob_match_dependencies(int(match_id))
    if deps.get("status") != "READY":
        return {
            "status": deps.get("status", "TEAM_MAPPING_REQUIRED"),
            "match_id": str(match_id),
            "missing": deps.get("missing", []),
        }
    fotmob_match_id = MatchIdentityService(db).resolve_match_provider_id(match_id, "fotmob")
    if not fotmob_match_id:
        return {
            "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
            "match_id": str(match_id),
            "missing": ["fotmob_match_id"],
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
        },
    }


def _lineup_sides(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if isinstance(raw.get("lineups"), dict):
        return {
            "home": raw["lineups"].get("home") or {},
            "away": raw["lineups"].get("away") or {},
        }
    lineup = raw.get("lineup") or (raw.get("content") or {}).get("lineup") or {}

    def side_payload(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "formation": payload.get("formation"),
            "coach": payload.get("coach"),
            "starting": payload.get("starters") or payload.get("starting") or [],
            "bench": payload.get("subs") or payload.get("bench") or [],
            "missing": payload.get("unavailable") or payload.get("missing") or [],
        }

    return {
        "home": side_payload(lineup.get("homeTeam") or {}),
        "away": side_payload(lineup.get("awayTeam") or {}),
    }


def _parse_player(player: dict[str, Any], role: str) -> dict[str, Any]:
    player_id = player.get("fotmob_player_id") or player.get("player_id") or player.get("id")
    name = player.get("player_name") or player.get("name") or player.get("fullName") or ""
    return {
        "fotmob_player_id": str(player_id) if player_id not in (None, "") else None,
        "player_name": name,
        "lineup_role": role,
        "shirt_number": _text(player.get("shirt_number") or player.get("shirtNumber") or player.get("number")),
        "position": _text(player.get("position") or player.get("role") or player.get("positionId")),
        "position_label": _text(player.get("position_label") or player.get("positionLabel")),
        "grid_position": _text(player.get("grid_position") or player.get("gridPosition")),
        "is_captain": bool(player.get("is_captain") or player.get("isCaptain")),
        "rating": _float(player.get("rating")),
        "minutes_played": _int(player.get("minutes_played") or player.get("minutesPlayed")),
        "raw_json": player,
    }


def _coach_name(payload: dict[str, Any]) -> str | None:
    coach = payload.get("coach")
    if isinstance(coach, dict):
        return coach.get("name")
    return coach if isinstance(coach, str) else None


def _manager_payload(payload: dict[str, Any]) -> dict[str, Any]:
    coach = payload.get("coach") or payload.get("manager")
    if not isinstance(coach, dict):
        return {
            "manager_name": coach if isinstance(coach, str) else None,
            "fotmob_manager_id": None,
            "manager_profile_url": None,
            "manager_raw_json": coach if isinstance(coach, dict) else None,
        }
    manager_id = coach.get("id") or coach.get("fotmob_manager_id") or coach.get("playerId")
    profile_url = coach.get("profileUrl") or coach.get("url") or coach.get("href")
    if manager_id and not profile_url:
        name_slug = str(coach.get("name") or "").lower().replace(" ", "-")
        profile_url = f"https://www.fotmob.com/players/{manager_id}/{name_slug}".rstrip("-")
    elif profile_url and str(profile_url).startswith("/"):
        profile_url = f"https://www.fotmob.com{profile_url}"
    return {
        "manager_name": coach.get("name") or coach.get("manager_name"),
        "fotmob_manager_id": str(manager_id) if manager_id not in (None, "") else None,
        "manager_profile_url": profile_url,
        "manager_raw_json": coach,
    }


def _has_cached_lineup(db: Session, match_id: str | int, fotmob_match_id: str | int) -> bool:
    raw = db.query(FotMobMatchLineupRaw.id).filter(
        FotMobMatchLineupRaw.match_id == str(match_id),
        FotMobMatchLineupRaw.fotmob_match_id == str(fotmob_match_id),
    ).first()
    return bool(raw and _lineup_player_count(db, match_id) > 0)


def _lineup_player_count(db: Session, match_id: str | int, role: str | None = None) -> int:
    q = db.query(func.count(FotMobMatchLineupPlayer.id)).filter(
        FotMobMatchLineupPlayer.match_id == str(match_id)
    )
    if role:
        q = q.filter(FotMobMatchLineupPlayer.lineup_role == role)
    return int(q.scalar() or 0)


def _fetch_failed(match_id: str | int, fotmob_match_id: str | int, error: str) -> dict[str, Any]:
    return {
        "status": "FAILED",
        "provider": "fotmob",
        "action": "scrape_lineup",
        "match_id": str(match_id),
        "fotmob_match_id": str(fotmob_match_id),
        "provider_fetch_attempted": True,
        "provider_fetch_success": False,
        "used_cache": False,
        "reason": "PROVIDER_FETCH_FAILED",
        "error": error,
        "warnings": [error],
    }


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ─── Read path untuk pipeline prediksi ────────────────────────────────────────
# Lineup di sistem ini FotMob-only. Tabel legacy `match_lineups` (Sofascore) sudah
# berhenti diisi lineup asli — terukur 2026-08-05: bulan Agustus 0 baris ber-starting
# vs 657 baris STUB (stub = cuma `sofascore_event_id` hasil odds-resolve, tanpa data
# lineup). Tapi `prediction_service` hanya membaca tabel itu, sehingga 111 match
# (17 di antaranya UPCOMING) punya lineup ter-scrape yang tak pernah terlihat pipeline:
# prompt Turn 1 tanpa lineup, Player Module tanpa XI, dan kanal absensi
# (`missing_att_loss`/`gk_absence`) mati — persis yang tercatat di CLAUDE.md sebagai
# "mati karena data", padahal datanya ada di tabel lain.

_MISSING_REASON_LABEL = {"injury": "cedera", "suspension": "suspensi"}


def _formation_groups(formation: str | None, n_outfield: int) -> list[str]:
    """Label posisi per pemain outfield (urut belakang→depan) dari string formasi.

    FotMob menyimpan posisi sebagai KODE GRID numerik ("11", "32", "72", "104"),
    BUKAN label — dan `_pos_group` di formatter/player_module mengharap "GK"/"D…"/
    "F…", sehingga kode mentah akan mengklasifikasi SEMUA pemain jadi MID.

    Pemetaan diturunkan dari FORMASI, bukan dari menebak semantik grid FotMob:
    urutkan kode menaik → yang terkecil GK, sisanya dipotong menurut angka formasi.
    Terverifikasi di dua formasi berbeda (match 23565): "4-4-2" → 11 | 32,34,36,38 |
    72,74,76,78 | 104,106 dan "3-4-2-1" → 11 | 33,35,37 | 62,64,66,68 | 84,86 | 105.
    Baris pertama = DEF, baris terakhir = FWD, sisanya MID.
    """
    lines = [int(x) for x in str(formation or "").split("-") if x.strip().isdigit()]
    if not lines or sum(lines) != n_outfield:
        # Formasi absen/tak konsisten → jangan menebak. "" membuat `_pos_group`
        # jatuh ke MID untuk semua; itu jujur "tak diketahui", bukan klaim salah.
        return [""] * n_outfield
    groups: list[str] = []
    for idx, count in enumerate(lines):
        if idx == 0:
            label = "D"
        elif idx == len(lines) - 1:
            label = "F"
        else:
            label = "M"
        groups.extend([label] * count)
    return groups


def _grid_sort_key(player: FotMobMatchLineupPlayer) -> tuple[int, str]:
    raw = (player.position or "").strip()
    return (int(raw) if raw.isdigit() else 10**6, player.player_name or "")


def load_prediction_lineup(
    db: Session,
    match_id: int | str,
    *,
    as_of: datetime | None = None,
) -> tuple[dict | None, dict | None]:
    """Lineup FotMob → bentuk yang dipakai `prediction_service`/formatter.

    Return (home_lineup, away_lineup) dengan bentuk IDENTIK jalur legacy:
        {"formation": str|None, "starting": [{"name","position","number","player_id"}],
         "bench": [...sama...], "missing": [{"name","type","reason"}]}
    supaya seluruh hilir (prompt Turn 1, Player Module, gate absensi) tak perlu tahu
    sumbernya. (None, None) bila tak ada baris starter — pemanggil lalu fallback ke
    `match_lineups` legacy untuk match historis.

    `player_id` diisi `fotmob_player_id` supaya join player-stats bisa ID-first
    (`_join_lineup_player_stats_id_first`) alih-alih fuzzy nama — jalur legacy
    Sofascore hanya menyimpan nama, jadi ini justru lebih kuat, bukan sekadar setara.
    """
    mid = str(match_id)
    player_query = db.query(FotMobMatchLineupPlayer).filter(
        FotMobMatchLineupPlayer.match_id == mid,
    )
    if as_of is not None:
        # These are current-state rows, not an immutable revision ledger.  If a
        # refresh moved the row past the replay cutoff, the old representation
        # is no longer provable and must fail closed.
        player_query = player_query.filter(
            FotMobMatchLineupPlayer.scraped_at.isnot(None),
            FotMobMatchLineupPlayer.scraped_at <= as_of,
            FotMobMatchLineupPlayer.updated_at.isnot(None),
            FotMobMatchLineupPlayer.updated_at <= as_of,
        )
    players = player_query.all()
    if not players:
        return None, None

    formation_query = db.query(FotMobMatchLineup).filter(
        FotMobMatchLineup.match_id == mid,
    )
    if as_of is not None:
        formation_query = formation_query.filter(
            FotMobMatchLineup.scraped_at.isnot(None),
            FotMobMatchLineup.scraped_at <= as_of,
            FotMobMatchLineup.updated_at.isnot(None),
            FotMobMatchLineup.updated_at <= as_of,
        )
    formations = {row.side: row.formation for row in formation_query.all()}

    out: dict[str, dict] = {}
    for side in ("home", "away"):
        side_players = [p for p in players if (p.side or "").lower() == side]
        starters = sorted(
            (p for p in side_players if (p.lineup_role or "").lower() == "starter"),
            key=_grid_sort_key,
        )
        if not starters:
            continue

        # GK = kode grid terkecil; label sisanya dari formasi.
        groups = ["GK"] + _formation_groups(formations.get(side), max(0, len(starters) - 1))
        starting = [
            {
                "name": p.player_name,
                "position": groups[i] if i < len(groups) else "",
                "number": _int(p.shirt_number),
                "player_id": _int(p.fotmob_player_id),
            }
            for i, p in enumerate(starters)
        ]

        bench = [
            {
                # Cadangan tak punya posisi dalam formasi — "" jujur "tak diketahui",
                # bukan menebak dari kode grid yang memang tak ada untuk mereka.
                "name": p.player_name, "position": "",
                "number": _int(p.shirt_number),
                "player_id": _int(p.fotmob_player_id),
            }
            for p in sorted(
                (p for p in side_players if (p.lineup_role or "").lower() == "substitute"),
                key=_grid_sort_key,
            )
        ]

        missing = []
        for p in side_players:
            if (p.lineup_role or "").lower() != "missing":
                continue
            raw = p.raw_json if isinstance(p.raw_json, dict) else {}
            reason = str(raw.get("reason") or "").lower()
            missing.append({
                "name": p.player_name,
                # Jalur legacy membedakan "missing" vs "doubtful"; FotMob hanya
                # memberi alasan (injury/suspension) tanpa tingkat keraguan, jadi
                # semuanya "missing" — TIDAK menebak "doubtful" yang tak diketahui.
                "type": "missing",
                "reason": _MISSING_REASON_LABEL.get(reason, reason),
                "player_id": _int(p.fotmob_player_id),
                "source": "fotmob",
            })

        out[side] = {
            "formation": formations.get(side),
            "starting": starting,
            "bench": bench,
            "missing": missing,
        }

    return out.get("home"), out.get("away")
