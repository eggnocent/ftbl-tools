"""Runtime boundary for point-in-time team-stat source arbitration.

The resolver is intentionally database-independent. This module is the only
place where ORM snapshots and prior match rows are converted into candidates
for the prediction pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from backend.core.prediction.source_arbitration import (
    FamilyPolicy,
    POLICY_VERSION,
    TEAM_STATS_SOURCE_POLICY_V2,
    MatchStatsResolution,
    MetricCandidate,
    SourceArbitrationPolicy,
    load_arbitration_settings,
    resolve_match_stats,
    should_use_arbitrated_stats,
)
from backend.core.prediction.source_metric_registry import (
    LEGACY_TEAM_STAT_EVIDENCE_KEYS,
    METRIC_ALIASES,
    METRIC_SPECS,
)
from backend.scraper.espn import (
    TIER_A_LEAGUES,
    TIER_B_LEAGUES,
    TIER_C_LEAGUES,
    canonical_season,
)
from backend.services.team_stat_snapshot_service import query_snapshots


_TIER_BY_LEAGUE = {
    **{league: "A" for league in TIER_A_LEAGUES},
    **{league: "B" for league in TIER_B_LEAGUES},
    **{league: "C" for league in TIER_C_LEAGUES},
}

_NATIONAL_TEAM_COMPETITIONS = {
    "FIFA World Cup",
    "UEFA WC Qualifiers",
    "CONMEBOL WC Qualifiers",
    "CONCACAF WC Qualifiers",
    "AFC WC Qualifiers",
    "CAF WC Qualifiers",
    "UEFA Nations League",
    "CONCACAF Nations League",
    "FIFA Friendlies",
    "Copa America",
    "EURO",
    "Africa Cup of Nations",
    "AFC Asian Cup",
}

_CONTINENTAL_CLUB_COMPETITIONS = {
    "Champions League",
    "Europa League",
    "Conference League",
    "CONMEBOL Libertadores",
    "CONMEBOL Sudamericana",
    "AFC Champions League Elite",
    "Concacaf Champions Cup",
    "Concacaf League",
}

_DOMESTIC_CUPS = {
    "FA Cup",
    "Carabao Cup",
    "Copa del Rey",
    "Coppa Italia",
    "DFB-Pokal",
    "Coupe de France",
    "KNVB Cup",
    "Taca de Portugal",
    "Taça de Portugal",
    "U.S. Open Cup",
}


@dataclass
class MatchArbitrationContext:
    configured_mode: str
    effective_mode: str
    canary_percent: float
    tier: str | None
    model_scope: str
    decision_at: datetime
    kickoff_at: datetime
    production_requested: bool = False
    production_selected: bool = False
    candidate_ready: bool = False
    reason_codes: list[str] = field(default_factory=list)
    home_parent_competition: str | None = None
    away_parent_competition: str | None = None
    home_candidate_count: int = 0
    away_candidate_count: int = 0
    resolution: MatchStatsResolution | None = None
    resolved_home_stats: dict[str, Any] | None = None
    resolved_away_stats: dict[str, Any] | None = None
    legacy_home_stats: dict[str, Any] | None = field(default=None, repr=False)
    legacy_away_stats: dict[str, Any] | None = field(default=None, repr=False)
    season_key: str | None = None
    target_stage_key: str | None = None
    stage_guard_reasons: list[str] = field(default_factory=list)
    candidate_mode_stats: dict[str, tuple[dict[str, Any], dict[str, Any]]] = field(
        default_factory=dict,
        repr=False,
    )
    candidate_mode_provenance: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        repr=False,
    )

    @property
    def policy_version(self) -> str:
        return POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "configured_mode": self.configured_mode,
            "effective_mode": self.effective_mode,
            "canary_percent": self.canary_percent,
            "tier": self.tier,
            "model_scope": self.model_scope,
            "decision_at": self.decision_at.isoformat(),
            "kickoff_at": self.kickoff_at.isoformat(),
            "production_requested": self.production_requested,
            "production_selected": self.production_selected,
            "candidate_ready": self.candidate_ready,
            "reason_codes": list(self.reason_codes),
            "home_parent_competition": self.home_parent_competition,
            "away_parent_competition": self.away_parent_competition,
            "home_candidate_count": self.home_candidate_count,
            "away_candidate_count": self.away_candidate_count,
            "resolution": self.resolution.to_dict() if self.resolution else None,
            "season_key": self.season_key,
            "target_stage_key": self.target_stage_key,
            "stage_guard_reasons": list(self.stage_guard_reasons),
            "runtime_legacy_league_average_adjustment_allowed": (
                not self.production_selected
            ),
            "evaluation_modes": {
                mode: {
                    "available": mode in self.candidate_mode_stats,
                    "provenance": provenance,
                }
                for mode, provenance in self.candidate_mode_provenance.items()
            },
        }


def _model_scope(league: str) -> str:
    if league in _NATIONAL_TEAM_COMPETITIONS:
        return "national_team"
    if league in _CONTINENTAL_CLUB_COMPETITIONS:
        return "continental_club"
    if league in _DOMESTIC_CUPS:
        return "domestic_cup"
    return "club"


def _league_tier(league: str | None) -> str | None:
    return _TIER_BY_LEAGUE.get(str(league or "").strip())


def _cup_tier(
    home_parent_competition: str | None,
    away_parent_competition: str | None,
) -> str:
    tiers = [
        tier
        for tier in (
            _league_tier(home_parent_competition),
            _league_tier(away_parent_competition),
        )
        if tier is not None
    ]
    if not tiers:
        return "A"
    # For mixed-tier cup ties, use the more conservative provider ladder.
    return min(tiers, key={"A": 3, "B": 2, "C": 1}.__getitem__)


def _parent_competition(stats: Mapping[str, Any], match_league: str) -> str | None:
    source = str(stats.get("stats_source") or stats.get("league") or "").strip()
    if source and source != match_league and _league_tier(source):
        return source
    return None


def _season_key(
    match: Any,
    home_stats: Mapping[str, Any],
    away_stats: Mapping[str, Any],
) -> str:
    for value in (
        getattr(match, "season", None),
        home_stats.get("season"),
        away_stats.get("season"),
    ):
        if value not in (None, ""):
            return str(value)
    try:
        return str(canonical_season(getattr(match, "league", "")))
    except Exception:
        return "unknown"


_STAGE_SCOPED_PROVIDERS = frozenset({"whoscored"})


def _target_stage_key(match: Any) -> str | None:
    for attribute in ("stage_key", "stage_id", "whoscored_stage_id"):
        value = getattr(match, attribute, None)
        if value not in (None, ""):
            return str(value).strip()
    return None


def _stage_group_key(candidate: MetricCandidate) -> tuple[str, str, str, str]:
    return (
        str(candidate.provider).strip().casefold(),
        str(candidate.source_key).strip().casefold(),
        str(candidate.competition or "").strip().casefold(),
        str(candidate.season or "").strip().casefold(),
    )


def _filter_stage_candidates(
    home_candidates: list[MetricCandidate],
    away_candidates: list[MetricCandidate],
    *,
    target_stage_key: str | None,
) -> tuple[list[MetricCandidate], list[MetricCandidate], list[str]]:
    """Fail closed for ambiguous stage-scoped provider snapshots.

    Stage-agnostic sources such as match-log PIT aggregates remain eligible.
    A future match-stage mapping can select one explicit stage; until then a
    provider with multiple stage contexts is excluded rather than guessed.
    """

    combined = home_candidates + away_candidates
    stage_scoped = [
        candidate
        for candidate in combined
        if str(candidate.provider).strip().casefold() in _STAGE_SCOPED_PROVIDERS
    ]
    rejected_ids: set[int] = set()
    reasons: list[str] = []

    if target_stage_key is not None:
        normalized_target = target_stage_key.casefold()
        for candidate in stage_scoped:
            candidate_stage = str(candidate.stage or "").strip().casefold()
            if candidate_stage != normalized_target:
                rejected_ids.add(id(candidate))
        if rejected_ids:
            reasons.append("STAGE_TARGET_MISMATCH_CANDIDATES_EXCLUDED")
    else:
        # Ambiguitas ditentukan HANYA dari kandidat yang secara struktural masih
        # mungkin terpilih. Baris backfill legacy sengaja ditulis
        # `coverage_end_at=NULL` supaya tak pernah lolos guard point-in-time —
        # tapi tanpa penyaringan ini ia tetap ikut "menyuarakan" stage-nya
        # (string kosong) dan berbenturan dengan stage riil dari dual-write live
        # (mis. Brasileirão: '' vs '25039') → seluruh kandidat provider itu
        # ke-reject AMBIGUOUS_STAGE_CONTEXT, termasuk yang sah. Backfill yang
        # dirancang inert ternyata menjatuhkan data yang valid.
        stages_by_group: dict[tuple[str, str, str, str], set[str]] = {}
        for candidate in stage_scoped:
            if candidate.coverage_end_at is None:
                continue        # tak akan pernah lolos PIT → tak boleh jadi sumber ambiguitas
            stages_by_group.setdefault(_stage_group_key(candidate), set()).add(
                str(candidate.stage or "").strip().casefold()
            )
        ambiguous_groups = {
            group_key
            for group_key, stages in stages_by_group.items()
            if len(stages) > 1
        }
        if ambiguous_groups:
            rejected_ids.update(
                id(candidate)
                for candidate in stage_scoped
                if _stage_group_key(candidate) in ambiguous_groups
            )
            reasons.extend(
                "AMBIGUOUS_STAGE_CONTEXT:"
                f"{provider}:{source_key}:{competition}:{season}"
                for provider, source_key, competition, season in sorted(
                    ambiguous_groups
                )
            )

    return (
        [candidate for candidate in home_candidates if id(candidate) not in rejected_ids],
        [candidate for candidate in away_candidates if id(candidate) not in rejected_ids],
        reasons,
    )


def _snapshot_candidates(
    db: Session,
    *,
    canonical_team_id: int | None,
    competitions: set[str],
    season: str,
    decision_at: datetime,
    kickoff_at: datetime,
) -> list[MetricCandidate]:
    if canonical_team_id is None:
        return []

    from backend.models.database import TeamProviderId
    from backend.services.team_identity_service import VERIFIED_STATUSES

    verified_provider_ids = {
        (str(row.provider).lower(), str(row.provider_team_id))
        for row in (
            db.query(TeamProviderId)
            .filter(
                TeamProviderId.canonical_team_id == canonical_team_id,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
                TeamProviderId.created_at <= decision_at,
                TeamProviderId.updated_at <= decision_at,
            )
            .all()
        )
    }

    rows: dict[int, Any] = {}
    for competition in sorted(item for item in competitions if item):
        snapshots = query_snapshots(
            db,
            canonical_team_id=canonical_team_id,
            competition_key=competition,
            season_key=season,
            decision_at=decision_at,
            kickoff_at=kickoff_at,
            include_legacy=True,
            limit=500,
        )
        for snapshot in snapshots:
            rows[int(snapshot.id)] = snapshot

    candidates: list[MetricCandidate] = []
    for snapshot in rows.values():
        if snapshot.provider_team_id not in (None, ""):
            provider_key = (
                str(snapshot.provider).lower(),
                str(snapshot.provider_team_id),
            )
            if provider_key not in verified_provider_ids:
                continue
        candidates.extend(
            MetricCandidate.from_snapshot(
                snapshot,
                is_current_season=str(snapshot.season_key) == season,
            )
        )
    return candidates


def _prior_match_rows(
    db: Session,
    *,
    team_name: str,
    competition: str,
    season: str,
    cutoff_at: datetime,
    decision_at: datetime,
    match_id: int | None,
) -> list[Any]:
    from backend.models.database import Match

    rows = (
        db.query(Match)
        .filter(
            Match.league == competition,
            Match.season == season,
            func.lower(Match.status).in_(("finished", "completed", "final", "ft")),
            Match.match_date.isnot(None),
            Match.match_date < cutoff_at,
            Match.updated_at.isnot(None),
            Match.updated_at <= decision_at,
            or_(Match.home_team == team_name, Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc(), Match.id.desc())
        .all()
    )
    if match_id is not None:
        rows = [row for row in rows if row.id != match_id]
    return rows


def _candidate(
    *,
    metric_key: str,
    value: float,
    provider: str,
    source: str,
    source_key: str,
    canonical_team_id: int | None,
    team_name: str,
    competition: str,
    season: str,
    scope: str,
    sample_size: int,
    available_at: datetime,
    coverage_end_at: datetime,
    match_id: int | None,
) -> MetricCandidate:
    return MetricCandidate(
        metric_key=metric_key,
        value=value,
        provider=provider,
        canonical_team_id=canonical_team_id,
        team_name=team_name,
        competition=competition,
        season=season,
        stage="",
        scope=scope,
        available_at=available_at,
        coverage_end_at=coverage_end_at,
        scraped_at=available_at,
        sample_size=sample_size,
        source=source,
        source_key=source_key,
        snapshot_id=f"derived:{source_key}:{match_id or 'na'}:{team_name}:{scope}",
        identity_status="EXACT" if canonical_team_id is not None else "UNVERIFIED",
        validation_status="VALID",
        quality_status="ELIGIBLE",
        completeness=1.0,
        quality_score=0.85,
        confidence=0.85,
        snapshot_kind="FROZEN",
        is_current_season=False,
        context_label="RUNTIME_DERIVED_PIT",
        metadata={"runtime_derived": True, "strictly_prior_rows": sample_size},
    )


def _pit_xg_candidates(
    db: Session,
    *,
    team_name: str,
    canonical_team_id: int | None,
    competition: str,
    season: str,
    side: str,
    cutoff_at: datetime,
    decision_at: datetime,
    match_id: int | None,
) -> list[MetricCandidate]:
    from backend.models.database import MatchStatistics

    rows = _prior_match_rows(
        db,
        team_name=team_name,
        competition=competition,
        season=season,
        cutoff_at=cutoff_at,
        decision_at=decision_at,
        match_id=match_id,
    )
    stat_rows = []
    for row in rows:
        stats = (
            db.query(MatchStatistics)
            .filter(
                MatchStatistics.match_id == row.id,
                MatchStatistics.updated_at.isnot(None),
                MatchStatistics.updated_at <= decision_at,
            )
            .first()
        )
        if stats is None or stats.home_xg is None or stats.away_xg is None:
            continue
        xg_for = float(stats.home_xg if row.home_team == team_name else stats.away_xg)
        xg_against = float(
            stats.away_xg if row.home_team == team_name else stats.home_xg
        )
        venue = "home" if row.home_team == team_name else "away"
        stat_rows.append((row, xg_for, xg_against, venue, stats.updated_at))

    if not stat_rows:
        return []

    coverage_end = max(
        item[0].match_date + timedelta(hours=3) for item in stat_rows
    )
    available_at = max(
        max(item[0].updated_at, item[4]) for item in stat_rows
    )
    output: list[MetricCandidate] = []

    def add_pair(sample: list[Any], scope: str) -> None:
        if not sample:
            return
        n = len(sample)
        for metric_key, index in (("xg_for_pm", 1), ("xga_pm", 2)):
            output.append(
                _candidate(
                    metric_key=metric_key,
                    value=sum(item[index] for item in sample) / n,
                    provider="sofascore",
                    source="sofascore_match_level_xg",
                    source_key="sofascore_pit",
                    canonical_team_id=canonical_team_id,
                    team_name=team_name,
                    competition=competition,
                    season=season,
                    scope=scope,
                    sample_size=n,
                    available_at=available_at,
                    coverage_end_at=coverage_end,
                    match_id=match_id,
                )
            )

    add_pair(stat_rows, "overall")
    add_pair(stat_rows[:5], "recent")
    venue = "home" if side == "home" else "away"
    venue_rows = [item for item in stat_rows if item[3] == venue]
    add_pair(venue_rows, venue)
    add_pair(venue_rows[:5], f"{venue}_recent")
    return output


def _pit_goal_candidates(
    db: Session,
    *,
    team_name: str,
    canonical_team_id: int | None,
    competition: str,
    season: str,
    side: str,
    cutoff_at: datetime,
    decision_at: datetime,
    match_id: int | None,
) -> list[MetricCandidate]:
    rows = [
        row
        for row in _prior_match_rows(
            db,
            team_name=team_name,
            competition=competition,
            season=season,
            cutoff_at=cutoff_at,
            decision_at=decision_at,
            match_id=match_id,
        )
        if row.home_score is not None and row.away_score is not None
    ]
    if not rows:
        return []

    samples = []
    for row in rows:
        is_home = row.home_team == team_name
        samples.append(
            (
                row,
                float(row.home_score if is_home else row.away_score),
                float(row.away_score if is_home else row.home_score),
                "home" if is_home else "away",
            )
        )
    coverage_end = max(
        item[0].match_date + timedelta(hours=3) for item in samples
    )
    available_at = max(item[0].updated_at for item in samples)
    output: list[MetricCandidate] = []

    def add_pair(sample: list[Any], scope: str) -> None:
        if not sample:
            return
        n = len(sample)
        for metric_key, index in (
            ("goals_for_pm", 1),
            ("goals_against_pm", 2),
        ):
            output.append(
                _candidate(
                    metric_key=metric_key,
                    value=sum(item[index] for item in sample) / n,
                    provider="match_log",
                    source="match_results_before_cutoff",
                    source_key="pit_goals",
                    canonical_team_id=canonical_team_id,
                    team_name=team_name,
                    competition=competition,
                    season=season,
                    scope=scope,
                    sample_size=n,
                    available_at=available_at,
                    coverage_end_at=coverage_end,
                    match_id=match_id,
                )
            )

    add_pair(samples, "overall")
    add_pair(samples[:5], "recent")
    venue = "home" if side == "home" else "away"
    add_pair([item for item in samples if item[3] == venue], venue)
    return output


def _core_xg_pair_ready(resolution: MatchStatsResolution) -> bool:
    """Require a complete, pair-coherent overall xG/xGA family."""
    family_source = resolution.family_sources.get("overall_xg")
    if not family_source:
        return False
    if resolution.home.selected_sources.get("overall_xg") != family_source:
        return False
    if resolution.away.selected_sources.get("overall_xg") != family_source:
        return False

    metrics = (
        resolution.home.get_metric("xg_for_pm", "overall"),
        resolution.home.get_metric("xga_pm", "overall"),
        resolution.away.get_metric("xg_for_pm", "overall"),
        resolution.away.get_metric("xga_pm", "overall"),
    )
    if any(metric is None for metric in metrics):
        return False
    complete_metrics = tuple(metric for metric in metrics if metric is not None)
    return (
        {metric.source_key for metric in complete_metrics} == {family_source}
        and len({metric.provider for metric in complete_metrics}) == 1
    )


def _evaluation_policy(
    mode: str,
    priorities: tuple[str, ...],
) -> SourceArbitrationPolicy:
    tier_priorities = {
        tier: priorities
        for tier in ("A", "B", "C")
    }
    return SourceArbitrationPolicy(
        version=f"{POLICY_VERSION}:eval:{mode}",
        families={
            family: FamilyPolicy(
                family=family,
                tier_priorities=tier_priorities,
            )
            for family in TEAM_STATS_SOURCE_POLICY_V2.families
        },
        aggregate_min_matches=TEAM_STATS_SOURCE_POLICY_V2.aggregate_min_matches,
        rolling_xg_min_matches=TEAM_STATS_SOURCE_POLICY_V2.rolling_xg_min_matches,
        venue_min_matches=TEAM_STATS_SOURCE_POLICY_V2.venue_min_matches,
        short_tournament_min_matches=(
            TEAM_STATS_SOURCE_POLICY_V2.short_tournament_min_matches
        ),
        max_live_snapshot_age_days=(
            TEAM_STATS_SOURCE_POLICY_V2.max_live_snapshot_age_days
        ),
        disagreement_grace=TEAM_STATS_SOURCE_POLICY_V2.disagreement_grace,
        disagreement_penalty_rate=(
            TEAM_STATS_SOURCE_POLICY_V2.disagreement_penalty_rate
        ),
        disagreement_penalty_cap=(
            TEAM_STATS_SOURCE_POLICY_V2.disagreement_penalty_cap
        ),
    )


_GOVERNED_LEGACY_KEYS = (
    frozenset(METRIC_ALIASES)
    | LEGACY_TEAM_STAT_EVIDENCE_KEYS
    | frozenset(
    spec.legacy_key
    for spec in METRIC_SPECS.values()
    if spec.legacy_key is not None
    )
)


def _naive_average_stats(
    first: Mapping[str, Any],
    second: Mapping[str, Any],
) -> dict[str, Any]:
    result = {
        key: value
        for key, value in dict(first).items()
        if key != "_source_arbitration"
    }
    for key in _GOVERNED_LEGACY_KEYS:
        left = first.get(key)
        right = second.get(key)
        numeric = [
            float(value)
            for value in (left, right)
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        if numeric:
            result[key] = sum(numeric) / len(numeric)
        else:
            result.pop(key, None)
    samples = [
        int(value)
        for value in (first.get("matches_played"), second.get("matches_played"))
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    if samples:
        result["matches_played"] = min(samples)
    result["stats_source"] = "diagnostic:naive_both"
    result["_source_arbitration"] = {
        "policy_version": POLICY_VERSION,
        "diagnostic_only": True,
        "combination": "unweighted_mean_of_available_provider_metrics",
    }
    return result


def _decorate_projected_stats(
    resolution: MatchStatsResolution,
    home_stats: dict[str, Any],
    away_stats: dict[str, Any],
) -> None:
    for team_resolution, projected in (
        (resolution.home, home_stats),
        (resolution.away, away_stats),
    ):
        core_xg = team_resolution.get_metric("xg_for_pm", "overall")
        if core_xg is None:
            continue
        projected.setdefault("sc_matches_played", projected.get("matches_played"))
        projected.setdefault("stats_competition", projected.get("stats_source") or projected.get("league"))
        projected["matches_played"] = int(core_xg.sample_size)
        projected["stats_source"] = f"arbitrated:{core_xg.source_key}"
        projected["provider_confidence"] = core_xg.confidence


def prepare_match_source_arbitration(
    db: Session,
    match: Any,
    home_stats: Mapping[str, Any],
    away_stats: Mapping[str, Any],
    *,
    backtest: bool = False,
    mode: str | None = None,
    canary_percent: float | str | None = None,
    competition_context: Mapping[str, Any] | None = None,
    availability_at: datetime | None = None,
    kickoff_available_at: datetime | None = None,
) -> MatchArbitrationContext:
    """Resolve and optionally activate canonical team stats for one match."""
    settings = load_arbitration_settings(
        mode=mode,
        canary_percent=canary_percent,
    )
    event_kickoff_at = getattr(match, "match_date", None) or datetime.utcnow()
    kickoff_at = kickoff_available_at or event_kickoff_at
    now = datetime.utcnow()
    decision_at = availability_at or (kickoff_at if backtest else min(now, kickoff_at))
    if decision_at > kickoff_at:
        decision_at = kickoff_at
    league = str(getattr(match, "league", "") or "")
    model_scope = _model_scope(league)
    home_parent = (
        (competition_context or {}).get("home_parent_competition_key")
        or _parent_competition(home_stats, league)
    )
    away_parent = (
        (competition_context or {}).get("away_parent_competition_key")
        or _parent_competition(away_stats, league)
    )
    target_stage = _target_stage_key(match)

    tier = _league_tier(league)
    if tier is None and model_scope != "club":
        tier = _cup_tier(home_parent, away_parent)

    effective_mode = settings.mode
    if model_scope != "club" and settings.mode in {"canary", "full"}:
        effective_mode = "shadow"

    context = MatchArbitrationContext(
        configured_mode=settings.mode,
        effective_mode=effective_mode,
        canary_percent=settings.canary_percent,
        tier=tier,
        model_scope=model_scope,
        decision_at=decision_at,
        kickoff_at=kickoff_at,
        home_parent_competition=home_parent,
        away_parent_competition=away_parent,
        target_stage_key=target_stage,
        legacy_home_stats=dict(home_stats),
        legacy_away_stats=dict(away_stats),
    )
    if settings.mode == "legacy":
        context.reason_codes.append("LEGACY_MODE")
        return context
    if tier is None:
        context.reason_codes.append("LEAGUE_OUTSIDE_TIER_SCOPE")
        return context

    season = _season_key(match, home_stats, away_stats)
    context.season_key = season
    home_id = getattr(match, "home_canonical_team_id", None)
    away_id = getattr(match, "away_canonical_team_id", None)
    home_competition = home_parent or league
    away_competition = away_parent or league

    home_candidates = _snapshot_candidates(
        db,
        canonical_team_id=home_id,
        competitions={league, home_competition},
        season=season,
        decision_at=decision_at,
        kickoff_at=kickoff_at,
    )
    away_candidates = _snapshot_candidates(
        db,
        canonical_team_id=away_id,
        competitions={league, away_competition},
        season=season,
        decision_at=decision_at,
        kickoff_at=kickoff_at,
    )
    home_candidates.extend(
        _pit_xg_candidates(
            db,
            team_name=str(getattr(match, "home_team", "")),
            canonical_team_id=home_id,
            competition=home_competition,
            season=season,
            side="home",
            cutoff_at=event_kickoff_at,
            decision_at=decision_at,
            match_id=getattr(match, "id", None),
        )
    )
    away_candidates.extend(
        _pit_xg_candidates(
            db,
            team_name=str(getattr(match, "away_team", "")),
            canonical_team_id=away_id,
            competition=away_competition,
            season=season,
            side="away",
            cutoff_at=event_kickoff_at,
            decision_at=decision_at,
            match_id=getattr(match, "id", None),
        )
    )
    home_candidates.extend(
        _pit_goal_candidates(
            db,
            team_name=str(getattr(match, "home_team", "")),
            canonical_team_id=home_id,
            competition=home_competition,
            season=season,
            side="home",
            cutoff_at=event_kickoff_at,
            decision_at=decision_at,
            match_id=getattr(match, "id", None),
        )
    )
    away_candidates.extend(
        _pit_goal_candidates(
            db,
            team_name=str(getattr(match, "away_team", "")),
            canonical_team_id=away_id,
            competition=away_competition,
            season=season,
            side="away",
            cutoff_at=event_kickoff_at,
            decision_at=decision_at,
            match_id=getattr(match, "id", None),
        )
    )
    home_candidates, away_candidates, stage_guard_reasons = (
        _filter_stage_candidates(
            home_candidates,
            away_candidates,
            target_stage_key=target_stage,
        )
    )
    context.stage_guard_reasons.extend(stage_guard_reasons)
    context.home_candidate_count = len(home_candidates)
    context.away_candidate_count = len(away_candidates)

    resolution_kwargs = {
        "tier": tier,
        "decision_at": decision_at,
        "kickoff_at": kickoff_at,
        "competition": league,
        "season": season,
        "home_team_id": home_id,
        "away_team_id": away_id,
        "current_season": season,
        "short_tournament": model_scope != "club",
        "model_scope": model_scope,
        "home_parent_competition": home_parent,
        "away_parent_competition": away_parent,
    }
    resolution = resolve_match_stats(
        home_candidates,
        away_candidates,
        **resolution_kwargs,
    )
    context.resolution = resolution
    context.resolved_home_stats, context.resolved_away_stats = (
        resolution.to_legacy_stats(home_stats, away_stats)
    )
    _decorate_projected_stats(
        resolution,
        context.resolved_home_stats,
        context.resolved_away_stats,
    )
    context.candidate_ready = _core_xg_pair_ready(resolution)
    context.candidate_mode_provenance["resolved_hybrid"] = {
        "available": context.candidate_ready,
        "resolution": resolution.to_dict(),
    }
    if context.candidate_ready:
        context.candidate_mode_stats["resolved_hybrid"] = (
            context.resolved_home_stats,
            context.resolved_away_stats,
        )

    source_mode_resolutions: dict[str, MatchStatsResolution] = {}
    for eval_mode, source_keys in (
        ("whoscored_only", ("whoscored",)),
        ("sofascore_only", ("sofascore", "sofascore_pit")),
    ):
        allowed = set(source_keys)
        mode_home = [
            candidate
            for candidate in home_candidates
            if candidate.source_key in allowed
        ]
        mode_away = [
            candidate
            for candidate in away_candidates
            if candidate.source_key in allowed
        ]
        mode_resolution = resolve_match_stats(
            mode_home,
            mode_away,
            policy=_evaluation_policy(eval_mode, source_keys),
            **resolution_kwargs,
        )
        mode_ready = _core_xg_pair_ready(mode_resolution)
        context.candidate_mode_provenance[eval_mode] = {
            "available": mode_ready,
            "resolution": mode_resolution.to_dict(),
        }
        source_mode_resolutions[eval_mode] = mode_resolution
        if mode_ready:
            projected_home, projected_away = mode_resolution.to_legacy_stats(
                home_stats,
                away_stats,
            )
            _decorate_projected_stats(
                mode_resolution,
                projected_home,
                projected_away,
            )
            context.candidate_mode_stats[eval_mode] = (
                projected_home,
                projected_away,
            )

    ws_stats = context.candidate_mode_stats.get("whoscored_only")
    sofa_stats = context.candidate_mode_stats.get("sofascore_only")
    naive_ready = ws_stats is not None and sofa_stats is not None
    context.candidate_mode_provenance["naive_both"] = {
        "available": naive_ready,
        "diagnostic_only": True,
        "combination": "unweighted_mean_of_available_provider_metrics",
    }
    if ws_stats is not None and sofa_stats is not None:
        context.candidate_mode_stats["naive_both"] = (
            _naive_average_stats(ws_stats[0], sofa_stats[0]),
            _naive_average_stats(ws_stats[1], sofa_stats[1]),
        )
    if not context.candidate_ready:
        context.reason_codes.append("CORE_XG_PAIR_NOT_READY")

    context.production_requested = should_use_arbitrated_stats(
        mode=settings.mode,
        match_id=getattr(match, "id", None),
        canary_percent=settings.canary_percent,
        model_scope=model_scope,
    )
    context.production_selected = (
        context.production_requested and context.candidate_ready
    )
    if context.production_requested and not context.production_selected:
        context.reason_codes.append("PRODUCTION_FALLBACK_TO_LEGACY")
    if model_scope != "club" and settings.mode in {"canary", "full"}:
        context.reason_codes.append("SPECIAL_COMPETITION_SHADOW_ONLY")
    if not context.reason_codes:
        context.reason_codes.append(
            "ARBITRATED_STATS_ACTIVE"
            if context.production_selected
            else "SHADOW_OBSERVATION"
        )
    return context


__all__ = [
    "MatchArbitrationContext",
    "prepare_match_source_arbitration",
]
