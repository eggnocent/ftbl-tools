"""One-league WhoScored Tier A scrape transaction.

The API route and the background worker both depend on this module.  It owns
provider discovery, payload validation, compatibility-row updates, canonical
snapshot persistence, and the atomic commit boundary for exactly one league.
"""

from __future__ import annotations

import difflib
import logging
import re
import time
import unicodedata
from typing import Any
from uuid import uuid4

from sqlalchemy import null
from sqlalchemy.orm import Session

from backend.core.tier_a_catalog import get_tier_a_league_by_key
from backend.models.database import TeamCanonical, TeamProviderId, TeamStats
from backend.scraper.espn import canonical_season
from backend.scraper.whoscored_http import WhoScoredChallengeError, close_session
from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
from backend.services.team_identity_service import VERIFIED_STATUSES, identity_team_names
from backend.services import team_stat_ingestion_service
from backend.services.tier_a_whoscored_service import (
    TierAWhoScoredError,
    resolve_stage,
    validate_tier_a_records,
)

logger = logging.getLogger(__name__)


WS_CLUB_NAME_MAP: dict[str, str] = {
    "West Ham": "West Ham United",
    "Wolves": "Wolverhampton Wanderers",
    "Inter": "Internazionale",
    "Roma": "AS Roma",
    "Borussia M.Gladbach": "Borussia Mönchengladbach",
    "FC Koln": "FC Cologne",
    "Rennes": "Stade Rennais",
    "Hull": "Hull City",
    "Hearts": "Heart of Midlothian",
    "Dundee FC": "Dundee",
    "Genk": "Racing Genk",
    "Gent": "KAA Gent",
    "St.Truiden": "Sint-Truidense",
    "Ajax": "Ajax Amsterdam",
    "AVS Futebol SAD": "AVS",
    "FK Akhmat": "Akhmat Grozny",
    "Los Angeles FC": "LAFC",
    "Cambridge U": "Cambridge United",
    "Notts Co.": "Notts County",
    "Athletico Paranaense": "Athletico-PR",
}


def normalize_team_name(value: str) -> str:
    value = (value or "").replace("ß", "ss")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    value = value.replace("ue", "u").replace("oe", "o").replace("ae", "a").replace("ss", "s")
    value = re.sub(r"[^a-z0-9 ]", " ", value)
    drop = {
        "fc", "sc", "cf", "cd", "sd", "sv", "vfl", "vfb", "tsv", "msv",
        "spvgg", "ssv", "afc", "ac", "us", "calcio", "club", "de", "la", "el",
    }
    return " ".join(
        token for token in value.split() if token not in drop and not token.isdigit()
    ).strip()


def team_name_match_score(left: str, right: str) -> float:
    if left == right:
        return 1.0
    ratio = difflib.SequenceMatcher(None, left, right).ratio()
    left_tokens, right_tokens = set(left.split()), set(right.split())
    if left_tokens and right_tokens:
        shared = left_tokens & right_tokens
        if any(len(token) >= 5 for token in shared):
            ratio = max(ratio, len(shared) / min(len(left_tokens), len(right_tokens)))
    return ratio


def save_whoscored_team_stats_club(
    db: Session,
    records: list[dict[str, Any]],
    league_display: str,
    season: str,
    *,
    commit: bool = True,
    create_missing: bool = False,
) -> dict[str, Any]:
    """Write WhoScored-owned fields; Tier A may bootstrap missing season rows.

    Bootstrap is opt-in after provider validation. Other providers' generic
    xG/goals/results remain unknown, never copied from a previous season.
    """
    rows = (
        db.query(TeamStats)
        .filter(TeamStats.league == league_display, TeamStats.season == season)
        .all()
    )
    if not rows and not create_missing:
        logger.warning(
            "[WS-STATS/club] '%s' season %s: no TeamStats rows",
            league_display,
            season,
        )
        return {"saved_teams": 0, "updated_rows": 0, "unmatched": "ALL (no rows)"}

    overall = [
        record
        for record in records
        if record.get("scope") == "Overall" and record.get("xga_pm") is not None
    ]
    provider_ids = {
        str(record.get("team_id") or record.get("teamId"))
        for record in overall
        if record.get("team_id") not in (None, "") or record.get("teamId") not in (None, "")
    }
    canonical_by_provider_id: dict[str, int] = {}
    if provider_ids:
        mappings = (
            db.query(TeamProviderId)
            .join(TeamCanonical, TeamCanonical.id == TeamProviderId.canonical_team_id)
            .filter(
                TeamProviderId.provider == "whoscored",
                TeamProviderId.provider_team_id.in_(provider_ids),
                TeamProviderId.status.in_(VERIFIED_STATUSES),
                TeamCanonical.status != "MERGED",
            )
            .all()
        )
        canonical_by_provider_id = {
            str(mapping.provider_team_id): int(mapping.canonical_team_id)
            for mapping in mappings
        }

    normalized_rows = {row: normalize_team_name(row.team_name) for row in rows}
    saved = 0
    created = 0
    unmatched: list[str] = []
    matched: list[str] = []
    identity_repairs: list[dict[str, Any]] = []
    used_ids: set[int] = set()

    # Split venue dari record scope Home/Away. Scraper sudah mengambilnya; persist
    # kompatibilitas sebelumnya hanya menyimpan Overall sehingga sinyal venue
    # hilang dan λ terpaksa memakai baseline netral. Key = provider team id.
    venue_by_provider_id: dict[str, dict[str, dict[str, Any]]] = {}
    for _rec in records:
        _pid = _rec.get("team_id") or _rec.get("teamId")
        if _pid in (None, ""):
            continue
        _scope = str(_rec.get("scope") or "")
        if _scope in ("Home", "Away"):
            venue_by_provider_id.setdefault(str(_pid), {})[_scope] = _rec

    def apply(record: dict[str, Any], row: TeamStats, ratio: float) -> None:
        nonlocal saved
        used_ids.add(row.id)
        canonical_id = record.get("_canonical_team_id")
        if canonical_id is not None and row.canonical_team_id != canonical_id:
            identity_repairs.append({
                "team_name": row.team_name,
                "old_canonical_team_id": row.canonical_team_id,
                "canonical_team_id": canonical_id,
                "provider_team_id": record.get("_provider_team_id"),
            })
            row.canonical_team_id = canonical_id
        row.ws_xg_per_match = (
            round(record["xg_pm"], 4) if record.get("xg_pm") is not None else None
        )
        row.ws_xga_per_match = round(record["xga_pm"], 4)
        row.ws_xg_apps = int(record["apps"]) if record.get("apps") else None
        row.ws_xg_competition = league_display
        # Venue split (bila scope Home/Away tersedia); None bila tak ada → jalur
        # baca memakai fallback netral seperti sebelumnya.
        venue = venue_by_provider_id.get(str(record.get("_provider_team_id"))) or {}
        home, away = venue.get("Home"), venue.get("Away")
        row.ws_xg_home_pm = round(home["xg_pm"], 4) if home and home.get("xg_pm") is not None else None
        row.ws_xga_home_pm = round(home["xga_pm"], 4) if home and home.get("xga_pm") is not None else None
        row.ws_xg_away_pm = round(away["xg_pm"], 4) if away and away.get("xg_pm") is not None else None
        row.ws_xga_away_pm = round(away["xga_pm"], 4) if away and away.get("xga_pm") is not None else None
        row.ws_xg_home_apps = int(home["apps"]) if home and home.get("apps") else None
        row.ws_xg_away_apps = int(away["apps"]) if away and away.get("apps") else None
        saved += 1
        matched.append(f"{record['_ws_name']}→{row.team_name}({ratio:.2f})")

    prepared: list[dict[str, Any]] = []
    for record in overall:
        provider_name = (record.get("team_name") or "").strip()
        if not provider_name:
            continue
        provider_name = WS_CLUB_NAME_MAP.get(provider_name, provider_name)
        provider_team_id = record.get("team_id") or record.get("teamId")
        provider_team_id = (
            str(provider_team_id) if provider_team_id not in (None, "") else None
        )
        prepared.append({
            **record,
            "_ws_name": provider_name,
            "_wn": normalize_team_name(provider_name),
            "_provider_team_id": provider_team_id,
            "_canonical_team_id": canonical_by_provider_id.get(provider_team_id),
        })

    pending: list[dict[str, Any]] = []
    for record in prepared:
        canonical_id = record.get("_canonical_team_id")
        identity_rows = [row for row in rows if row.id not in used_ids
                         and canonical_id is not None and row.canonical_team_id == canonical_id]
        if not identity_rows and canonical_id is not None:
            names = {normalize_team_name(name) for name in identity_team_names(db, canonical_id)}
            identity_rows = [row for row, name in normalized_rows.items()
                             if row.id not in used_ids and name in names]
        if len(identity_rows) == 1:
            apply(record, identity_rows[0], 1.0)
            continue
        if len(identity_rows) > 1:
            unmatched.append(f"{record['_ws_name']}(ambiguous canonical identity)")
            continue
        exact = [
            row
            for row, normalized in normalized_rows.items()
            if row.id not in used_ids and normalized == record["_wn"]
        ]
        if len(exact) == 1:
            apply(record, exact[0], 1.0)
        else:
            pending.append(record)

    for record in pending:
        best = None
        best_ratio = 0.0
        for row, normalized in normalized_rows.items():
            if row.id in used_ids:
                continue
            ratio = team_name_match_score(record["_wn"], normalized)
            if ratio > best_ratio:
                best, best_ratio = row, ratio
        if best is None or best_ratio < 0.86:
            if create_missing:
                canonical = (db.get(TeamCanonical, record['_canonical_team_id'])
                             if record.get('_canonical_team_id') is not None else None)
                if any(
                    normalized_rows[row] == record['_wn']
                    or (canonical is not None and row.canonical_team_id == canonical.id)
                    for row in rows
                ):
                    unmatched.append(f"{record['_ws_name']}(duplicate or ambiguous target)")
                    continue
                row = TeamStats(
                    team_name=canonical.canonical_name if canonical else record['_ws_name'],
                    canonical_team_id=record.get('_canonical_team_id'),
                    league=league_display, season=season,
                    matches_played=int(record['apps']) if record.get('apps') is not None else null(),
                    wins=null(), draws=null(), losses=null(),
                    goals_for=null(), goals_against=null(),
                )
                db.add(row)
                db.flush()
                rows.append(row)
                normalized_rows[row] = normalize_team_name(row.team_name)
                created += 1
                apply(record, row, 1.0)
                continue
            unmatched.append(f"{record['_ws_name']}({best_ratio:.2f})")
            continue
        apply(record, best, best_ratio)

    if commit:
        db.commit()
    logger.info(
        "[WS-STATS/club] '%s' %s: %s/%s teams updated; unmatched=%s; identity_repairs=%s",
        league_display,
        season,
        saved,
        len(overall),
        unmatched,
        len(identity_repairs),
    )
    return {
        "saved_teams": saved,
        "updated_rows": saved - created,
        "created_rows": created,
        "unmatched": unmatched,
        "matched": matched,
        "identity_repairs": identity_repairs,
    }


def run_tier_a_team_stats(
    db: Session,
    league_key: str,
    *,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    include_xg_venue: bool = True,
    persist: bool = True,
    scrape_job_id: int | None = None,
) -> dict[str, Any]:
    """Fetch, validate, and optionally atomically persist one active Tier A league."""
    league = get_tier_a_league_by_key(league_key)
    if league is None:
        raise TierAWhoScoredError(
            "UNKNOWN_TIER_A_LEAGUE",
            "League tidak terdaftar di katalog Tier A.",
            status_code=400,
            context={"league_key": league_key},
        )

    target_season = canonical_season(league.name)
    resolved = resolve_stage(db, league_key, target_season)

    def fetch(current, attempts: int = 5) -> list[dict[str, Any]]:
        last: list[dict[str, Any]] = []
        for attempt in range(attempts):
            adapter = WhoScoredTeamStatsAdapter(
                stage_id=current.stage_id,
                region_id=current.region_id,
                tournament_id=current.tournament_id,
                season_id=current.season_id,
                competition=current.competition,
                season=current.target_season,
                scopes=scopes,
            )
            last = adapter.fetch(
                close_after=False,
                include_xg_venue=include_xg_venue,
            )
            overall = [record for record in last if record.get("scope") == "Overall"]
            if not overall or all(
                record.get("xg_pm") is not None and record.get("xga_pm") is not None
                for record in overall
            ):
                return last
            if attempt < attempts - 1:
                logger.warning(
                    "[WS-STATS] xG/xGA incomplete attempt %s/%s for %s; retrying fresh session",
                    attempt + 1,
                    attempts,
                    league_key,
                )
                close_session()
                time.sleep(6)
        return last

    try:
        try:
            records = fetch(resolved)
        except WhoScoredChallengeError:
            resolved = resolve_stage(
                db,
                league_key,
                target_season,
                force_discovery=True,
            )
            try:
                records = fetch(resolved)
            except WhoScoredChallengeError as error:
                raise TierAWhoScoredError(
                    "PROVIDER_CHALLENGE",
                    "WhoScored challenge tetap aktif setelah discovery ulang.",
                    status_code=503,
                    context={
                        "league_key": league_key,
                        "target_season": target_season,
                        "provider_season": resolved.provider_season,
                        "stage_id": resolved.stage_id,
                        "season_id": resolved.season_id,
                        "provider_error": str(error),
                    },
                ) from error
    except TierAWhoScoredError:
        raise
    except Exception as error:
        raise TierAWhoScoredError(
            "PROVIDER_TRANSPORT_UNAVAILABLE",
            "WhoScored tidak dapat dihubungi.",
            status_code=503,
            context={
                "league_key": league_key,
                "target_season": target_season,
                "provider_season": resolved.provider_season,
                "stage_id": resolved.stage_id,
                "season_id": resolved.season_id,
                "provider_error": str(error),
            },
        ) from error

    overall = validate_tier_a_records(records, resolved)
    persist_result: dict[str, Any] | None = None
    saved_teams = 0
    snapshot_count = 0
    if persist:
        try:
            persist_result = save_whoscored_team_stats_club(
                db,
                records,
                resolved.competition,
                resolved.target_season,
                commit=False,
                create_missing=True,
            )
            saved_teams = int(persist_result.get("saved_teams") or 0)
            unmatched = persist_result.get("unmatched") or []
            if saved_teams != len(overall) or unmatched:
                raise TierAWhoScoredError(
                    "TEAM_PERSIST_COUNT_MISMATCH",
                    "Jumlah TeamStats tersimpan tidak sama dengan tim dari provider.",
                    status_code=502,
                    context={
                        "league_key": league_key,
                        "target_season": target_season,
                        "provider_season": resolved.provider_season,
                        "stage_id": resolved.stage_id,
                        "season_id": resolved.season_id,
                        "n_teams": len(overall),
                        "saved_teams": saved_teams,
                        "unmatched": unmatched,
                    },
                )
            snapshot_result = team_stat_ingestion_service.persist_whoscored_snapshots(
                db,
                records,
                competition=resolved.competition,
                season=resolved.target_season,
                stage_key=str(resolved.stage_id),
                ingestion_run_id=f"whoscored:{league_key}:{uuid4().hex}",
                scrape_job_id=scrape_job_id,
            )
            snapshot_count = int(snapshot_result.get("persisted") or 0)
            if snapshot_count != len(records):
                raise TierAWhoScoredError(
                    "SNAPSHOT_COUNT_MISMATCH",
                    "Jumlah canonical snapshot tidak sama dengan record provider.",
                    status_code=502,
                    context={
                        "league_key": league_key,
                        "target_season": target_season,
                        "provider_season": resolved.provider_season,
                        "stage_id": resolved.stage_id,
                        "season_id": resolved.season_id,
                        "n_teams": len(overall),
                        "saved_teams": saved_teams,
                        "unmatched": unmatched,
                        "n_records": len(records),
                        "snapshot_count": snapshot_count,
                    },
                )
            persist_result["snapshots"] = snapshot_result
            db.commit()
        except team_stat_ingestion_service.ProviderIdentityConflictError as error:
            db.rollback()
            raise TierAWhoScoredError(
                error.code,
                "Provider team ID bertentangan dengan identitas nama tim.",
                status_code=409,
                context=error.context,
            ) from error
        except TierAWhoScoredError:
            db.rollback()
            raise
        except Exception as error:
            db.rollback()
            raise TierAWhoScoredError(
                "PROVIDER_STATS_PERSIST_FAILED",
                "Transaksi TeamStats dan canonical snapshot gagal.",
                status_code=500,
                context={
                    "league_key": league_key,
                    "target_season": target_season,
                    "provider_season": resolved.provider_season,
                    "stage_id": resolved.stage_id,
                    "season_id": resolved.season_id,
                    "n_teams": len(overall),
                    "provider_error": str(error),
                },
            ) from error

    return {
        "ok": True,
        "status": "success",
        "league": league_key,
        "league_key": league_key,
        "stage_id": resolved.stage_id,
        "season_id": resolved.season_id,
        "competition": resolved.competition,
        "season": resolved.target_season,
        "target_season": target_season,
        "provider_season": resolved.provider_season,
        "discovery_source": resolved.discovery_source,
        "scopes": list(scopes),
        "n_teams": len(overall),
        "n_teams_xga": sum(1 for record in overall if record.get("xga_pm") is not None),
        "n_records": len(records),
        "saved_teams": saved_teams,
        "snapshot_count": snapshot_count,
        "identity_unmapped": len((persist_result or {}).get("snapshots", {}).get("unmapped", [])),
        "persisted": persist_result,
        "warning": None,
        "records": records,
    }
