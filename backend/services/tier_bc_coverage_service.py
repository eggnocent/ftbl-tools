"""Season- and identity-aware coverage read model for SofaScore tiers."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Hashable
from datetime import datetime
from typing import Literal

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.core.league_seasons import canonical_season, canonical_season_from_name
from backend.core.sofascore_team_stats_contract import SOFASCORE_SEASON_FIELDS
from backend.models.database import (
    Match,
    MatchLineup,
    MatchStatistics,
    TeamProviderId,
    TeamStatSnapshot,
    TeamStats,
)
from backend.scraper.espn import LEAGUES as ESPN_LEAGUES, TIER_B_LEAGUES, TIER_C_LEAGUES
from backend.services.canonical_identity_resolver import (
    CanonicalRedirectError,
    effective_snapshot_canonical_id,
    resolve_canonical_id,
)
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    identity_team_names,
    normalize_team_name,
)


Tier = Literal["B", "C"]
ELIGIBLE_SNAPSHOT_STATUSES = {"ELIGIBLE", "READY"}
SENTINEL_SEASONS = ("PIT", "NT_PIT")


def _tier_leagues(tier: Tier) -> list[str]:
    return list(TIER_B_LEAGUES if tier == "B" else TIER_C_LEAGUES)


def _positive(value) -> bool:
    try:
        return value is not None and float(value) > 0
    except (TypeError, ValueError):
        return False


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _latest_seasonal_snapshots(db: Session, league: str) -> list[TeamStatSnapshot]:
    latest = (
        db.query(TeamStatSnapshot)
        .filter(
            TeamStatSnapshot.provider == "sofascore",
            TeamStatSnapshot.competition_name == league,
            TeamStatSnapshot.scope == "overall",
            TeamStatSnapshot.ingestion_run_id.like("sofascore:%"),
            ~TeamStatSnapshot.ingestion_run_id.like("sofascore-match-xg:%"),
        )
        .order_by(TeamStatSnapshot.scraped_at.desc(), TeamStatSnapshot.id.desc())
        .first()
    )
    if latest is None:
        return []
    return (
        db.query(TeamStatSnapshot)
        .filter(TeamStatSnapshot.ingestion_run_id == latest.ingestion_run_id)
        .order_by(TeamStatSnapshot.id)
        .all()
    )


def _effective_provider_season(league: str, snapshots: list[TeamStatSnapshot]) -> str | None:
    if not snapshots:
        return None
    raw_name = next(
        (
            str((snapshot.raw_json or {}).get("season_name") or "").strip()
            for snapshot in snapshots
            if (snapshot.raw_json or {}).get("season_name")
        ),
        "",
    )
    return canonical_season_from_name(league, raw_name) or str(snapshots[0].season_key)


def _verified_mappings(db: Session, provider_ids: set[str]) -> dict[str, TeamProviderId]:
    if not provider_ids:
        return {}
    rows = (
        db.query(TeamProviderId)
        .filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.provider_team_id.in_(provider_ids),
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        )
        .all()
    )
    return {str(row.provider_team_id): row for row in rows}


def _root(db: Session, canonical_id: int | None) -> int | None:
    if canonical_id is None:
        return None
    return int(resolve_canonical_id(db, canonical_id))


def _row_identity(
    db: Session,
    row: TeamStats,
    mappings: dict[str, TeamProviderId],
) -> tuple[Hashable, str | None]:
    provider_id = str(row.sofascore_team_id) if row.sofascore_team_id is not None else None
    mapping = mappings.get(provider_id or "")
    try:
        stored = _root(db, row.canonical_team_id)
        mapped = _root(db, int(mapping.canonical_team_id)) if mapping else None
    except CanonicalRedirectError:
        return ("redirect-error", int(row.id)), "IDENTITY_CONFLICT"

    if mapping is not None:
        if stored != mapped or not _name_matches_identity(db, mapped, row.team_name):
            return ("canonical", mapped), "IDENTITY_CONFLICT"
        return ("canonical", mapped), None
    if stored is not None:
        return ("canonical", stored), "IDENTITY_UNMAPPED" if provider_id else None
    return ("name", normalize_team_name(row.team_name)), "IDENTITY_UNMAPPED"


def _name_matches_identity(db: Session, canonical_id: int, name: str) -> bool:
    incoming = normalize_team_name(name)
    accepted = {
        normalize_team_name(item)
        for item in identity_team_names(db, canonical_id)
        if item
    }
    return bool(incoming and incoming in accepted)


def _snapshot_identity(
    db: Session,
    snapshot: TeamStatSnapshot,
    mappings: dict[str, TeamProviderId],
) -> tuple[Hashable, str | None]:
    provider_id = str(snapshot.provider_team_id or "").strip()
    mapping = mappings.get(provider_id)
    try:
        effective = effective_snapshot_canonical_id(db, snapshot)
        mapped = _root(db, int(mapping.canonical_team_id)) if mapping else None
    except CanonicalRedirectError:
        return ("redirect-error", "snapshot", int(snapshot.id)), "IDENTITY_CONFLICT"
    if effective is None:
        return ("name", normalize_team_name(snapshot.provider_team_name)), "IDENTITY_UNMAPPED"
    if mapping is not None and (
        effective != mapped
        or not _name_matches_identity(db, mapped, snapshot.provider_team_name)
    ):
        return ("canonical", effective), "IDENTITY_CONFLICT"
    return ("canonical", effective), None


def _metadata(snapshots: list[TeamStatSnapshot], key: str, default):
    values = [(snapshot.raw_json or {}).get(key) for snapshot in snapshots]
    values = [value for value in values if value not in (None, "", [])]
    return values[0] if values else default


def _field_completeness(snapshots: list[TeamStatSnapshot]) -> float:
    if not snapshots:
        return 0.0
    denominator = len(SOFASCORE_SEASON_FIELDS) * len(snapshots)
    filled = sum(
        1
        for snapshot in snapshots
        for field in SOFASCORE_SEASON_FIELDS
        if (snapshot.raw_json or {}).get(field) is not None
    )
    return round(filled / denominator * 100, 1) if denominator else 0.0


def _issue(code: str, names: list[str] | set[str] | None = None, count: int | None = None) -> dict:
    team_names = sorted({str(name) for name in (names or []) if name})
    return {
        "code": code,
        "count": int(count if count is not None else len(team_names) or 1),
        "team_names": team_names,
    }


def _richer_prior(rows: list[TeamStats], current_season: str, current_xg_pct: float) -> dict | None:
    if current_xg_pct >= 50.0:
        return None
    grouped: dict[str | None, list[TeamStats]] = defaultdict(list)
    for row in rows:
        grouped[row.season].append(row)
    best = None
    for season, season_rows in grouped.items():
        if not season or season == current_season or not season_rows:
            continue
        covered = sum(
            1 for row in season_rows
            if _positive(row.xg_per_match)
            or _positive(row.xg_home_pm)
            or _positive(row.xg_away_pm)
        )
        percentage = round(covered / len(season_rows) * 100, 1)
        if percentage >= current_xg_pct + 30 and (
            best is None or percentage > best["xg_pct"]
        ):
            best = {"season": season, "xg_pct": percentage, "teams": len(season_rows)}
    return best


def _current_season_for_league(db: Session, league: str) -> str | None:
    """Determine the current season for a league from its most recent finished match.

    Coverage should reflect the season that actually has data, not the theoretical
    canonical season. Many leagues use calendar-year labels ("2026") or sponsor
    labels ("Chance Liga 25/26") that differ from the cross-year canonical form.
    """
    row = (
        db.query(Match.season)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.season.isnot(None),
            Match.season.notin_(SENTINEL_SEASONS),
        )
        .order_by(Match.match_date.desc())
        .first()
    )
    return row[0] if row else None


def _league_coverage(db: Session, league: str, tier: Tier) -> dict:
    target_season = _current_season_for_league(db, league) or canonical_season(league)
    all_rows = (
        db.query(TeamStats)
        .filter(
            TeamStats.league == league,
            TeamStats.season.notin_(SENTINEL_SEASONS),
        )
        .order_by(TeamStats.season.desc(), TeamStats.id)
        .all()
    )
    target_rows = [row for row in all_rows if row.season == target_season]
    snapshots = _latest_seasonal_snapshots(db, league)
    provider_season = _effective_provider_season(league, snapshots)

    row_provider_ids = {
        str(row.sofascore_team_id)
        for row in target_rows
        if row.sofascore_team_id is not None
    }
    snapshot_provider_ids = {
        str(snapshot.provider_team_id)
        for snapshot in snapshots
        if snapshot.provider_team_id not in (None, "")
    }
    mappings = _verified_mappings(db, row_provider_ids | snapshot_provider_ids)

    logical_rows: dict[Hashable, list[TeamStats]] = defaultdict(list)
    identity_unmapped: list[str] = []
    identity_conflicts: list[str] = []
    for row in target_rows:
        key, identity_issue = _row_identity(db, row, mappings)
        logical_rows[key].append(row)
        if identity_issue == "IDENTITY_UNMAPPED":
            identity_unmapped.append(row.team_name)
        elif identity_issue == "IDENTITY_CONFLICT":
            identity_conflicts.append(row.team_name)

    duplicate_names = [
        row.team_name
        for rows in logical_rows.values()
        if len(rows) > 1
        for row in rows
    ]
    duplicate_count = sum(max(0, len(rows) - 1) for rows in logical_rows.values())

    snapshot_logical: list[Hashable] = []
    for snapshot in snapshots:
        key, identity_issue = _snapshot_identity(db, snapshot, mappings)
        snapshot_logical.append(key)
        if identity_issue == "IDENTITY_UNMAPPED":
            identity_unmapped.append(snapshot.provider_team_name)
        elif identity_issue == "IDENTITY_CONFLICT":
            identity_conflicts.append(snapshot.provider_team_name)
    snapshot_counter = Counter(snapshot_logical)
    snapshot_duplicate_count = sum(
        max(0, count - 1) for count in snapshot_counter.values()
    )
    snapshot_duplicate_names = [
        snapshot.provider_team_name
        for snapshot, key in zip(snapshots, snapshot_logical, strict=True)
        if snapshot_counter[key] > 1
    ]
    duplicate_count += snapshot_duplicate_count
    duplicate_names.extend(snapshot_duplicate_names)

    expected = int(_metadata(snapshots, "_expected_team_count", len(snapshot_provider_ids)) or 0)
    fetched = len(snapshot_provider_ids)
    absent_names = list(_metadata(snapshots, "_absent_team_names", []) or [])
    verified_nonparticipant_names = list(
        _metadata(snapshots, "_verified_nonparticipant_team_names", []) or []
    )
    unresolved_absent_names = list(
        _metadata(
            snapshots,
            "_unresolved_absent_team_names",
            [name for name in absent_names if name not in verified_nonparticipant_names],
        )
        or []
    )
    unavailable_names = list(_metadata(snapshots, "_unavailable_team_names", []) or [])
    verified_nonparticipant = int(
        _metadata(
            snapshots,
            "_verified_nonparticipant_count",
            len(verified_nonparticipant_names),
        )
        or 0
    )
    verified_zero_played_names = list(
        _metadata(snapshots, "_verified_zero_played_team_names", []) or []
    )
    verified_zero_played = int(
        _metadata(
            snapshots,
            "_verified_zero_played_count",
            len(verified_zero_played_names),
        )
        or 0
    )
    unresolved_absent = int(
        _metadata(snapshots, "_unresolved_absent_count", len(unresolved_absent_names)) or 0
    )
    unavailable = int(_metadata(snapshots, "_unavailable_team_count", len(unavailable_names)) or 0)

    ineligible_snapshots = [
        snapshot.provider_team_name
        for snapshot in snapshots
        if snapshot.quality_status not in ELIGIBLE_SNAPSHOT_STATUSES
    ]

    advanced = sum(
        1 for row in target_rows
        if _positive(row.sc_big_chances_pm)
        or _positive(row.sc_xg_per_match)
        or _positive(row.sc_shots_off_target_pm)
    )
    basic = sum(
        1 for row in target_rows
        if _positive(row.sc_duels_won_pct)
        or _positive(row.avg_possession)
        or _positive(row.accurate_passes_pm)
    )
    # `sc_xg_per_match` = xG overall dari agregat match-stats Sofascore. Jalur
    # prediksi memasangnya sebagai fallback `xg_per_match` saat yang terakhir
    # kosong (prediction_service `[XGSource]`), dan resolver UI pun fallback ke
    # kolom yang sama — jadi ia dihitung sebagai xG tersedia, sejalan dengan
    # venue split yang berasal dari sumber match-stats yang sama.
    xg_overall = sum(1 for row in target_rows if _positive(row.xg_per_match))
    xg_sc_overall = sum(1 for row in target_rows if _positive(row.sc_xg_per_match))
    xg_venue = sum(
        1 for row in target_rows
        if _positive(row.xg_home_pm) or _positive(row.xg_away_pm)
    )
    xg_count = sum(
        1 for row in target_rows
        if _positive(row.xg_per_match)
        or _positive(row.sc_xg_per_match)
        or _positive(row.xg_home_pm)
        or _positive(row.xg_away_pm)
    )
    nb_ready = sum(1 for row in target_rows if row.var_goals_overall is not None)
    row_count = len(target_rows)
    xg_pct = round(xg_count / row_count * 100, 1) if row_count else 0.0
    xg_status = "ready" if row_count and xg_count == row_count else "partial" if xg_count else "missing"
    xg_source = (
        "overall+venue" if (xg_overall or xg_sc_overall) and xg_venue
        else "venue (match-stats)" if xg_venue
        else "overall (tsdl/understat)" if xg_overall
        else "overall (match-stats)" if xg_sc_overall
        else "none"
    )
    richer = _richer_prior(all_rows, target_season, xg_pct)

    issues: list[dict] = []
    if not snapshots:
        seasonal_status = "missing"
        issues.append(_issue("PROVIDER_SEASON_MISSING"))
    elif provider_season != target_season:
        seasonal_status = "stale"
        issues.append(_issue("PROVIDER_SEASON_STALE"))
    else:
        # Peserta tanpa satu pun laga ber-hasil tak punya statistik musim untuk
        # diambil — dikeluarkan dari penyebut, sama seperti non-peserta.
        accountable = max(
            expected - verified_nonparticipant - verified_zero_played, 0
        )
        provider_set_matches = row_provider_ids == snapshot_provider_ids
        complete = (
            fetched == accountable
            and not unresolved_absent
            and not unavailable
            and provider_set_matches
            and not identity_unmapped
            and not identity_conflicts
            and duplicate_count == 0
            and not ineligible_snapshots
        )
        seasonal_status = "ready" if complete else "partial"
        if fetched != accountable or not provider_set_matches:
            issues.append(_issue("PROVIDER_ROSTER_INCOMPLETE", count=abs(fetched - accountable) or 1))

    if unresolved_absent:
        issues.append(_issue("UNRESOLVED_PROVIDER_ABSENT", unresolved_absent_names, unresolved_absent))
    if unavailable:
        issues.append(_issue("PROVIDER_UNAVAILABLE", unavailable_names, unavailable))
    if identity_unmapped:
        issues.append(_issue("IDENTITY_UNMAPPED", identity_unmapped))
    if identity_conflicts:
        issues.append(_issue("IDENTITY_CONFLICT", identity_conflicts))
    if duplicate_count:
        issues.append(_issue("DUPLICATE_LOGICAL_TEAM", duplicate_names, duplicate_count))
    if ineligible_snapshots:
        issues.append(_issue("SNAPSHOT_INELIGIBLE", ineligible_snapshots))
    if xg_status == "missing":
        issues.append(_issue("XG_CURRENT_MISSING"))
    elif xg_status == "partial":
        issues.append(_issue("XG_CURRENT_PARTIAL", count=max(row_count - xg_count, 1)))
    if richer:
        issues.append(_issue("RICHER_PRIOR_SEASON_AVAILABLE"))

    stats_query = (
        db.query(MatchStatistics)
        .join(Match, MatchStatistics.match_id == Match.id)
        .filter(Match.league == league, Match.season == target_season)
    )
    lineup_query = (
        db.query(MatchLineup)
        .join(Match, MatchLineup.match_id == Match.id)
        .filter(Match.league == league, Match.season == target_season)
    )
    stats_at = stats_query.with_entities(func.max(MatchStatistics.updated_at)).scalar()
    lineup_at = lineup_query.with_entities(func.max(MatchLineup.scraped_at)).scalar()
    match_context_at = max(
        (value for value in (stats_at, lineup_at) if value is not None),
        default=None,
    )
    snapshot_at = max((snapshot.scraped_at for snapshot in snapshots), default=None)

    return {
        "league": league,
        "espn_slug": ESPN_LEAGUES.get(league),
        "tier": tier,
        # Compatibility fields
        "season": target_season,
        "teams": row_count,
        "sc_filled": advanced,
        "sc_pct": round(advanced / row_count * 100, 1) if row_count else 0.0,
        "sc_basic_pct": round(basic / row_count * 100, 1) if row_count else 0.0,
        "xg_pct": xg_pct,
        "xg_source": xg_source,
        "nb_pct": round(nb_ready / row_count * 100, 1) if row_count else 0.0,
        "richer_season": richer,
        "last_scraped": _iso(snapshot_at),
        "match_stats": stats_query.count(),
        "lineups": lineup_query.count(),
        # Honest readiness contract
        "status": seasonal_status,
        "seasonal_status": seasonal_status,
        "xg_status": xg_status,
        "target_season": target_season,
        "provider_season": provider_season,
        "raw_team_rows": row_count,
        "logical_team_count": len(logical_rows),
        "provider_team_count": len(snapshot_provider_ids),
        "snapshot_row_count": len(snapshots),
        "expected_team_count": expected,
        "fetched_team_count": fetched,
        "verified_nonparticipant_count": verified_nonparticipant,
        "unresolved_absent_count": unresolved_absent,
        "unavailable_count": unavailable,
        "identity_unmapped": len(set(identity_unmapped)),
        "identity_conflicts": len(set(identity_conflicts)),
        "duplicate_logical_rows": duplicate_count,
        "seasonal_field_pct": _field_completeness(snapshots),
        "seasonal_snapshot_at": _iso(snapshot_at),
        "match_context_at": _iso(match_context_at),
        "issues": issues,
    }


def build_tier_coverage(db: Session, tier: Tier) -> dict:
    """Return the complete B/C coverage read model through one testable seam."""
    if tier not in ("B", "C"):
        raise ValueError("tier must be B or C")
    leagues = [_league_coverage(db, league, tier) for league in _tier_leagues(tier)]
    return {
        "tier": tier,
        "provider": "sofascore",
        "total": len(leagues),
        "leagues": leagues,
    }
