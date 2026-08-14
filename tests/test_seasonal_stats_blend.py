from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.seasonal_stats_blend import (
    blend_lambda_inputs,
    current_season_weight,
    prior_season_key,
)
from backend.models.database import Base, Match, MatchStatistics, TeamStats
from backend.core.prediction.lambda_computer import compute_legacy_lambda
from backend.services.form_calculator import calculate_form
from backend.services.prediction_service import PredictionService


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_transition_weights_and_season_keys():
    assert prior_season_key("2026-2027") == "2025-2026"
    assert prior_season_key("2026") == "2025"
    assert prior_season_key("PIT") is None
    assert [current_season_weight(n) for n in (0, 2, 3, 4, 5, 7, 8, 9, 10)] == [
        0.10, 0.10, 0.25, 0.25, 0.50, 0.50, 0.75, 0.75, 1.00,
    ]


def test_blend_is_per_metric_and_never_fabricates_zero():
    out = blend_lambda_inputs(
        {"xg_per_match": 2.0, "xga_per_match": None, "matches_played": 3},
        {"xg_per_match": 1.0, "xga_per_match": 1.4},
        completed_matches=3,
        prior_source="team_prior",
        prior_matches=30,
    )
    assert out["xg_per_match"] == 1.25
    assert out["xga_per_match"] == 1.4
    assert out["matches_played"] == 3
    assert out["seasonal_blend"]["metrics"] == {
        "xg_per_match": "blended", "xga_per_match": "prior_only",
    }


def _add_match(db, mid, date, home, away, hs, aas, hxg, axg):
    db.add(Match(
        id=mid, league="Test League", season="2025-2026", status="finished",
        match_date=date, home_team=home, away_team=away,
        home_score=hs, away_score=aas,
    ))
    db.add(MatchStatistics(match_id=mid, home_xg=hxg, away_xg=axg))


def test_prediction_service_uses_only_completed_pre_kickoff_matches_and_prior_team_baseline():
    db = _db()
    db.add(TeamStats(
        team_name="A", league="Test League", season="2024-2025", matches_played=30,
        xg_per_match=1.0, xga_per_match=1.2, avg_goals_for=1.1, avg_goals_against=1.0,
    ))
    # Three completed fixtures: current xG for A is 2.0.  The target and a
    # later fixture would corrupt this result if the cutoff guard failed.
    _add_match(db, 1, datetime(2025, 7, 2), "A", "B", 2, 0, 2.0, 0.3)
    _add_match(db, 2, datetime(2025, 7, 9), "C", "A", 0, 2, 0.4, 2.0)
    _add_match(db, 3, datetime(2025, 7, 16), "A", "D", 2, 0, 2.0, 0.5)
    _add_match(db, 99, datetime(2025, 7, 23), "A", "Target", 9, 9, 9.0, 9.0)
    _add_match(db, 100, datetime(2025, 8, 1), "A", "Future", 8, 8, 8.0, 8.0)
    db.commit()

    target = db.query(Match).filter(Match.id == 99).one()
    service = PredictionService(db, read_season="2025-2026")
    out = service._blend_one_early_season_stats(
        {"stats_source": "Test League", "xg_per_match": 99.0},
        target, "A", None,
    )

    # At three games: 25% current (2.0) + 75% prior (1.0) = 1.25.
    assert out["xg_per_match"] == 1.25
    assert out["matches_played"] == 3
    assert out["seasonal_blend"]["prior_source"] == "team_prior"
    assert out["seasonal_blend"]["recent_xg"]["available"] is True
    assert out["xg_last5"] == 2.0


def test_observed_rates_do_not_cross_season_labels_inside_same_calendar_year():
    """Calendar-year leagues must not absorb split-season rows with 2026 dates.

    This mirrors the J1 League leak where rows labelled ``2025-2026`` occurred
    in early 2026 and made a 2-match current season look like a mature 20-match
    sample.
    """
    db = _db()
    db.add(TeamStats(
        team_name="A", league="J1 League", season="2025", matches_played=38,
        xg_per_match=1.0, xga_per_match=1.2,
    ))
    for i in range(18):
        db.add(Match(
            id=1000 + i, league="J1 League", season="2025-2026",
            status="finished", match_date=datetime(2026, 2, 1 + i),
            home_team="A", away_team=f"Leak{i}", home_score=4, away_score=0,
        ))
        db.add(MatchStatistics(match_id=1000 + i, home_xg=4.0, away_xg=0.2))
    for i, when in enumerate((datetime(2026, 3, 18), datetime(2026, 3, 21))):
        db.add(Match(
            id=2000 + i, league="J1 League", season="2026",
            status="finished", match_date=when,
            home_team="A", away_team=f"Current{i}", home_score=1, away_score=1,
        ))
        db.add(MatchStatistics(match_id=2000 + i, home_xg=2.0, away_xg=1.0))
    target = Match(
        id=99, league="J1 League", season="2026", status="scheduled",
        match_date=datetime(2026, 8, 7), home_team="A", away_team="Target",
    )
    db.add(target)
    db.commit()

    out = PredictionService(db, read_season="2026")._blend_one_early_season_stats(
        {"stats_source": "J1 League", "xg_per_match": 99.0},
        target, "A", None,
    )

    assert out["matches_played"] == 2
    assert out["seasonal_blend"]["current_completed_matches"] == 2
    assert out["seasonal_blend"]["current_weight"] == 0.10
    assert out["seasonal_blend"]["prior_weight"] == 0.90
    assert out["seasonal_blend"]["prior_source"] == "team_prior"
    # Guard kebocoran — subjek test ini — TIDAK berubah: 18 laga berlabel
    # 2025-2026 (xG 4.0) tetap tak terserap. Kalau bocor, nilainya akan
    # mendekati 4.0, bukan ~1.
    assert out["xg_per_match"] < 2.0

    # 2026-08-15: rate musim dari agregat PIT butuh ≥3 observasi xG
    # (`_MIN_CURRENT_XG_MATCHES_FOR_RATE`). Sampel di sini n=2, jadi rate
    # musim berjalan tak diterbitkan dan blend memakai prior saja → 1.0
    # (dulu 1.1 = 0.10×2.0 + 0.90×1.0). Jadwal bobot TIDAK menutup kasus ini:
    # ia digerakkan `matches_played`, bukan jumlah laga yang PUNYA xG.
    assert out["xg_per_match"] == 1.0
    assert out["seasonal_blend"]["metrics"]["xg_per_match"] == "prior_only"


def test_promoted_team_uses_prior_league_average_baseline():
    db = _db()
    db.add_all([
        TeamStats(team_name="Old A", league="Test League", season="2024-2025", matches_played=30, xg_per_match=1.0, xga_per_match=1.1),
        TeamStats(team_name="Old B", league="Test League", season="2024-2025", matches_played=30, xg_per_match=1.4, xga_per_match=1.2),
    ])
    target = Match(
        id=200, league="Test League", season="2025-2026", status="scheduled",
        match_date=datetime(2025, 7, 23), home_team="Promoted", away_team="B",
    )
    db.add(target)
    _add_match(db, 201, datetime(2025, 7, 2), "Promoted", "B", 2, 0, 2.0, 0.3)
    db.commit()

    out = PredictionService(db, read_season="2025-2026")._blend_one_early_season_stats(
        {"stats_source": "Test League", "xg_per_match": 99.0}, target, "Promoted", None,
    )
    # Subjek test ini — baseline promosi memakai rata-rata liga — tak berubah.
    assert out["seasonal_blend"]["prior_source"] == "league_prior_fallback"

    # 2026-08-15: dulu 1.28 = 10% current (2.0, dari SATU laga) + 90% prior 1.2.
    # Rate musim kini butuh ≥3 observasi xG, jadi laga tunggal itu tak lagi
    # menyumbang dan hasilnya rata-rata liga apa adanya.
    assert out["xg_per_match"] == 1.2
    assert out["seasonal_blend"]["metrics"]["xg_per_match"] == "prior_only"


def test_current_season_xg_fallback_excludes_prior_season_and_target_match():
    db = _db()
    _add_match(db, 1, datetime(2024, 11, 1), "A", "Old", 1, 0, 4.0, 0.1)
    _add_match(db, 2, datetime(2025, 7, 2), "A", "Current", 1, 0, 1.2, 0.4)
    _add_match(db, 99, datetime(2025, 7, 9), "A", "Target", 9, 9, 9.0, 9.0)
    db.commit()

    out = PredictionService(db, read_season="2025-2026")._get_xg_from_match_stats(
        "A", league="Test League", season="2025-2026",
        cutoff_at=datetime(2025, 7, 9), exclude_match_id=99,
    )
    assert out["xg_per_match"] == 1.2
    assert out["xg_last5"] == 1.2


def test_match_statistics_averages_are_current_season_and_pre_kickoff_only():
    db = _db()
    _add_match(db, 1, datetime(2024, 11, 1), "A", "Old", 1, 0, 1.0, 0.1)
    _add_match(db, 2, datetime(2025, 7, 2), "A", "Current", 1, 0, 1.2, 0.4)
    _add_match(db, 99, datetime(2025, 7, 9), "A", "Target", 9, 9, 9.0, 9.0)
    db.query(MatchStatistics).filter(MatchStatistics.match_id == 1).update({"home_shots": 99.0})
    db.query(MatchStatistics).filter(MatchStatistics.match_id == 2).update({"home_shots": 12.0})
    db.query(MatchStatistics).filter(MatchStatistics.match_id == 99).update({"home_shots": 88.0})
    db.commit()

    out = PredictionService(db, read_season="2025-2026")._get_match_stats_avg(
        "A", "Test League", season="2025-2026",
        cutoff_at=datetime(2025, 7, 9), exclude_match_id=99,
    )
    assert out["ms_avg_shots"] == 12.0


def test_early_season_does_not_reuse_prior_l5_or_form_as_current_signal():
    db = _db()
    db.add(TeamStats(
        team_name="A", league="Test League", season="2024-2025", matches_played=30,
        xg_per_match=1.1, xga_per_match=1.2, xg_home_last5=2.5, xga_home_last5=0.2,
        form="L L L L L",
    ))
    # Previous season losses must not become the current form.
    for i in range(5):
        _add_match(db, 10 + i, datetime(2025, 5, 1 + i), "A", f"Old{i}", 0, 1, 0.3, 1.0)
    # One current-season result without match-level xG: no L5 momentum allowed.
    _add_match(db, 50, datetime(2025, 7, 2), "A", "Current", 1, 0, None, None)
    target = Match(
        id=99, league="Test League", season="2025-2026", status="scheduled",
        match_date=datetime(2025, 7, 9), home_team="A", away_team="Target",
    )
    db.add(target)
    db.commit()

    service = PredictionService(db, read_season="2025-2026")
    out = service._blend_one_early_season_stats(
        {"stats_source": "Test League", "xg_home_last5": 2.5, "form": "L L L L L"},
        target, "A", None,
    )
    assert out["xg_home_last5"] is None
    assert out["seasonal_blend"]["recent_xg"] == {
        "minimum_matches": 3,
        "overall_matches": 0,
        "home_matches": 0,
        "away_matches": 0,
        "available": False,
        "reason": "INSUFFICIENT_CURRENT_SEASON_XG",
    }
    assert calculate_form(
        "A", "Test League", db, season="2025-2026", cutoff_at=target.match_date,
    ) == "W"


def test_lambda_shadow_disables_l5_when_current_xg_coverage_is_insufficient():
    unavailable = {"seasonal_blend": {"recent_xg": {"available": False}}}
    home = {**unavailable, "xg_home_pm": 1.2, "xga_home_pm": 1.0, "xg_home_last5": 3.0, "xga_home_last5": 3.0}
    away = {**unavailable, "xg_away_pm": 1.1, "xga_away_pm": 1.0, "xg_away_last5": 3.0, "xga_away_last5": 3.0}
    lam_home, lam_away, meta = compute_legacy_lambda(home, away, "Test League")
    assert (lam_home, lam_away) == (1.2, 1.1)
    assert {step["name"] for step in meta["steps"]} >= {"l5_defensive_momentum_disabled"}
