"""Regression coverage for production Over/Under decision invariants."""

import json

from backend.core.math.ensemble import _compute_ensemble_markets
from backend.services.market_service import _python_select_markets
from backend.core.totals_quote import resolve_totals_quote


def test_high_scoring_h2h_without_gap_does_not_crash_selector():
    probabilities = _compute_ensemble_markets(1.0, 1.0)
    high_scoring_h2h = [
        {"home_score": 2, "away_score": 1}
        for _ in range(5)
    ]

    result = _python_select_markets(
        probabilities,
        None,
        high_scoring_h2h,
        "",
        "Home",
        "Away",
    )

    assert result["over_under"]["prediction"] == "Under"


def test_no_exact_ou_quote_is_analysis_only_and_never_legacy_best_bet():
    """A missing executable price is unknown economics, never zero-EV ranking input."""
    result = _python_select_markets(
        _compute_ensemble_markets(1.0, 1.0),
        None,
        [],
        "",
        "Home",
        "Away",
    )

    over_under = result["over_under"]
    assert over_under["entry_odds"] is None
    assert over_under["execution_status"] == "ANALYSIS_ONLY"
    assert over_under["economics_status"] == "UNAVAILABLE_MISSING_EXACT_QUOTE"
    assert over_under["best_bet_eligible"] is False
    assert result["best_bet"] is None


def test_all_market_picks_remain_analysis_only_when_odds_snapshot_is_missing():
    result = _python_select_markets(
        _compute_ensemble_markets(1.0, 1.0),
        None,
        [],
        "",
        "Home",
        "Away",
    )

    for market in ("1x2", "over_under", "asian_handicap", "btts", "double_chance", "eu_handicap"):
        item = result[market]
        assert item["entry_odds"] is None
        assert item["economics_status"] == "UNAVAILABLE_MISSING_EXACT_QUOTE"
        assert item["analysis_candidate"] is True
        assert item["best_bet_eligible"] is False
        assert item["python_expected_return"] is None
        assert item["python_price_edge"] is None
        assert item["robust_ev"] is None
    assert result["best_bet"] is None
    assert result["best_bet_observability"]["ranking_candidate_count"] == 0
    assert result["best_bet_observability"]["readiness_best_bet_invalidated_after_selection"] == 0


def test_probability_engine_exposes_explicit_one_one_probability():
    probabilities = _compute_ensemble_markets(1.1, 1.1)

    # Adaptive score support retains the previously truncated Poisson tail,
    # so the normalized 1-1 cell is 13.75% rather than the old 0..6-grid 13.76%.
    assert probabilities["p_1_1_pct"] == 13.75


def test_cross_market_keeps_btts_yes_when_one_one_probability_is_material():
    probabilities = _compute_ensemble_markets(1.1, 1.1)
    probabilities["p_btts"] = {"yes": 60.0, "no": 40.0}

    result = _python_select_markets(
        probabilities,
        None,
        [],
        "",
        "Home",
        "Away",
    )

    assert result["btts"]["prediction"] == "Yes"


def test_totals_quote_requires_exact_line_for_execution():
    quote = resolve_totals_quote(
        3.5,
        "Under",
        {"line": 2.5, "under": 1.90, "implied_under": 0.50},
        [{"line": 2.5, "under": 1.90, "implied_under": 0.50}],
    )

    assert quote == {
        "implied_prob": None,
        "raw_odds": None,
        "source": "missing",
        "executable": False,
    }


def test_interpolated_totals_quote_is_informational_only():
    quote = resolve_totals_quote(
        3.5,
        "Under",
        None,
        [
            {"line": 3.0, "implied_under": 0.65},
            {"line": 4.0, "implied_under": 0.85},
        ],
    )

    assert quote["implied_prob"] == 0.75
    assert quote["source"] == "interpolated"
    assert quote["executable"] is False


def test_exact_main_totals_quote_is_executable():
    quote = resolve_totals_quote(
        2.5,
        "Over",
        {"line": 2.5, "over": 1.92, "implied_over": 0.52},
        [],
    )

    assert quote["implied_prob"] == 0.52
    assert quote["raw_odds"] == 1.92
    assert quote["source"] == "exact_main"
    assert quote["executable"] is True


def test_value_bet_detector_does_not_cross_line_for_totals_quote():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.models.database import Base, Match, MatchOdds, Prediction
    from backend.services.odds_service import detect_value_bets

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="H", away_team="A", league="Test"))
    db.add(
        MatchOdds(
            match_id=1,
            source="test",
            bookmaker="Book",
            market="totals",
            home_odds=1.91,
            away_odds=1.91,
            over_under_line=2.5,
        )
    )
    db.add(
        Prediction(
            match_id=1,
            prediction_type="over_under",
            prediction_value="Under 3.5",
            confidence=0.70,
            reasoning="Under 3.5 model=80.0% vs implied=76.0%",
        )
    )
    db.commit()

    detect_value_bets(1, db)
    prediction = db.query(Prediction).one()

    assert prediction.is_value_bet is False
    assert prediction.market_implied_prob is None
    assert prediction.value_bet_edge == 0.0


def test_generic_clv_does_not_cross_from_selected_line_to_main_total():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.models.database import Base, Match, Prediction
    from backend.services.odds_service import compute_clv

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="H", away_team="A", league="Test"))
    db.add(Prediction(
        match_id=1,
        prediction_type="over_under",
        prediction_value="Under 3.5",
        odds_at_prediction=json.dumps({"totals": {"line": 2.5, "implied_under": 0.48}}),
        odds_at_close=json.dumps({"totals": {"line": 2.5, "implied_under": 0.52}}),
    ))
    db.commit()

    assert compute_clv(1, db) is None
    db.close()


def test_generic_clv_uses_exact_selected_line_from_new_totals_snapshot():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.models.database import Base, Match, Prediction
    from backend.services.odds_service import build_clv_snapshot, compute_clv

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="H", away_team="A", league="Test"))
    open_snapshot = build_clv_snapshot({
        "fetched_at": "2026-08-08T10:00:00",
        "totals": {"line": 2.5, "over": 1.9, "under": 1.9, "implied_over": 0.52, "implied_under": 0.48},
        "totals_lines": [{"line": 3.5, "over": 2.1, "under": 1.7, "implied_over": 0.28, "implied_under": 0.72}],
    })
    close_snapshot = build_clv_snapshot({
        "fetched_at": "2026-08-08T11:00:00",
        "totals": {"line": 2.5, "over": 1.9, "under": 1.9, "implied_over": 0.52, "implied_under": 0.48},
        "totals_lines": [{"line": 3.5, "over": 2.2, "under": 1.65, "implied_over": 0.23, "implied_under": 0.77}],
    })
    db.add(Prediction(
        match_id=1,
        prediction_type="over_under",
        prediction_value="Under 3.5",
        odds_at_prediction=json.dumps(open_snapshot),
        odds_at_close=json.dumps(close_snapshot),
    ))
    db.commit()

    assert compute_clv(1, db)["over_under"]["book_clv_pp"] == 5.0
    db.close()


def test_min_odds_does_not_gate_an_interpolated_totals_line(monkeypatch):
    from backend.services import market_service as ms

    # Isolasi dari arm operator di .env (OU_SUPPRESS_LINES/OU_LEAGUE_BLOCK/OU_EDGE_FLOOR):
    # test ini menguji perilaku DEFAULT, bukan konfigurasi arm yang sedang aktif.
    monkeypatch.setattr(ms, "_OU_SUPPRESS_LINES_CFG", set())
    monkeypatch.setattr(ms, "_OU_LEAGUE_BLOCK_CFG", set())
    monkeypatch.setattr(ms, "_OU_EDGE_FLOOR_CFG", 1.5)

    probabilities = _compute_ensemble_markets(0.8, 0.8)
    probabilities["ou_table"].update({"2.5": 30.0, "3.5": 10.0})
    market_odds = {
        "totals": {
            "line": 2.5, "over": 10.0, "under": 1.10,
            "implied_over": 0.10, "implied_under": 0.90,
        },
        "totals_lines": [
            {"line": 3.0, "over": 1.90, "under": 1.10, "implied_over": 0.55, "implied_under": 0.45},
            {"line": 4.0, "over": 1.90, "under": 1.20, "implied_over": 0.35, "implied_under": 0.75},
        ],
    }

    result = _python_select_markets(probabilities, market_odds, [], "", "Home", "Away")
    over_under = result["over_under"]

    assert over_under["implied_source"] == "interpolated"
    assert over_under["gated"] is False
    assert "MinOdds" not in over_under.get("reasoning", "")


def test_ai_analysis_does_not_present_interpolated_totals_odds_as_executable():
    from backend.services.ai_analysis_service import _pick_odds

    summary = {
        "totals": {"line": 2.5, "over": 1.9, "under": 1.9},
        "totals_lines": [
            {"line": 3.0, "over": 1.9, "under": 1.10},
            {"line": 4.0, "over": 1.9, "under": 1.20},
        ],
    }

    assert _pick_odds("over_under", "Under 3.5", summary) is None


def test_selector_exposes_exact_totals_execution_contract():
    probabilities = _compute_ensemble_markets(0.8, 0.8)
    probabilities["ou_table"].update({"2.5": 30.0, "3.5": 10.0})
    result = _python_select_markets(
        probabilities,
        {
            "totals": {
                "line": 2.5, "over": 10.0, "under": 1.10,
                "implied_over": 0.10, "implied_under": 0.90,
            },
            "totals_lines": [
                {"line": 3.5, "over": 2.1, "under": 1.8, "implied_over": 0.25, "implied_under": 0.75},
            ],
        },
        [], "", "Home", "Away",
    )

    over_under = result["over_under"]
    assert over_under["prediction"] == "Under"
    assert over_under["line"] == "3.5"
    assert over_under["execution_status"] == "EXECUTABLE"
    assert over_under["quote_source"] == "exact_ladder"
    assert over_under["entry_odds"] == 1.8


def test_readiness_blocks_o_u_best_bet_without_exact_quote():
    from backend.services.prediction_readiness_service import build_prediction_readiness

    readiness = build_prediction_readiness(
        audit_snapshot={
            "graph_audit_result": "WARN",
            "warnings": [],
            "details": {"odds": {"status": "AVAILABLE"}},
        },
        market_odds={
            "totals": {"line": 2.5, "implied_over": 0.52, "implied_under": 0.48},
            "totals_lines": [
                {"line": 2.5, "implied_over": 0.52, "implied_under": 0.48},
            ],
        },
        model_result={
            "poisson_probs": {"home": 0.55, "draw": 0.25, "away": 0.20},
            "best_bet": {"market": "over_under", "selection": "Under 3.5"},
        },
        persist_requested=True,
    )

    assert readiness["ready_for_market_selection"] is False
    assert "MARKET_OU_LINE_MISSING" in readiness["blocking_reason_codes"]


def test_knockout_aggregate_does_not_force_over_against_model_probability():
    probabilities = _compute_ensemble_markets(
        0.9,
        0.9,
        is_cup=True,
        match_league="Conference League",
    )

    result = _python_select_markets(
        probabilities,
        None,
        [],
        "",
        "Home",
        "Away",
        cup_context={
            "first_leg": {},
            "aggregate": {
                "leader": "home",
                "home_agg_leg1": 1,
                "away_agg_leg1": 0,
            },
        },
        match_league="Conference League",
    )

    assert result["over_under"]["prediction"] == "Under"
    assert result["over_under"]["model_pct"] >= 50.0


def test_knockout_factor_is_selected_before_probability_calculation():
    from backend.core.math.knockout import knockout_lambda_factor

    assert knockout_lambda_factor("Champions League", "home") == 1.08
    assert knockout_lambda_factor("Europa League", "level") == 1.08
    assert knockout_lambda_factor("Conference League", "away") == 1.0


def test_smile_switch_controls_asian_total_lines(monkeypatch):
    import backend.core.config as config

    enabled = _compute_ensemble_markets(1.5, 1.2)
    monkeypatch.setattr(config, "SMILE_CORRECTION", False)
    disabled = _compute_ensemble_markets(1.5, 1.2)

    assert disabled["at_table"] == enabled["at_table"]
    assert disabled["ou_table"] == enabled["ou_table"]
    assert disabled["ou_legacy_diagnostic"]["at_table"]["3.75"] < enabled["ou_legacy_diagnostic"]["at_table"]["3.75"]


def test_whole_number_total_push_is_not_recorded_as_loss():
    from types import SimpleNamespace

    from backend.services.prediction_service import PredictionService

    service = object.__new__(PredictionService)
    match = SimpleNamespace(home_score=1, away_score=1)
    prediction = SimpleNamespace(
        prediction_type="over_under",
        prediction_value="Under 2.0",
    )

    assert service._evaluate_prediction(match, prediction) is None


def test_dc_guard_rejects_unreliable_team_sample():
    from backend.core.math.dc_ratings import guard_dc_lambdas

    guarded_home, guarded_away, meta = guard_dc_lambdas(
        1.5,
        1.2,
        13.054,
        1.156,
        4,
        4,
        0.5,
    )

    assert (guarded_home, guarded_away) == (1.5, 1.2)
    assert meta["reason"] == "MIN_APPS"


def test_dc_guard_clamps_extreme_rating_delta_before_blend():
    from backend.core.math.dc_ratings import guard_dc_lambdas

    guarded_home, guarded_away, meta = guard_dc_lambdas(
        1.5,
        1.2,
        13.054,
        1.156,
        12,
        12,
        0.5,
    )

    # Ratio cap 1.5 (audit 2026-09-25): dc_home 13.054/1.5 clamp ke 1.5×base=2.25,
    # lalu blend 0.5 → 1.875. dc_away dalam rentang → 1.178.
    assert (guarded_home, guarded_away) == (1.875, 1.178)
    assert meta["ratio_clamped"] is True


def _balanced_rows(n_teams: int, rounds: int = 4) -> list[tuple]:
    """Double round-robin ringkas (setiap tim main home & away seimbang)."""
    from datetime import datetime
    teams = [f"T{i}" for i in range(n_teams)]
    rows = []
    d = datetime(2026, 1, 1)
    for _ in range(rounds):
        for i in range(n_teams):
            for j in range(i + 1, n_teams):
                rows.append((teams[i], teams[j], 1, 1, d))
                rows.append((teams[j], teams[i], 1, 1, d))
    return rows


def test_dc_fit_gate_rejects_imbalanced_schedule():
    from backend.core.math.dc_ratings import validate_dc_fit
    # T0 main 8× home, 0× away → |H-A|=8 > 3.
    from datetime import datetime
    rows = [("T0", "T1", 1, 0, datetime(2026, 1, 1)) for _ in range(8)]
    rows += [("T2", "T3", 1, 1, datetime(2026, 1, 1))] * 4
    fit = {"teams": {"T0": (0.1, 0.0)}, "mu": 0.0, "home_adv": 0.1, "n_matches": len(rows)}
    ok, reason = validate_dc_fit(fit, rows)
    assert ok is False and reason.startswith("SCHEDULE_IMBALANCE")


def test_dc_fit_gate_rejects_out_of_range_home_adv():
    from backend.core.math.dc_ratings import validate_dc_fit
    rows = _balanced_rows(6)
    fit = {"teams": {}, "mu": 0.0, "home_adv": -0.13, "n_matches": len(rows)}
    ok, reason = validate_dc_fit(fit, rows)
    assert ok is False and reason.startswith("HOME_ADV_OUT_OF_RANGE")


def test_dc_fit_gate_rejects_incomplete_season():
    from backend.core.math.dc_ratings import validate_dc_fit
    rows = _balanced_rows(6)
    fit = {"teams": {}, "mu": 0.0, "home_adv": 0.2, "n_matches": len(rows)}
    ok, reason = validate_dc_fit(fit, rows, expected_matches=len(rows) / 0.5)
    assert ok is False and reason.startswith("INCOMPLETE")


def test_dc_fit_gate_accepts_balanced_complete_fit():
    from backend.core.math.dc_ratings import validate_dc_fit
    rows = _balanced_rows(6)
    fit = {"teams": {}, "mu": 0.0, "home_adv": 0.2, "n_matches": len(rows)}
    assert validate_dc_fit(fit, rows, expected_matches=len(rows))[0] is True
    assert validate_dc_fit(fit, rows)[0] is True


def test_dc_identity_merge_unifies_string_variants_only():
    from backend.core.math.dc_ratings import build_identity_merge
    keys = build_identity_merge([
        "AFC Bournemouth", "Bournemouth",
        "1. FC Heidenheim", "1. FC Heidenheim 1846",
        "FK Crvena zvezda", "FK Crvena Zvezda",
        "Manchester United", "Manchester City",
        "Bayern Munich", "FC Bayern München",
    ])
    # disatukan: aksen/kapital, token-subset, prefix klub
    assert keys["AFC Bournemouth"] == keys["Bournemouth"]
    assert keys["1. FC Heidenheim"] == keys["1. FC Heidenheim 1846"]
    assert keys["FK Crvena zvezda"] == keys["FK Crvena Zvezda"]
    # TIDAK disatukan: tim berbeda, dan varian yang butuh data alias
    assert keys["Manchester United"] != keys["Manchester City"]
    assert keys["Bayern Munich"] != keys["FC Bayern München"]


def test_dc_identity_merge_preserves_clean_leagues():
    from backend.core.math.dc_ratings import build_identity_merge
    names = ["Kawasaki Frontale", "Shimizu S-Pulse", "Urawa Red Diamonds", "FC Tokyo"]
    keys = build_identity_merge(names)
    assert len({keys[n] for n in names}) == len(names)


def test_ou_suppress_lines_abstains_without_rerouting(monkeypatch, caplog):
    from backend.services import market_service as ms

    caplog.set_level("INFO", logger=ms.__name__)
    probs = _compute_ensemble_markets(1.275, 1.275)  # λ_sum=2.55 → baseline pilih Under 3.5
    monkeypatch.setattr(ms, "_OU_SUPPRESS_LINES_CFG", set())
    base = ms._python_select_markets(probs, None, [], "", "Home", "Away")["over_under"]
    assert base["line"] == "3.5"

    monkeypatch.setattr(ms, "_OU_SUPPRESS_LINES_CFG", {3.5})
    sup = ms._python_select_markets(probs, None, [], "", "Home", "Away")["over_under"]
    # ABSTAIN: garis TIDAK di-re-route (tetap 3.5) tapi di-gate (exclude BB).
    assert sup["line"] == "3.5"
    assert sup["edge_floored"] is True
    assert sup["gated"] is True
    assert any(
        "[BB-Score] O/U hard-excluded: OU-SuppressLine:" in record.message
        for record in caplog.records
    )
    assert not any(
        "[BB-Score] O/U hard-excluded: edge floor aktif" in record.message
        for record in caplog.records
    )


def test_ou_league_block_abstains_for_listed_league(monkeypatch):
    from backend.services import market_service as ms

    probs = _compute_ensemble_markets(1.275, 1.275)  # λ_sum=2.55 → baseline pilih Under 3.5
    monkeypatch.setattr(ms, "_OU_SUPPRESS_LINES_CFG", set())
    monkeypatch.setattr(ms, "_OU_LEAGUE_BLOCK_CFG", set())
    base = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                     match_league="MLS")["over_under"]
    assert "OU-LeagueBlock" not in (base.get("gate_reason") or "")

    monkeypatch.setattr(ms, "_OU_LEAGUE_BLOCK_CFG", {"mls"})
    blk = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                    match_league="MLS")["over_under"]
    # ABSTAIN: pick/garis TIDAK berubah, hanya di-gate (keluar dari best_bet).
    assert blk["line"] == base["line"]
    assert blk["edge_floored"] is True
    assert blk["gated"] is True
    assert "OU-LeagueBlock" in (blk.get("gate_reason") or "")
    assert "OU-LeagueBlock" in (blk.get("reasoning") or "")

    # Pencocokan case-insensitive; liga di luar daftar tak terpengaruh.
    assert ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                     match_league="mls")["over_under"]["gated"] is True
    other = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                      match_league="Serie A")["over_under"]
    assert "OU-LeagueBlock" not in (other.get("gate_reason") or "")


def test_ou_league_edge_ceiling_gates_high_edge_in_listed_league(monkeypatch):
    from backend.services import market_service as ms

    probs = _compute_ensemble_markets(1.275, 1.275)
    monkeypatch.setattr(ms, "_OU_SUPPRESS_LINES_CFG", set())
    monkeypatch.setattr(ms, "_OU_LEAGUE_BLOCK_CFG", set())

    # Ceiling sangat tinggi → tak ada yang di-gate (perilaku normal).
    monkeypatch.setattr(ms, "_OU_LEAGUE_EDGE_CEILING_CFG", {"mls": 999.0})
    hi = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                   match_league="MLS")["over_under"]
    assert "OU-LeagueEdgeCeiling" not in (hi.get("gate_reason") or "")

    # Ceiling sangat rendah → pick (edge > ceiling) di-ABSTAIN; garis TIDAK berubah.
    monkeypatch.setattr(ms, "_OU_LEAGUE_EDGE_CEILING_CFG", {"mls": -999.0})
    lo = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                   match_league="MLS")["over_under"]
    assert lo["line"] == hi["line"]
    assert lo["gated"] is True
    assert "OU-LeagueEdgeCeiling" in (lo.get("gate_reason") or "")
    assert "OU-LeagueEdgeCeiling" in (lo.get("reasoning") or "")

    # Liga di luar daftar tak terpengaruh.
    other = ms._python_select_markets(probs, None, [], "", "Home", "Away",
                                      match_league="Serie A")["over_under"]
    assert "OU-LeagueEdgeCeiling" not in (other.get("gate_reason") or "")


def test_parse_league_edge_ceiling():
    from backend.services.market_service import parse_league_edge_ceiling
    assert parse_league_edge_ceiling("MLS:0,Liga 1 Peru:5") == {"mls": 0.0, "liga 1 peru": 5.0}
    assert parse_league_edge_ceiling("") == {}
    assert parse_league_edge_ceiling("garbage,Serie A:abc") == {}


def test_ou_prob_source_blend_changes_reported_probability(monkeypatch):
    from backend.services import market_service as ms

    probs = _compute_ensemble_markets(1.3, 1.3)  # λ_sum=2.6; gap tinggi membalik pick
    probs["gap_ou_pct"] = 65.0                   # blend memakai GAP
    monkeypatch.setattr(ms, "_OU_PROB_SOURCE_CFG", "ensemble")
    a = ms._python_select_markets(dict(probs), None, [], "", "Home", "Away")["over_under"]
    monkeypatch.setattr(ms, "_OU_PROB_SOURCE_CFG", "blend")
    b = ms._python_select_markets(dict(probs), None, [], "", "Home", "Away")["over_under"]
    assert (a["model_pct"], a["line"]) != (b["model_pct"], b["line"])


def _over_2_5_equals_over_3_5() -> dict:
    """Total distribution with P(Over 2.5) == P(Over 3.5) == 44%.

    The line scan then keeps Under 2.5 (model 56%) via the Pass-2 tie-break,
    which is the only way to reach the BTTS-Yes + Under 2.5 conflict branch.
    """
    return {
        "0": 0.20, "1": 0.18, "2": 0.18, "3": 0.00, "4": 0.14,
        "5": 0.10, "6": 0.07, "7": 0.05, "8": 0.04, "9": 0.02, "10": 0.02,
    }


def test_cross_market_flip_under_to_over_resets_blowout_gate(caplog):
    """Under-only blowout gate is cleared on the Under->Over cross-market flip.

    Behaviourally inert today (blowout needs Under NOT floored, and Over edge
    post-flip = -Under edge, so Over is floored anyway) — the reset is hygiene.
    The branch log is therefore the only observable; it appears once, from the
    canonical run only (the legacy counterfactual picks Under 3.5, no flip).
    """
    import logging

    probabilities = _compute_ensemble_markets(2.0, 0.5)  # lambda ratio 4.0 -> blowout fires
    probabilities["total_distribution"] = _over_2_5_equals_over_3_5()
    probabilities["p_btts"] = {"yes": 60.0, "no": 40.0}
    probabilities["p_1_1_pct"] = 5.0

    with caplog.at_level(logging.INFO, logger="backend.services.market_service"):
        result = _python_select_markets(probabilities, None, [], "", "Home", "Away")

    over_under = result["over_under"]
    assert over_under["prediction"] == "Over"
    assert over_under["line"] == "2.5"
    assert any(entry.get("rule") == "cross_market" for entry in over_under["rule_trace"])
    assert caplog.text.count("blowout gate (Under-only) di-reset") == 1


def test_cross_market_flip_reevaluates_edge_floor_and_records_trace(monkeypatch):
    """Post-flip Over edge passes the floor -> the stale Under floor must be cleared.

    λ anchor dipatok MATI (1.0) supaya arm O/U yang dibandingkan adalah model mentah
    (56%) dan BTTS (60%) jelas LEBIH kuat → konflik diselesaikan dengan FLIP O/U ke
    Over (branch yang diuji di sini). Dengan λ produksi (.env 0.5) O/U ter-anchor
    menjadi 60.5% → BTTS dianggap lebih lemah → konflik diselesaikan dengan ABSTAIN
    pada BTTS (`gate_reason=cross_market`), bukan flip; branch abstain itu sudah
    punya cakupannya sendiri (test_btts_gate_reason_tag / test_btts_no_bet_gates).
    """
    from backend.services import market_service as _ms
    monkeypatch.setattr(_ms, '_OU_MARKET_ANCHOR_LAMBDA_CFG', 1.0)
    probabilities = _compute_ensemble_markets(1.5, 1.0)
    probabilities["total_distribution"] = _over_2_5_equals_over_3_5()
    probabilities["p_btts"] = {"yes": 60.0, "no": 40.0}
    probabilities["p_1_1_pct"] = 5.0
    # Under 2.5 model 56% vs implied 65% -> edge -9% < floor -> pre-flip floored.
    # Over 2.5 model 44% vs implied 35% -> edge +9% >= floor -> post-flip must NOT be floored.
    market_odds = {
        "totals": {
            "line": 2.5, "over": 2.86, "under": 1.54,
            "implied_over": 0.35, "implied_under": 0.65,
        },
    }

    result = _python_select_markets(probabilities, market_odds, [], "", "Home", "Away")
    over_under = result["over_under"]

    assert over_under["prediction"] == "Over"
    assert over_under["line"] == "2.5"
    assert over_under["edge_floored"] is False
    assert over_under["edge"] > 1.5
    assert over_under["raw_confidence"] == 0.55
    assert any(entry.get("rule") == "cross_market" for entry in over_under["rule_trace"])
