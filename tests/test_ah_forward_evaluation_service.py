from datetime import datetime, timedelta

import pytest


@pytest.fixture
def mem_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    return TestSession, dbmod


def _summary(*, line=-0.25, home=1.95, away=1.95, implied_home=0.5128, implied_away=0.4872, fetched_at=None):
    return {
        "fetched_at": fetched_at or datetime(2026, 8, 8, 10, 0),
        "spreads_lines": [
            {
                "line": line,
                "home": home,
                "away": away,
                "implied_home": implied_home,
                "implied_away": implied_away,
            }
        ],
    }


def _result(side="Home", line="-0.25", model_pct=58.0, edge=6.7):
    return {
        "asian_handicap": {
            "side": side,
            "line": line,
            "model_pct": model_pct,
            "implied_pct": model_pct - edge,
            "edge": edge,
            "confidence": 0.64,
            "reasoning": "side=Home line=-0.25 model=58.0% vs implied=51.3% edge=+6.7%",
        }
    }


def _seed(TestSession, dbmod, *, kickoff, prediction=True):
    session = TestSession()
    match = dbmod.Match(
        id=10,
        home_team="Home",
        away_team="Away",
        league="Test League",
        match_date=kickoff,
        status="scheduled",
    )
    session.add(match)
    if prediction:
        session.add(
            dbmod.Prediction(
                id=20,
                match_id=10,
                prediction_type="asian_handicap",
                prediction_value="Home -0.25",
            )
        )
    session.commit()
    session.close()


def test_capture_entry_freezes_exact_selected_line_quote(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        PRODUCTION_SELECTOR_ARM,
        capture_entry_snapshot,
    )

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "VALID"
    assert row.side == "Home"
    assert row.line == -0.25
    assert row.entry_odds == 1.95
    assert row.entry_devig_implied_prob == 0.5128
    assert row.model_probability == 0.58
    assert row.model_edge == 0.067
    assert row.selector_arm == PRODUCTION_SELECTOR_ARM
    assert row.entry_debug_json["edge_metric"] == "legacy_unlabelled"
    session.close()


def test_capture_marks_edge_unit_and_profit_versions(mem_db):
    """Baris baru membawa satuan edge eksplisit + marker kohort profit."""
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        MODEL_EDGE_CAPTURE_VERSION,
        PROFIT_UNITS_VERSION,
        capture_entry_snapshot,
    )

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.model_edge is not None
    assert row.model_edge_unit == "fraction"
    assert row.entry_debug_json["model_edge_capture_version"] == MODEL_EDGE_CAPTURE_VERSION
    assert row.entry_debug_json["profit_units_version"] == PROFIT_UNITS_VERSION
    session.close()


def test_capture_freezes_direction_policy_without_prediction_link(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    first_result = _result()
    first_result["asian_handicap"]["direction_policy_version"] = "model_margin_direction_v1"
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=first_result,
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )
    second_result = _result()
    second_result["asian_handicap"]["direction_policy_version"] = "future_direction_v2"
    repeated = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=second_result,
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=30)),
        captured_at=kickoff - timedelta(minutes=29),
    )

    assert repeated.id == row.id
    row.prediction_id = None
    session.commit()
    session.expire_all()
    assert session.get(dbmod.AhForwardEvaluation, row.id).direction_policy_version == "model_margin_direction_v1"
    session.close()


def test_capture_keeps_missing_quote_visible_and_does_not_interpolate(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [{"line": -0.5, "home": 1.8, "away": 2.1}],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "MISSING_EXACT_QUOTE"
    assert row.entry_odds is None
    assert row.entry_devig_implied_prob is None
    session.close()


def test_capture_labels_policy_blocked_quote_and_preserves_cap_diagnostics(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    result = _result()
    result["asian_handicap"].update({
        "execution_status": "MISSING_ALLOWED_EXACT_QUOTE",
        "depth_cap": 0.75,
        "snap_status": "NO_ALLOWED_QUOTE",
        "snap_policy_rejections": {"OUTSIDE_DEPTH_CAP": 1},
        "snap_fallback_used": False,
    })
    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=result,
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [
                {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.45, "implied_away": 0.55},
            ],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "MISSING_ALLOWED_EXACT_QUOTE"
    assert row.entry_odds is None
    assert row.entry_debug_json["depth_cap"] == 0.75
    assert row.entry_debug_json["snap_status"] == "NO_ALLOWED_QUOTE"
    assert row.entry_debug_json["snap_policy_rejections"] == {"OUTSIDE_DEPTH_CAP": 1}
    session.close()


def test_price_aware_shadow_records_when_its_contract_exceeds_production_cap(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        PRICE_AWARE_SELECTOR_ARM,
        capture_price_aware_shadow_snapshot,
    )

    result = _result(line="-0.75")
    result["asian_handicap"]["depth_cap"] = 0.75
    result["poisson_probs"] = {
        "margin_distribution": {"0": 0.10, "1": 0.20, "2": 0.30, "3": 0.25, "4": 0.15},
    }
    session = TestSession()
    row = capture_price_aware_shadow_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=result,
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [
                {"line": -1.25, "home": 2.10, "away": 1.70, "implied_home": 0.40, "implied_away": 0.60},
            ],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.selector_arm == PRICE_AWARE_SELECTOR_ARM
    assert row.entry_status == "VALID"
    assert row.line == -1.25
    assert row.entry_debug_json["production_depth_cap"] == 0.75
    assert row.entry_debug_json["price_aware_outside_production_depth_cap"] is True
    session.close()


def test_first_valid_entry_is_idempotent_per_match_and_selector_arm(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    first = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )
    repeated = capture_entry_snapshot(
        session,
        match=match,
        result=_result(model_pct=61.0),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=30)),
        captured_at=kickoff - timedelta(minutes=29),
    )

    assert repeated.id == first.id
    assert session.query(dbmod.AhForwardEvaluation).count() == 1
    assert first.model_probability == 0.58
    session.close()


def test_missing_diagnostic_can_be_followed_by_one_valid_entry(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    missing = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds={
            "fetched_at": kickoff - timedelta(hours=2),
            "spreads_lines": [{"line": -0.50, "home": 1.8, "away": 2.1, "implied_home": 0.55, "implied_away": 0.45}],
        },
        captured_at=kickoff - timedelta(hours=1),
    )
    valid = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=30)),
        captured_at=kickoff - timedelta(minutes=29),
    )
    repeated_valid = capture_entry_snapshot(
        session,
        match=match,
        result=_result(model_pct=61.0),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=20)),
        captured_at=kickoff - timedelta(minutes=19),
    )

    assert missing.entry_status == "MISSING_EXACT_QUOTE"
    assert valid.entry_status == "VALID"
    assert repeated_valid.id == valid.id
    assert session.query(dbmod.AhForwardEvaluation).count() == 2
    session.close()


def test_capture_shadow_arm_keeps_exact_alternative_separate_from_legacy_pick(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        selection={
            "side": "Away",
            "line": "+0.50",
            "model_probability": 0.57,
            "edge": 0.03,
            "confidence": 0.60,
            "gated": False,
        },
        selector_arm="exact_shadow",
        market_odds=_summary(
            line=-0.50,
            home=1.85,
            away=2.05,
            implied_home=0.53,
            implied_away=0.47,
            fetched_at=kickoff - timedelta(hours=1),
        ),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.selector_arm == "exact_shadow"
    assert row.side == "Away"
    assert row.line == 0.50
    assert row.entry_status == "VALID"
    assert row.entry_odds == 2.05
    assert row.entry_devig_implied_prob == 0.47
    session.close()


def test_capture_target_matched_shadow_uses_nearest_exact_quote(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_target_matched_shadow_snapshot

    result = _result()
    result["poisson_probs"] = {
        "margin_distribution": {"-1": 0.15, "0": 0.25, "1": 0.40, "2": 0.20},
    }
    session = TestSession()
    row = capture_target_matched_shadow_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=result,
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [
                {"line": -0.50, "home": 2.05, "away": 1.80, "implied_home": 0.49, "implied_away": 0.51},
                {"line": 0.0, "home": 1.70, "away": 2.25, "implied_home": 0.58, "implied_away": 0.42},
            ],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row is not None
    assert row.selector_arm == "exact_shadow"
    assert row.side == "Home"
    assert row.line == 0.0
    assert row.entry_status == "VALID"
    assert row.entry_odds == 1.70
    session.close()


def test_capture_research_shadow_arms_are_separate_and_keep_production_unchanged(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        BEST_BET_LINE_POLICY_SELECTOR_ARM,
        FWB_POLICY_SELECTOR_ARM,
        PRICE_AWARE_SELECTOR_ARM,
        capture_best_bet_line_policy_shadow_snapshot,
        capture_fwb_policy_shadow_snapshot,
        capture_price_aware_shadow_snapshot,
    )

    result = _result()
    result["poisson_probs"] = {
        "margin_distribution": {"-1": 0.10, "0": 0.20, "1": 0.70},
    }
    result["asian_handicap"].update({
        "best_bet_line_policy_shadow_eligible": True,
        "best_bet_hard_exclusion_reasons": ["LINE_PRIOR_UNMEASURED"],
        "fwb_policy_shadow": {
            "side": "Away",
            "line": "+0.25",
            "model_pct": 58.0,
            "edge": 0.04,
            "confidence": 0.52,
            "gated": True,
            "fwb_action": "SKIP",
            "fwb_reason": "LLM_MARGIN_DISAGREE_EDGE_3_TO_5",
            "fwb_bucket": "EDGE_3_TO_5",
            "fwb_base_selection": {"side": "Home", "line": -0.25},
        },
    })
    summary = _summary(
        line=-0.25,
        home=2.50,
        away=1.60,
        implied_home=0.40,
        implied_away=0.60,
        fetched_at=kickoff - timedelta(hours=1),
    )
    session = TestSession()
    match = session.get(dbmod.Match, 10)
    price = capture_price_aware_shadow_snapshot(
        session, match=match, result=result, market_odds=summary,
        captured_at=kickoff - timedelta(minutes=50),
    )
    fwb = capture_fwb_policy_shadow_snapshot(
        session, match=match, result=result, market_odds=summary,
        captured_at=kickoff - timedelta(minutes=50),
    )
    policy = capture_best_bet_line_policy_shadow_snapshot(
        session, match=match, result=result, market_odds=summary,
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert price is not None and price.selector_arm == PRICE_AWARE_SELECTOR_ARM
    assert price.entry_debug_json["decision_role"] == "PRICE_AWARE_COUNTERFACTUAL"
    assert price.entry_debug_json["price_aware_expected_profit"] > 0
    assert fwb is not None and fwb.selector_arm == FWB_POLICY_SELECTOR_ARM
    assert fwb.side == "Away" and fwb.line == 0.25
    assert fwb.entry_debug_json["fwb_action"] == "SKIP"
    assert policy is not None and policy.selector_arm == BEST_BET_LINE_POLICY_SELECTOR_ARM
    assert policy.entry_debug_json["counterfactual_reason"] == "BEST_BET_LINE_POLICY_ONLY"
    assert result["asian_handicap"]["side"] == "Home"
    assert session.query(dbmod.AhForwardEvaluation).count() == 3
    session.close()


def test_price_aware_no_bet_is_retained_as_coverage_not_a_stake(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_price_aware_shadow_snapshot

    result = _result()
    result["poisson_probs"] = {
        "margin_distribution": {"-1": 0.25, "0": 0.50, "1": 0.25},
    }
    session = TestSession()
    row = capture_price_aware_shadow_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=result,
        market_odds=_summary(
            home=1.20,
            away=1.20,
            implied_home=0.80,
            implied_away=0.80,
            fetched_at=kickoff - timedelta(hours=1),
        ),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row is not None
    assert row.entry_status == "VALID"
    assert row.is_gated is True
    assert row.entry_debug_json["decision_status"] == "NO_BET"
    assert row.entry_debug_json["price_aware_decision"] == "NO_BET"
    session.close()


def test_close_and_settlement_record_clv_and_half_result(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        capture_closing_snapshot,
        capture_entry_snapshot,
        settle_finished_evaluations,
    )

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    entry = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )
    close_stats = capture_closing_snapshot(
        session,
        match=match,
        closing_odds=_summary(
            home=1.80,
            away=2.15,
            # 1/1.80 = 0.5556 dan 1/2.15 = 0.4651: implied harus ≤ keduanya, kalau
            # tidak devig-nya mustahil dan sengaja tidak diterbitkan (lihat
            # test_impossible_devig_is_not_published).
            implied_home=0.520,
            implied_away=0.440,
            fetched_at=kickoff - timedelta(minutes=5),
        ),
        captured_at=kickoff - timedelta(minutes=4),
    )
    assert close_stats == {"updated": 1, "valid": 1, "missing_exact_quote": 0, "outside_window": 0}
    assert entry.closing_odds == 1.80
    assert entry.clv == 0.0072

    match.status = "finished"
    match.home_score = 1
    match.away_score = 1
    session.commit()
    settled = settle_finished_evaluations(session)

    assert settled == {"settled": 1}
    assert entry.settlement_result == "half_loss"
    assert entry.profit_units == -0.5
    assert entry.actual_home_score == 1
    assert entry.actual_away_score == 1
    session.close()


def test_post_kickoff_entry_is_excluded(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds=_summary(fetched_at=kickoff + timedelta(minutes=1)),
        captured_at=kickoff + timedelta(minutes=2),
    )

    assert row.entry_status == "EXCLUDED_NOT_PRE_KICKOFF"
    assert row.entry_odds is None
    session.close()


def test_entry_records_pick_side_formation(mem_db):
    """Formasi sisi-pick direkam sebagai FITUR (hipotesis non-4-bek).

    Hipotesisnya terukur tapi post-hoc dan berlawanan dengan hasil uji cermin, jadi
    ia harus diuji forward — dan untuk itu fiturnya harus tersimpan sejak sekarang.
    """
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    for side, team, formation in (("home", "Home", "3-4-2-1"), ("away", "Away", "4-2-3-1")):
        session.add(dbmod.FotMobMatchLineup(
            match_id="10", fotmob_match_id="999", canonical_team_id=500 + (side == "away"),
            fotmob_team_id=f"t-{side}", team_name=team, side=side, formation=formation,
        ))
    session.commit()

    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(side="Home", line="-0.25"),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    debug = row.entry_debug_json
    assert debug["pick_side_formation"] == "3-4-2-1"
    assert debug["pick_side_defensive_line"] == 3
    assert debug["opponent_defensive_line"] == 4
    session.close()


def test_entry_leaves_formation_unknown_without_lineup(mem_db):
    """Tanpa baris lineup → None, BUKAN "4".

    Ini inti kebenarannya: ketiadaan data bukan bukti bahwa sisinya ber-4-bek.
    Menuliskannya sebagai 4 akan mengisi bucket kontrol dengan baris yang tak
    diketahui, dan itu persis cara sebuah hipotesis tampak terkonfirmasi.
    """
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(side="Home", line="-0.25"),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    debug = row.entry_debug_json
    assert debug["pick_side_formation"] is None
    assert debug["pick_side_defensive_line"] is None
    assert debug["opponent_defensive_line"] is None
    session.close()


def test_defensive_line_parses_and_rejects_junk():
    """"4-3-3" → 4; input tak terbaca → None (jangan menebak)."""
    from backend.services.ah_forward_evaluation_service import _defensive_line

    assert _defensive_line("4-3-3") == 4
    assert _defensive_line("3-4-2-1") == 3
    assert _defensive_line("5-3-2") == 5
    assert _defensive_line(None) is None
    assert _defensive_line("") is None
    assert _defensive_line("unknown") is None


def test_impossible_devig_is_not_published(mem_db):
    """devig > 1/odds itu mustahil (devig selalu ≤ implied mentah) → jangan terbitkan.

    Akarnya penamaan: `resolve_ah_quote` mengembalikan field `implied_home`/
    `implied_away` dari feed odds, dan eval menyimpannya sebagai "devig". Bila field
    itu dari snapshot/normalisasi lain, nilainya bisa melebihi 1/odds. Menerbitkannya
    mengotori tolok ukur kalibrasi, jadi yang benar adalah menolak — bukan menghitung
    devig sendiri, karena `model_edge` di baris yang sama dihitung produksi terhadap
    angka ini dan menggantinya membuat (edge, implied) tak koheren.
    """
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    # odds Home 3.00 → 1/odds = 0.3333, tapi implied yang disuplai 0.40 → mustahil.
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(side="Home", line="-0.25"),
        market_odds=_summary(line=-0.25, home=3.0, away=1.40,
                             implied_home=0.40, implied_away=0.55,
                             fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "VALID", "kuotasinya tetap sah — yang ditolak hanya devig-nya"
    assert row.entry_odds == 3.0, "harga tetap direkam"
    assert row.entry_devig_implied_prob is None, "angka mustahil tidak boleh terbit"
    session.close()


def test_consistent_devig_is_still_published(mem_db):
    """Penjaga terhadap over-fire: devig yang sah harus tetap terekam.

    Tanpa ini, implementasi yang selalu menulis None juga akan lolos tes sebelumnya.
    """
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(side="Home", line="-0.25"),
        market_odds=_summary(line=-0.25, home=1.95, away=1.95,
                             implied_home=0.49, implied_away=0.49,
                             fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_devig_implied_prob == 0.49
    session.close()


def test_unpriced_entry_is_not_settled_as_a_phantom_loss(mem_db):
    """Baris tanpa harga eksekutabel tak boleh menyumbang MENANG maupun KALAH.

    Guard harga di `_profit_units` dulu berada DI BAWAH cabang `half_loss`/`loss`,
    jadi baris tanpa kuotasi dicatat rugi penuh (−0,5/−1,0) sementara cabang `win`
    mengembalikan None. Akibatnya tabel memproduksi kerugian phantom sambil
    membuang kemenangan pasangannya — bias yang selalu ke bawah. Terukur
    2026-09-24 pada arm produksi AH: 49 baris tanpa `entry_odds` membawa ≈−43 unit
    kerugian palsu, menarik ROI arm dari −16,3% (baris berkuotasi) ke −26,4%
    (seluruh baris). Tanpa harga, tak ada taruhan.
    """
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        capture_entry_snapshot,
        settle_finished_evaluations,
    )

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(side="Home", line="-0.25"),
        market_odds=_summary(fetched_at=kickoff + timedelta(minutes=1)),
        captured_at=kickoff + timedelta(minutes=2),
    )
    assert row.entry_odds is None, "prasyarat: baris ini memang tanpa harga"

    match = session.get(dbmod.Match, 10)
    match.status, match.home_score, match.away_score = "finished", 0, 2
    session.commit()
    settle_finished_evaluations(session)

    session.refresh(row)
    # Hasilnya TETAP dicatat sebagai bukti (transparansi), ...
    assert row.settlement_result == "loss"
    # ...tapi tanpa unit kerugian: yang tak pernah punya harga bukan taruhan.
    assert row.profit_units is None
    session.close()
