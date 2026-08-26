"""Canonical prediction-input scope for domestic-cup fixtures.

The module owns the decision whether one side may use its parent league for
season-bound inputs.  Callers receive a small immutable value and do not need
to duplicate stale/ambiguous/season/country validation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from typing import Any, Literal

from sqlalchemy.orm import Session

from backend.core.domestic_competitions import competition_spec
from backend.core.league_seasons import season_date_bounds
from backend.models.database import Match, MatchStatistics
from backend.services.match_competition_context import (
    MatchCompetitionContext,
    TeamCompetitionContext,
)


INPUT_SCOPE_POLICY_VERSION = "domestic_cup_input_scope_v1"
ScopeSource = Literal["PARENT_LEAGUE", "CUP_FALLBACK", "MATCH_COMPETITION"]


def configured_input_scope_mode(value: str | None = None) -> str:
    """Return the validated rollback mode; invalid values fail safe to active."""
    mode = str(
        value
        if value is not None
        else os.getenv("DOMESTIC_CUP_PARENT_INPUT_SCOPE_MODE", "active")
    ).strip().lower()
    return mode if mode in {"active", "legacy"} else "active"


@dataclass(frozen=True)
class PredictionInputSideScope:
    competition_key: str
    season_key: str | None
    canonical_team_id: int | None
    pyramid_level: int | None
    scope_source: ScopeSource
    parent_eligible: bool
    reason_codes: tuple[str, ...] = ()
    evidence_source: str | None = None
    evidence_season: str | None = None

    @property
    def uses_parent_league(self) -> bool:
        return self.scope_source == "PARENT_LEAGUE"

    def to_dict(self) -> dict[str, Any]:
        return {
            "competition_key": self.competition_key,
            "season_key": self.season_key,
            "canonical_team_id": self.canonical_team_id,
            "pyramid_level": self.pyramid_level,
            "scope_source": self.scope_source,
            "parent_eligible": self.parent_eligible,
            "reason_codes": list(self.reason_codes),
            "evidence_source": self.evidence_source,
            "evidence_season": self.evidence_season,
        }


@dataclass(frozen=True)
class PredictionInputScope:
    match_competition: str
    season_key: str | None
    home: PredictionInputSideScope
    away: PredictionInputSideScope
    mode: str
    domestic_cup: bool
    policy_version: str = INPUT_SCOPE_POLICY_VERSION

    @property
    def production_effect(self) -> str:
        if not self.domestic_cup or self.mode == "legacy":
            return "NONE"
        return "HISTORY_AND_STANDINGS_ONLY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_version": self.policy_version,
            "mode": self.mode,
            "match_competition": self.match_competition,
            "season_key": self.season_key,
            "domestic_cup": self.domestic_cup,
            "home": self.home.to_dict(),
            "away": self.away.to_dict(),
            "production_effect": self.production_effect,
        }


@dataclass(frozen=True)
class ScopedTeamHistory:
    """All season-bound history consumed by one prediction side."""

    record: dict[str, Any]
    streaks: dict[str, Any]
    stats_updates: dict[str, Any]
    ah_form: list[dict[str, Any]]
    btts_rate: dict[str, Any]
    sample_size: int


def scoped_match_stats_average(
    db: Session,
    *,
    team_name: str,
    competition_key: str,
    season_key: str | None,
    cutoff_at: datetime | None,
    exclude_match_id: int | None,
    last_n: int = 10,
) -> dict[str, Any]:
    query = db.query(Match).filter(
        Match.league == competition_key,
        Match.status == "finished",
        (Match.home_team == team_name) | (Match.away_team == team_name),
    )
    if season_key:
        try:
            start, end = season_date_bounds(season_key)
        except (TypeError, ValueError):
            return {}
        query = query.filter(Match.match_date >= start, Match.match_date <= end)
    if cutoff_at is not None:
        query = query.filter(Match.match_date < cutoff_at)
    if exclude_match_id is not None:
        query = query.filter(Match.id != exclude_match_id)
    matches = query.order_by(Match.match_date.desc()).limit(last_n).all()
    if not matches:
        return {
            "ms_avg_possession": None, "ms_avg_shots": None,
            "ms_avg_sot": None, "ms_avg_corners": None,
            "ms_avg_pass_acc": None, "ms_avg_yellow": None,
            "ms_avg_red": None, "ms_matches": 0,
        }

    statistics = {
        row.match_id: row
        for row in db.query(MatchStatistics).filter(
            MatchStatistics.match_id.in_([match.id for match in matches])
        ).all()
    }
    values: dict[str, list[float]] = {
        "possession": [], "shots": [], "sot": [], "corners": [],
        "pass_acc": [], "yellow": [], "red": [],
    }
    for match in matches:
        stats = statistics.get(match.id)
        if stats is None:
            continue
        home = match.home_team == team_name
        row_values = {
            "possession": stats.home_possession if home else stats.away_possession,
            "shots": stats.home_shots if home else stats.away_shots,
            "sot": stats.home_shots_on_target if home else stats.away_shots_on_target,
            "corners": stats.home_corners if home else stats.away_corners,
            "pass_acc": stats.home_pass_accuracy if home else stats.away_pass_accuracy,
            "yellow": stats.home_yellow_cards if home else stats.away_yellow_cards,
            "red": stats.home_red_cards if home else stats.away_red_cards,
        }
        for key, value in row_values.items():
            if value is not None:
                values[key].append(value)

    def average(key: str) -> float | None:
        items = values[key]
        return round(sum(items) / len(items), 1) if items else None

    return {
        "ms_avg_possession": average("possession"),
        "ms_avg_shots": average("shots"),
        "ms_avg_sot": average("sot"),
        "ms_avg_corners": average("corners"),
        "ms_avg_pass_acc": average("pass_acc"),
        "ms_avg_yellow": average("yellow"),
        "ms_avg_red": average("red"),
        # Preserve the legacy contract: this count tracked possession-bearing
        # rows, not merely rows where any MatchStatistics field existed.
        "ms_matches": len(values["possession"]),
    }


def _history_sample_size(
    db: Session,
    *,
    team_name: str,
    competition_key: str,
    season_key: str | None,
    cutoff_at: datetime | None,
) -> int:
    query = db.query(Match.id).filter(
        Match.league == competition_key,
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.away_score.isnot(None),
        (Match.home_team == team_name) | (Match.away_team == team_name),
    )
    if season_key:
        try:
            start, end = season_date_bounds(season_key)
        except (TypeError, ValueError):
            return 0
        query = query.filter(Match.match_date >= start, Match.match_date <= end)
    if cutoff_at is not None:
        query = query.filter(Match.match_date < cutoff_at)
    return int(query.count())


def load_scoped_team_history(
    db: Session,
    *,
    team_name: str,
    side_scope: PredictionInputSideScope,
    cutoff_at: datetime | None,
    venue: Literal["home", "away"],
    cross_competition_l5: bool = False,
    exclude_match_id: int | None = None,
) -> ScopedTeamHistory:
    """Load every season-bound historical input through one scope seam."""
    from backend.services.form_calculator import (
        calculate_clean_sheet_pct,
        calculate_form,
        calculate_form_detail,
        calculate_goal_streaks,
        calculate_l5_adjusted,
        calculate_record,
        calculate_venue_form,
        get_team_ah_form,
        get_team_btts_rate,
    )

    competition = side_scope.competition_key
    history_kwargs = {"season": side_scope.season_key, "cutoff_at": cutoff_at}
    form = calculate_form(team_name, competition, db, **history_kwargs)
    stats_updates: dict[str, Any] = {
        "form": form,
        "form_home": calculate_venue_form(
            team_name, competition, db, venue="home", **history_kwargs),
        "form_away": calculate_venue_form(
            team_name, competition, db, venue="away", **history_kwargs),
    }
    clean_sheets = calculate_clean_sheet_pct(
        team_name, competition, db, **history_kwargs)
    stats_updates.update({
        "cs_pct_overall": clean_sheets["overall"],
        "cs_pct_home": clean_sheets["home"],
        "cs_pct_away": clean_sheets["away"],
    })
    if os.getenv("FORM_DETAIL_ENABLED", "true").lower() in {"1", "true", "yes"}:
        stats_updates["form_detail"] = calculate_form_detail(
            team_name, competition, db, **history_kwargs)
    if os.getenv("L5_ADJUSTED_FORM_ENABLED", "true").lower() in {"1", "true", "yes"}:
        stats_updates["l5_adjusted"] = calculate_l5_adjusted(
            team_name, competition, db,
            cross_competition=cross_competition_l5,
            **history_kwargs,
        )
    stats_updates.update(scoped_match_stats_average(
        db,
        team_name=team_name,
        competition_key=competition,
        season_key=side_scope.season_key,
        cutoff_at=cutoff_at,
        exclude_match_id=exclude_match_id,
    ))
    return ScopedTeamHistory(
        record=calculate_record(team_name, competition, db, **history_kwargs),
        streaks=calculate_goal_streaks(team_name, competition, db, **history_kwargs),
        stats_updates=stats_updates,
        ah_form=get_team_ah_form(
            team_name, competition, db, venue=venue, **history_kwargs),
        btts_rate=get_team_btts_rate(
            team_name, competition, db, venue=venue, **history_kwargs),
        sample_size=_history_sample_size(
            db,
            team_name=team_name,
            competition_key=competition,
            season_key=side_scope.season_key,
            cutoff_at=cutoff_at,
        ),
    )


def _fallback_side(
    *,
    match_competition: str,
    season_key: str | None,
    canonical_team_id: int | None,
    reason_codes: tuple[str, ...],
    context_side: TeamCompetitionContext | None = None,
) -> PredictionInputSideScope:
    return PredictionInputSideScope(
        competition_key=match_competition,
        season_key=season_key,
        canonical_team_id=canonical_team_id,
        pyramid_level=context_side.pyramid_level if context_side else None,
        scope_source="CUP_FALLBACK",
        parent_eligible=False,
        reason_codes=reason_codes,
        evidence_source=context_side.evidence_source if context_side else None,
        evidence_season=context_side.evidence_season if context_side else None,
    )


def _resolve_cup_side(
    *,
    side_name: str,
    match_competition: str,
    season_key: str | None,
    cup_country_code: str | None,
    canonical_team_id: int | None,
    context_side: TeamCompetitionContext | None,
    mode: str,
) -> PredictionInputSideScope:
    prefix = f"CUP_{side_name}_INPUT_SCOPE"
    if mode == "legacy":
        return _fallback_side(
            match_competition=match_competition,
            season_key=season_key,
            canonical_team_id=canonical_team_id,
            reason_codes=(f"{prefix}_LEGACY_MODE",),
            context_side=context_side,
        )
    if context_side is None:
        return _fallback_side(
            match_competition=match_competition,
            season_key=season_key,
            canonical_team_id=canonical_team_id,
            reason_codes=(f"{prefix}_CONTEXT_UNAVAILABLE",),
        )

    reasons: list[str] = []
    parent_key = context_side.parent_competition_key
    parent_spec = competition_spec(parent_key)
    if context_side.ambiguous_candidates:
        reasons.append(f"{prefix}_PARENT_AMBIGUOUS")
    elif not parent_key:
        reasons.append(f"{prefix}_PARENT_UNRESOLVED")
    if context_side.stale:
        reasons.append(f"{prefix}_EVIDENCE_STALE")
    if parent_key and season_key and context_side.evidence_season != season_key:
        reasons.append(f"{prefix}_SEASON_MISMATCH")
    if parent_key and (not parent_spec or parent_spec.kind != "DOMESTIC_LEAGUE"):
        reasons.append(f"{prefix}_PARENT_NOT_DOMESTIC_LEAGUE")
    elif parent_spec and cup_country_code and parent_spec.country_code != cup_country_code:
        reasons.append(f"{prefix}_COUNTRY_MISMATCH")

    if reasons:
        return _fallback_side(
            match_competition=match_competition,
            season_key=season_key,
            canonical_team_id=canonical_team_id,
            reason_codes=tuple(dict.fromkeys(reasons)),
            context_side=context_side,
        )
    return PredictionInputSideScope(
        competition_key=str(parent_key),
        season_key=season_key,
        canonical_team_id=canonical_team_id,
        pyramid_level=context_side.pyramid_level,
        scope_source="PARENT_LEAGUE",
        parent_eligible=True,
        evidence_source=context_side.evidence_source,
        evidence_season=context_side.evidence_season,
    )


def resolve_prediction_input_scope(
    match,
    competition_context: MatchCompetitionContext | None,
    *,
    default_season: str | None,
    mode: str | None = None,
) -> PredictionInputScope:
    """Resolve the season-bound input scope without database writes.

    Partial context is intentionally evaluated per side.  One valid parent can
    be used without inventing membership for the unresolved opponent.
    """
    selected_mode = configured_input_scope_mode(mode)
    match_competition = str(getattr(match, "league", "") or "")
    match_spec = competition_spec(match_competition)
    is_domestic_cup = bool(match_spec and match_spec.kind == "DOMESTIC_CUP")
    season_key = (
        competition_context.season_key
        if competition_context and competition_context.season_key
        else default_season
    )

    if not is_domestic_cup:
        def regular_side(canonical_id: int | None) -> PredictionInputSideScope:
            return PredictionInputSideScope(
                competition_key=match_competition,
                season_key=season_key,
                canonical_team_id=canonical_id,
                pyramid_level=match_spec.pyramid_level if match_spec else None,
                scope_source="MATCH_COMPETITION",
                parent_eligible=False,
            )

        return PredictionInputScope(
            match_competition=match_competition,
            season_key=season_key,
            home=regular_side(getattr(match, "home_canonical_team_id", None)),
            away=regular_side(getattr(match, "away_canonical_team_id", None)),
            mode=selected_mode,
            domestic_cup=False,
        )

    home_context = competition_context.home if competition_context else None
    away_context = competition_context.away if competition_context else None
    return PredictionInputScope(
        match_competition=match_competition,
        season_key=season_key,
        home=_resolve_cup_side(
            side_name="HOME",
            match_competition=match_competition,
            season_key=season_key,
            cup_country_code=match_spec.country_code if match_spec else None,
            canonical_team_id=getattr(match, "home_canonical_team_id", None),
            context_side=home_context,
            mode=selected_mode,
        ),
        away=_resolve_cup_side(
            side_name="AWAY",
            match_competition=match_competition,
            season_key=season_key,
            cup_country_code=match_spec.country_code if match_spec else None,
            canonical_team_id=getattr(match, "away_canonical_team_id", None),
            context_side=away_context,
            mode=selected_mode,
        ),
        mode=selected_mode,
        domestic_cup=True,
    )


__all__ = (
    "INPUT_SCOPE_POLICY_VERSION",
    "PredictionInputScope",
    "PredictionInputSideScope",
    "ScopedTeamHistory",
    "configured_input_scope_mode",
    "load_scoped_team_history",
    "resolve_prediction_input_scope",
    "scoped_match_stats_average",
)
