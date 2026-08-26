from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from competition_formats import (
    FORMAT_LEAGUE_SINGLE_MATCH,
    FORMAT_SINGLE_LEG_FINAL,
    FORMAT_TWO_LEG,
    SUPPORTED_UEFA_SEASONS,
    resolve_competition_code,
    resolve_competition_rule,
    valid_qualifying_path,
)


@pytest.mark.parametrize("competition", ["UCL", "UEL", "UECL"])
@pytest.mark.parametrize("season", SUPPORTED_UEFA_SEASONS)
def test_all_supported_competitions_have_league_and_final_rules(competition, season):
    league = resolve_competition_rule(
        competition, season, "LEAGUE_PHASE", "LEAGUE_PHASE",
    )
    final = resolve_competition_rule(
        competition, season, "KNOCKOUT_PHASE", "FINAL",
    )

    assert league is not None
    assert league.match_format == FORMAT_LEAGUE_SINGLE_MATCH
    assert league.league_phase_matches_per_team == (6 if competition == "UECL" else 8)
    assert final is not None
    assert final.match_format == FORMAT_SINGLE_LEG_FINAL
    assert final.neutral_site is True
    assert final.nominal_home_only is True
    assert final.away_goals_applies is False


def test_qf_and_sf_second_leg_policy_changes_after_2024_25():
    old = resolve_competition_rule(
        "UCL", "2024/25", "KNOCKOUT_PHASE", "QUARTER_FINALS",
    )
    new = resolve_competition_rule(
        "UCL", "2025-2026", "KNOCKOUT_PHASE", "QUARTER_FINALS",
    )

    assert old and old.second_leg_host_policy == "DRAW_DETERMINED"
    assert new and new.second_leg_host_policy == "LEAGUE_RANK_INHERITED"


def test_qualifying_path_matrix_rejects_illegal_path():
    uel_q2 = resolve_competition_rule(
        "UEL", "2026-2027", "QUALIFYING", "SECOND_QUALIFYING_ROUND",
    )
    ucl_q2 = resolve_competition_rule(
        "UCL", "2026-2027", "QUALIFYING", "SECOND_QUALIFYING_ROUND",
    )

    assert uel_q2 and uel_q2.match_format == FORMAT_TWO_LEG
    assert valid_qualifying_path(uel_q2, "MAIN") is True
    assert valid_qualifying_path(uel_q2, "CHAMPIONS") is False
    assert ucl_q2 and valid_qualifying_path(ucl_q2, "LEAGUE") is True
    uel_playoff = resolve_competition_rule(
        "UEL", "2026-2027", "QUALIFYING", "QUALIFYING_PLAY_OFFS",
    )
    assert uel_playoff is not None
    assert valid_qualifying_path(uel_playoff, None) is True
    assert valid_qualifying_path(uel_playoff, "MAIN") is False


def test_future_and_malformed_seasons_fail_closed():
    assert resolve_competition_rule(
        "UCL", "2027-2028", "LEAGUE_PHASE", "LEAGUE_PHASE",
    ) is None
    assert resolve_competition_rule(
        "UCL", "2026-2028", "LEAGUE_PHASE", "LEAGUE_PHASE",
    ) is None


def test_provider_aliases_share_canonical_competition_codes():
    assert resolve_competition_code("uefa.champions", provider="espn") == "UCL"
    assert resolve_competition_code("679", provider="sofascore") == "UEL"
    assert resolve_competition_code("UEFA Europa Conference League") == "UECL"
