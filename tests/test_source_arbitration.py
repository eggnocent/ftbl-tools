from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backend.core.prediction.source_arbitration import (
    GOALS_PROXY,
    PIT_GOALS,
    SOFASCORE,
    SOFASCORE_PIT,
    TSDL,
    WHOSCORED,
    MetricCandidate,
    deterministic_canary_assignment,
    load_arbitration_settings,
    project_resolved_stats,
    resolve_match_stats,
    should_use_arbitrated_stats,
    validate_arbitration_mode,
    validate_canary_percent,
)


UTC = timezone.utc
DECISION = datetime(2026, 7, 20, 10, tzinfo=UTC)
KICKOFF = datetime(2026, 7, 20, 12, tzinfo=UTC)


def candidate(
    side: str,
    *,
    metric_key: str = "xg_for_pm",
    value: float = 1.5,
    provider: str = WHOSCORED,
    source_key: str | None = None,
    source: str | None = None,
    sample_size: int = 10,
    scope: str = "overall",
    competition: str = "Premier League",
    season: str = "2025/2026",
    stage: str | None = "Regular Season",
    available_at: datetime = DECISION - timedelta(hours=1),
    coverage_end_at: datetime = DECISION - timedelta(days=1),
    scraped_at: datetime = DECISION - timedelta(hours=1),
    confidence: float = 0.9,
    snapshot_id: str | None = None,
    **kwargs,
) -> MetricCandidate:
    return MetricCandidate(
        metric_key=metric_key,
        value=value,
        provider=provider,
        source_key=source_key,
        source=source,
        canonical_team_id="home-id" if side == "home" else "away-id",
        team_name="Home FC" if side == "home" else "Away FC",
        competition=competition,
        season=season,
        stage=stage,
        scope=scope,
        available_at=available_at,
        coverage_end_at=coverage_end_at,
        scraped_at=scraped_at,
        sample_size=sample_size,
        confidence=confidence,
        snapshot_id=snapshot_id,
        **kwargs,
    )


def resolve(home, away, **kwargs):
    return resolve_match_stats(
        home,
        away,
        tier=kwargs.pop("tier", "A"),
        decision_at=DECISION,
        kickoff_at=KICKOFF,
        competition=kwargs.pop("competition", "Premier League"),
        season=kwargs.pop("season", "2025/2026"),
        stage=kwargs.pop("stage", "Regular Season"),
        home_team_id="home-id",
        away_team_id="away-id",
        **kwargs,
    )


def test_tier_a_uses_whoscored_primary_without_averaging() -> None:
    home = [
        candidate("home", value=1.4, provider=WHOSCORED),
        candidate(
            "home", value=1.8, provider=SOFASCORE, source_key=SOFASCORE_PIT
        ),
    ]
    away = [
        candidate("away", value=1.2, provider=WHOSCORED),
        candidate(
            "away", value=1.6, provider=SOFASCORE, source_key=SOFASCORE_PIT
        ),
    ]

    result = resolve(home, away)

    assert result.pair_coherent is True
    assert result.family_sources["overall_xg"] == WHOSCORED
    assert result.home.get_metric("xg_for_pm").value == 1.4
    assert result.away.get_metric("xg_for_pm").value == 1.2
    assert "PRIMARY" in result.selection_reasons["overall_xg"]


def test_pair_falls_back_together_when_one_primary_side_is_ineligible() -> None:
    home = [
        candidate("home", value=1.4, provider=WHOSCORED),
        candidate(
            "home", value=1.8, provider=SOFASCORE, source_key=SOFASCORE_PIT
        ),
    ]
    away = [
        candidate("away", value=1.2, provider=WHOSCORED, sample_size=4),
        candidate(
            "away", value=1.6, provider=SOFASCORE, source_key=SOFASCORE_PIT
        ),
    ]

    result = resolve(home, away)

    assert result.family_sources["overall_xg"] == SOFASCORE_PIT
    assert result.home.get_metric("xg_for_pm").provider == SOFASCORE
    assert result.away.get_metric("xg_for_pm").provider == SOFASCORE
    assert "FALLBACK" in result.selection_reasons["overall_xg"]


def test_never_mixes_providers_within_a_family() -> None:
    result = resolve(
        [candidate("home", provider=WHOSCORED)],
        [candidate("away", provider=SOFASCORE, source_key=SOFASCORE_PIT)],
    )

    assert result.family_sources == {}
    assert not result.home.metrics
    assert not result.away.metrics
    assert result.pair_coherent is False
    assert result.violations == (
        "PAIR_COHERENCE_SOURCE_UNAVAILABLE:overall_xg",
    )


def test_empty_candidate_set_is_not_pair_coherent() -> None:
    result = resolve([], [])
    assert result.pair_coherent is False
    assert result.violations == ("PAIR_COHERENCE_NO_CANDIDATE_FAMILIES",)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("available_at", DECISION + timedelta(seconds=1), "AVAILABLE_AFTER_DECISION"),
        (
            "coverage_end_at",
            KICKOFF,
            "COVERAGE_REACHES_OR_PASSES_KICKOFF",
        ),
        ("scraped_at", DECISION + timedelta(seconds=1), "SCRAPED_AFTER_DECISION"),
    ],
)
def test_temporal_eligibility_is_strict(field, value, reason) -> None:
    bad = candidate("home", **{field: value})
    result = resolve([bad], [candidate("away")])

    assert not result.home.metrics
    rejected = result.home.rejected_candidates[0]
    assert reason in rejected["reasons"]


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("available_at", "AVAILABLE_AT_OR_AFTER_KICKOFF"),
        ("scraped_at", "SCRAPED_AT_OR_AFTER_KICKOFF"),
    ],
)
def test_historical_cutoff_rejects_observations_at_kickoff(field, reason) -> None:
    home = candidate("home", **{field: KICKOFF})
    result = resolve_match_stats(
        [home],
        [candidate("away")],
        tier="A",
        decision_at=KICKOFF,
        kickoff_at=KICKOFF,
        competition="Premier League",
        season="2025/2026",
        stage="Regular Season",
        home_team_id="home-id",
        away_team_id="away-id",
    )

    assert reason in result.home.rejected_candidates[0]["reasons"]


def test_missing_scrape_timestamp_fails_closed() -> None:
    result = resolve(
        [candidate("home", scraped_at=None)],
        [candidate("away")],
    )

    assert "SCRAPED_AT_MISSING_OR_INVALID" in (
        result.home.rejected_candidates[0]["reasons"]
    )


def test_context_and_exact_identity_are_required() -> None:
    bad = candidate(
        "home",
        competition="La Liga",
        season="2024/2025",
        stage="Playoffs",
        identity_status="CANDIDATE",
    )
    result = resolve([bad], [candidate("away")])

    reasons = result.home.rejected_candidates[0]["reasons"]
    assert "CANONICAL_TEAM_IDENTITY_NOT_EXACT" in reasons
    assert "COMPETITION_MISMATCH" in reasons
    assert "SEASON_MISMATCH" in reasons
    assert "STAGE_MISMATCH" in reasons


def test_overall_venue_and_recent_sample_thresholds() -> None:
    overall = resolve(
        [candidate("home", sample_size=4)],
        [candidate("away", sample_size=4)],
    )
    assert not overall.home.metrics

    venue = resolve(
        [
            candidate(
                "home",
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                metric_key="xg_home_pm",
                scope="overall",
                sample_size=3,
            )
        ],
        [
            candidate(
                "away",
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                metric_key="xg_away_pm",
                scope="overall",
                sample_size=3,
            )
        ],
    )
    assert venue.family_sources["venue_xg"] == SOFASCORE_PIT

    recent = resolve(
        [
            candidate(
                "home",
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                metric_key="xg_last5",
                sample_size=2,
            )
        ],
        [
            candidate(
                "away",
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                metric_key="xg_last5",
                sample_size=2,
            )
        ],
    )
    assert not recent.home.metrics


def test_tier_a_venue_prefers_whoscored_when_available() -> None:
    """Tier A venue harus SEPAKAT dengan jalur legacy yang memakai venue WhoScored.

    Venue WhoScored datang dari snapshot scope home/away (metrik `xg_for_pm`) yang
    terpetakan ke family VENUE_XG. Kalau ia tak ada di daftar prioritas Tier A,
    menyalakan arbitrase akan diam-diam memindahkan venue Tier A ke sofascore_pit.
    """
    home = [
        candidate("home", metric_key="xg_home_pm", provider=WHOSCORED, sample_size=6),
        candidate(
            "home", metric_key="xg_home_pm", provider=SOFASCORE,
            source_key=SOFASCORE_PIT, sample_size=6,
        ),
    ]
    away = [
        candidate("away", metric_key="xg_away_pm", provider=WHOSCORED, sample_size=6),
        candidate(
            "away", metric_key="xg_away_pm", provider=SOFASCORE,
            source_key=SOFASCORE_PIT, sample_size=6,
        ),
    ]

    result = resolve(home, away)

    assert result.pair_coherent is True
    assert result.family_sources["venue_xg"] == WHOSCORED


def test_tier_a_venue_falls_back_to_sofascore_pit_without_whoscored() -> None:
    result = resolve(
        [
            candidate(
                "home", metric_key="xg_home_pm", provider=SOFASCORE,
                source_key=SOFASCORE_PIT, sample_size=6,
            )
        ],
        [
            candidate(
                "away", metric_key="xg_away_pm", provider=SOFASCORE,
                source_key=SOFASCORE_PIT, sample_size=6,
            )
        ],
    )

    assert result.family_sources["venue_xg"] == SOFASCORE_PIT


def test_short_tournament_reduces_minimum_sample_to_two() -> None:
    result = resolve(
        [candidate("home", sample_size=2)],
        [candidate("away", sample_size=2)],
        short_tournament=True,
    )
    assert result.family_sources["overall_xg"] == WHOSCORED


def test_live_current_season_snapshot_max_age_is_fourteen_days() -> None:
    old = DECISION - timedelta(days=15)
    result = resolve(
        [
            candidate(
                "home",
                available_at=old,
                scraped_at=old,
                is_current_season=True,
            )
        ],
        [
            candidate(
                "away",
                available_at=old,
                scraped_at=old,
                is_current_season=True,
            )
        ],
        current_season="2025/2026",
    )
    assert not result.home.metrics
    assert (
        "LIVE_CURRENT_SEASON_SNAPSHOT_STALE"
        in result.home.rejected_candidates[0]["reasons"]
    )


def test_second_provider_is_disagreement_evidence_and_penalizes_confidence() -> None:
    home = [
        candidate("home", value=1.0, provider=WHOSCORED, confidence=0.9),
        candidate(
            "home",
            value=2.0,
            provider=SOFASCORE,
            source_key=SOFASCORE_PIT,
        ),
    ]
    away = [
        candidate("away", value=1.0, provider=WHOSCORED, confidence=0.9),
        candidate(
            "away",
            value=2.0,
            provider=SOFASCORE,
            source_key=SOFASCORE_PIT,
        ),
    ]

    metric = resolve(home, away).home.get_metric("xg_for_pm")

    assert metric.value == 1.0
    assert metric.disagreement == 0.5
    assert metric.disagreement_penalty == 0.04
    assert metric.confidence == 0.86
    assert metric.provenance["disagreement_source_key"] == SOFASCORE_PIT


def test_disagreement_penalty_is_capped_at_five_points() -> None:
    home = [
        candidate("home", value=0.01, provider=WHOSCORED),
        candidate(
            "home",
            value=10.0,
            provider=SOFASCORE,
            source_key=SOFASCORE_PIT,
        ),
    ]
    away = [
        candidate("away", value=0.01, provider=WHOSCORED),
        candidate(
            "away",
            value=10.0,
            provider=SOFASCORE,
            source_key=SOFASCORE_PIT,
        ),
    ]

    metric = resolve(home, away).home.get_metric("xg_for_pm")
    assert metric.disagreement_penalty == 0.05


def test_zero_is_a_valid_canonical_value() -> None:
    result = resolve(
        [candidate("home", value=0.0)],
        [candidate("away", value=0.0)],
    )
    assert result.home.get_metric("xg_for_pm").value == 0.0


def test_rate_unit_must_be_fraction_not_percent() -> None:
    result = resolve(
        [
            candidate(
                "home",
                metric_key="aerial_win_rate",
                value=55.0,
                provider=WHOSCORED,
            )
        ],
        [
            candidate(
                "away",
                metric_key="aerial_win_rate",
                value=0.5,
                provider=WHOSCORED,
            )
        ],
    )

    assert not result.home.metrics
    assert (
        "CANONICAL_RATE_OUT_OF_RANGE"
        in result.home.rejected_candidates[0]["reasons"]
    )


def test_explicit_cup_parent_competition_is_labelled() -> None:
    result = resolve(
        [candidate("home", competition="Premier League")],
        [candidate("away", competition="Premier League")],
        competition="FA Cup",
        model_scope="domestic_cup",
        parent_competition="Premier League",
    )

    assert result.cross_competition_context is True
    assert (
        result.home.get_metric("xg_for_pm").provenance["context_label"]
        == "CROSS_COMPETITION_CONTEXT"
    )


def test_cup_can_use_different_explicit_parent_competitions_per_side() -> None:
    result = resolve(
        [candidate("home", competition="Premier League")],
        [candidate("away", competition="Championship")],
        competition="FA Cup",
        model_scope="domestic_cup",
        parent_competition={
            "home": "Premier League",
            "away": "Championship",
        },
    )

    assert result.pair_coherent is True
    assert result.cross_competition_context is True
    assert result.home.get_metric("xg_for_pm").provider == WHOSCORED
    assert result.away.get_metric("xg_for_pm").provider == WHOSCORED


def test_national_team_cannot_use_other_competition_even_with_parent_mapping() -> None:
    result = resolve(
        [candidate("home", competition="Premier League")],
        [candidate("away", competition="Premier League")],
        competition="FIFA World Cup",
        model_scope="national_team",
        parent_competition="Premier League",
    )

    assert not result.home.metrics
    assert (
        "NATIONAL_TEAM_CROSS_COMPETITION_NOT_ALLOWED"
        in result.home.rejected_candidates[0]["reasons"]
    )


def test_tier_b_and_c_priorities() -> None:
    tier_b = resolve(
        [
            candidate("home", provider=SOFASCORE),
            candidate("home", provider=TSDL, value=2.0),
        ],
        [
            candidate("away", provider=SOFASCORE),
            candidate("away", provider=TSDL, value=2.0),
        ],
        tier="B",
    )
    assert tier_b.family_sources["overall_xg"] == SOFASCORE

    tier_c = resolve(
        [
            candidate("home", provider=TSDL),
            candidate("home", provider=PIT_GOALS, value=2.0),
        ],
        [
            candidate("away", provider=TSDL),
            candidate("away", provider=PIT_GOALS, value=2.0),
        ],
        tier="C",
    )
    assert tier_c.family_sources["overall_xg"] == TSDL


def test_legacy_projection_preserves_source_neutral_fields_and_adds_provenance() -> None:
    result = resolve(
        [candidate("home", metric_key="xg_home_pm", value=1.7, provider=SOFASCORE, source_key=SOFASCORE_PIT, sample_size=3)],
        [candidate("away", metric_key="xg_away_pm", value=1.1, provider=SOFASCORE, source_key=SOFASCORE_PIT, sample_size=3)],
    )

    home, away = project_resolved_stats(
        result,
        {
            "rest_days": 6,
            "form": "WWD",
            "avg_corners": 7.1,
            "accurate_passes_pct": 91.0,
            "big_chances_created_pm": 3.0,
            "dribbles_pm": 8.0,
            "clean_sheet_pct": 45.0,
            "goals_for": 50,
            "sc_xg_per_match": 9.9,
            "ws_features": {"raw": True},
            # Varians dihitung dari SKOR (source-neutral) → harus BERTAHAN;
            # kalau ikut dibuang, arm Negative-Binomial mati diam-diam.
            "var_goals_home": 1.5,
            "var_goals_away": 1.2,
            "var_goals_overall": 1.4,
        },
        {
            "rest_days": 4,
            "form": "LDW",
            "avg_corners": 6.1,
            "ws_xg_per_match": 9.9,
            "sc_features": {"raw": True},
        },
    )

    assert home["rest_days"] == 6
    assert away["rest_days"] == 4
    assert home["var_goals_home"] == 1.5
    assert home["var_goals_away"] == 1.2
    assert home["var_goals_overall"] == 1.4
    assert home["xg_home_pm"] == 1.7
    assert away["xg_away_pm"] == 1.1
    for provider_key in (
        "form",
        "avg_corners",
        "accurate_passes_pct",
        "big_chances_created_pm",
        "dribbles_pm",
        "clean_sheet_pct",
        "goals_for",
        "sc_xg_per_match",
        "ws_features",
    ):
        assert provider_key not in home
    for provider_key in (
        "form",
        "avg_corners",
        "ws_xg_per_match",
        "sc_features",
    ):
        assert provider_key not in away
    assert home["_source_arbitration"]["policy_version"] == (
        "team_stats_source_policy_v2"
    )
    assert result.to_dict()["pair_coherent"] is True


def test_legacy_projection_drops_unresolved_canonical_family_values() -> None:
    result = resolve(
        [candidate("home", metric_key="xg_per_match", value=1.4)],
        [candidate("away", metric_key="xg_per_match", value=1.1)],
    )

    home, away = result.to_legacy_stats(
        {
            "xg_home_pm": 9.9,
            "xga_home_pm": 9.8,
            "avg_goals_for": 7.7,
            "avg_goals_against": 7.6,
            "form": "WWD",
            "rest_days": 6,
        },
        {
            "xg_away_pm": 8.9,
            "xga_away_pm": 8.8,
            "avg_goals_for": 6.7,
            "avg_goals_against": 6.6,
            "form": "LDW",
            "rest_days": 4,
        },
    )

    assert home["xg_per_match"] == 1.4
    assert away["xg_per_match"] == 1.1
    assert "xg_home_pm" not in home
    assert "xga_home_pm" not in home
    assert "xg_away_pm" not in away
    assert "xga_away_pm" not in away
    assert "avg_goals_for" not in home
    assert "avg_goals_against" not in home
    assert "avg_goals_for" not in away
    assert "avg_goals_against" not in away
    assert "form" not in home
    assert "form" not in away
    assert home["rest_days"] == 6
    assert away["rest_days"] == 4


def test_get_metric_honors_legacy_alias_scope() -> None:
    result = resolve(
        [
            candidate("home", metric_key="xg_per_match", value=1.2),
            candidate(
                "home",
                metric_key="xg_home_pm",
                value=1.8,
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                sample_size=3,
            ),
        ],
        [
            candidate("away", metric_key="xg_per_match", value=1.1),
            candidate(
                "away",
                metric_key="xg_away_pm",
                value=0.9,
                provider=SOFASCORE,
                source_key=SOFASCORE_PIT,
                sample_size=3,
            ),
        ],
    )

    assert result.home.get_metric("xg_per_match").value == 1.2
    assert result.home.get_metric("xg_home_pm").value == 1.8
    assert result.away.get_metric("xg_away_pm").value == 0.9


def test_candidate_factory_expands_serialized_snapshot() -> None:
    snapshot = {
        "id": 42,
        "provider": "sofascore",
        "source": "sofascore_match_statistics",
        "canonical_team_id": 7,
        "provider_team_name": "Home FC",
        "competition_key": "Premier League",
        "season_key": "2025/2026",
        "stage_key": "Regular Season",
        "scope": "overall",
        "available_at": DECISION - timedelta(hours=1),
        "coverage_end_at": DECISION - timedelta(days=1),
        "scraped_at": DECISION - timedelta(hours=1),
        "sample_size": 10.0,
        "field_completeness": 0.8,
        "quality_score": 0.75,
        "quality_status": "ELIGIBLE",
        "metrics": {
            "xg_for_pm": {
                "value": 1.4,
                "unit": "per_match",
                "provider_field": "home_xg",
                "sample_size": 8.0,
                "validation_status": "VALID",
            }
        },
    }

    candidates = MetricCandidate.from_snapshot(snapshot)

    assert len(candidates) == 1
    item = candidates[0]
    assert item.snapshot_id == 42
    assert item.effective_team_id == "7"
    assert item.source_key == SOFASCORE_PIT
    assert item.sample_size == 8.0
    assert item.confidence == 0.75


def test_duplicate_snapshot_selection_is_deterministic_and_quality_aware() -> None:
    home = [
        candidate(
            "home",
            value=1.0,
            snapshot_id="old",
            confidence=0.8,
        ),
        candidate(
            "home",
            value=1.6,
            snapshot_id="best",
            confidence=0.95,
        ),
    ]
    result = resolve(home, [candidate("away")])
    assert result.home.get_metric("xg_for_pm").value == 1.6


def test_mode_flags_fail_fast_and_canary_is_deterministic(monkeypatch) -> None:
    monkeypatch.setenv("TEAM_STATS_ARBITRATION_MODE", "shadow")
    monkeypatch.setenv("TEAM_STATS_ARBITRATION_CANARY_PERCENT", "25")
    settings = load_arbitration_settings()
    assert settings.mode == "shadow"
    assert settings.canary_percent == 25.0
    assert should_use_arbitrated_stats(mode="shadow", match_id=123) is False
    assert should_use_arbitrated_stats(mode="full", match_id=123) is True
    assert (
        should_use_arbitrated_stats(
            mode="full", match_id=123, model_scope="national_team"
        )
        is False
    )
    assert (
        should_use_arbitrated_stats(
            mode="canary",
            match_id=123,
            canary_percent=100,
            model_scope="domestic_cup",
        )
        is False
    )
    assert deterministic_canary_assignment(123, 25) == (
        deterministic_canary_assignment(123, 25)
    )
    assert deterministic_canary_assignment(123, 0) is False
    assert deterministic_canary_assignment(123, 100) is True

    with pytest.raises(ValueError, match="INVALID_TEAM_STATS_ARBITRATION_MODE"):
        validate_arbitration_mode("sometimes")
    with pytest.raises(ValueError, match="expected 0..100"):
        validate_canary_percent(101)
    with pytest.raises(ValueError, match="CANARY_MATCH_ID_REQUIRED"):
        should_use_arbitrated_stats(mode="canary", match_id=None)


def test_goals_proxy_is_last_tier_a_overall_fallback() -> None:
    result = resolve(
        [
            candidate(
                "home",
                provider=GOALS_PROXY,
                source_key=GOALS_PROXY,
                value=1.2,
            )
        ],
        [
            candidate(
                "away",
                provider=GOALS_PROXY,
                source_key=GOALS_PROXY,
                value=1.0,
            )
        ],
    )
    assert result.family_sources["overall_xg"] == GOALS_PROXY
    assert "FALLBACK" in result.selection_reasons["overall_xg"]
