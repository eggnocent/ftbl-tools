from types import SimpleNamespace


def test_forward_report_groups_frozen_direction_policy_without_prediction():
    from backend.tools.evaluate_ah_forward_evidence import build_report, render_markdown

    row = SimpleNamespace(
        match_id=901, prediction_id=None, selector_arm="target_matched_exact_v2",
        direction_policy_version="model_margin_direction_v1",
        entry_status="VALID", settlement_status="SETTLED", settlement_result="half_loss",
        entry_odds=1.9, profit_units=-0.5, clv=None,
        side="Home", line=-0.25, entry_debug_json={"decision_status": "BET"},
    )

    report = build_report([row])

    cohort = report["by_arm_and_direction_policy_version"]["target_matched_exact_v2"]["model_margin_direction_v1"]
    assert cohort["n"] == 1
    assert cohort["roi"] == -0.5
    assert "model_margin_direction_v1" in render_markdown(report)


def test_forward_report_uses_only_executable_settled_rows():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    rows = [
        SimpleNamespace(
            entry_status="VALID", settlement_status="SETTLED", settlement_result="win",
            entry_odds=2.0, profit_units=1.0, clv=0.04, side="Home", line=-0.5,
            model_probability=0.60, model_edge=0.08,
        ),
        SimpleNamespace(
            entry_status="MISSING_EXACT_QUOTE", settlement_status="SETTLED", settlement_result="loss",
            entry_odds=None, profit_units=None, clv=None, side="Away", line=0.25,
            model_probability=0.55, model_edge=0.0,
        ),
        SimpleNamespace(
            entry_status="VALID", settlement_status="PENDING", settlement_result=None,
            entry_odds=1.9, profit_units=None, clv=None, side="Home", line=-0.25,
            model_probability=0.58, model_edge=0.06,
        ),
    ]

    report = build_report(rows)

    assert report["counts"] == {
        "rows": 3,
        "valid_entry_rows": 2,
        "settled_rows": 2,
        "executable_settled_rows": 1,
        "missing_quote_rows": 1,
    }
    assert report["overall"]["roi"] == 1.0
    assert report["overall"]["clv_mean"] == 0.04
    assert report["overall"]["effective_rate"] == 1.0
    assert report["by_selection"]["Home -0.50"]["n"] == 1


def test_forward_report_empty_sample_is_explicitly_not_promotable():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    report = build_report([])

    assert report["overall"]["roi"] is None
    assert report["promotion_gate"]["eligible"] is False
    assert report["promotion_gate"]["reason"] == "INSUFFICIENT_EXECUTABLE_SAMPLE"


def test_forward_report_segments_legacy_and_exact_shadow_arms():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    rows = [
        SimpleNamespace(
            selector_arm="legacy_production", entry_status="VALID", settlement_status="SETTLED",
            settlement_result="loss", entry_odds=2.0, profit_units=-1.0, clv=-0.01,
            side="Home", line=-0.25,
        ),
        SimpleNamespace(
            selector_arm="exact_shadow", entry_status="VALID", settlement_status="SETTLED",
            settlement_result="win", entry_odds=2.0, profit_units=1.0, clv=0.03,
            side="Home", line=0.0,
        ),
    ]

    report = build_report(rows)

    assert report["by_arm"]["legacy_production"]["n"] == 1
    assert report["by_arm"]["legacy_production"]["roi"] == -1.0
    assert report["by_arm"]["exact_shadow"]["n"] == 1
    assert report["by_arm"]["exact_shadow"]["roi"] == 1.0
    assert report["promotion_gate"]["minimum_executable_rows"] == 200


def test_forward_report_keeps_v2_evidence_separate_and_tracks_coverage():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    row = SimpleNamespace(
        match_id=10,
        selector_arm="target_matched_exact_v2",
        entry_status="VALID",
        closing_status="VALID",
        settlement_status="SETTLED",
        settlement_result="win",
        entry_odds=2.0,
        profit_units=1.0,
        clv=0.03,
        side="Home",
        line=0.0,
        entry_debug_json={
            "was_snapped": True,
            "best_bet_selected": False,
            "edge_metric": "effective_cover_pp",
            "best_bet_hard_exclusion_reasons": ["LINE_PRIOR_UNMEASURED"],
        },
    )

    report = build_report([row])

    coverage = report["coverage_by_arm"]["target_matched_exact_v2"]
    assert coverage["snapped_rows"] == 1
    assert coverage["best_bet_selected_rows"] == 0
    assert coverage["edge_metrics"] == ["effective_cover_pp"]
    assert coverage["hard_exclusion_reasons"] == {"LINE_PRIOR_UNMEASURED": 1}
    assert report["promotion_gate"]["arm"] == "price_aware_shadow_v1"
    assert report["promotion_gate"]["executable_rows"] == 1


def test_forward_report_exposes_depth_cap_rejections_and_shadow_depth_diagnostics():
    from backend.tools.evaluate_ah_forward_evidence import build_report, render_markdown

    rows = [
        SimpleNamespace(
            match_id=20,
            selector_arm="target_matched_exact_v2",
            entry_status="MISSING_ALLOWED_EXACT_QUOTE",
            closing_status=None,
            settlement_status="PENDING",
            settlement_result=None,
            entry_odds=None,
            profit_units=None,
            clv=None,
            side="Home",
            line=-0.75,
            entry_debug_json={
                "depth_cap": 0.75,
                "snap_status": "NO_ALLOWED_QUOTE",
                "snap_policy_rejections": {"OUTSIDE_DEPTH_CAP": 1},
            },
        ),
        SimpleNamespace(
            match_id=20,
            selector_arm="price_aware_shadow_v1",
            entry_status="VALID",
            closing_status="VALID",
            settlement_status="PENDING",
            settlement_result=None,
            entry_odds=2.10,
            profit_units=None,
            clv=None,
            side="Home",
            line=-1.25,
            entry_debug_json={
                "decision_role": "PRICE_AWARE_COUNTERFACTUAL",
                "decision_status": "BET",
                "production_depth_cap": 0.75,
                "price_aware_outside_production_depth_cap": True,
            },
        ),
    ]

    report = build_report(rows)
    production = report["coverage_by_arm"]["target_matched_exact_v2"]
    shadow = report["coverage_by_arm"]["price_aware_shadow_v1"]

    assert production["missing_allowed_quote_rows"] == 1
    assert production["snap_statuses"] == {"NO_ALLOWED_QUOTE": 1}
    assert production["snap_policy_rejections"] == {"OUTSIDE_DEPTH_CAP": 1}
    assert shadow["price_aware_outside_production_depth_cap_rows"] == 1
    markdown = render_markdown(report)
    assert "Missing allowed" in markdown
    assert "snap policy rejections: OUTSIDE_DEPTH_CAP=1" in markdown
    assert "price-aware candidates outside production depth cap: 1" in markdown


def test_forward_report_compares_price_aware_on_paired_matches_only():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    rows = [
        SimpleNamespace(
            match_id=11, selector_arm="target_matched_exact_v2",
            entry_status="VALID", closing_status="VALID", settlement_status="SETTLED",
            settlement_result="loss", entry_odds=2.0, profit_units=-1.0, clv=-0.02,
            side="Home", line=-0.25, model_probability=0.55,
        ),
        SimpleNamespace(
            match_id=11, selector_arm="price_aware_shadow_v1",
            entry_status="VALID", closing_status="VALID", settlement_status="SETTLED",
            settlement_result="win", entry_odds=2.0, profit_units=1.0, clv=0.03,
            side="Away", line=0.25, model_probability=0.60,
            entry_debug_json={"decision_role": "PRICE_AWARE_COUNTERFACTUAL"},
        ),
        # Unpaired rows must not influence the comparative estimates.
        SimpleNamespace(
            match_id=12, selector_arm="price_aware_shadow_v1",
            entry_status="VALID", closing_status="VALID", settlement_status="SETTLED",
            settlement_result="win", entry_odds=2.0, profit_units=1.0, clv=0.06,
            side="Home", line=-0.50, model_probability=0.65,
        ),
    ]

    report = build_report(rows)

    comparison = report["price_aware_comparison"]
    assert comparison["paired_settled_rows"] == 1
    assert comparison["changed_contract_rows"] == 1
    assert comparison["profit_delta_mean"] == 2.0
    assert comparison["clv_delta_mean"] == 0.05
    assert report["coverage_by_arm"]["price_aware_shadow_v1"]["decision_roles"] == {
        "PRICE_AWARE_COUNTERFACTUAL": 1,
        "PRODUCTION": 1,
    }


def test_forward_report_keeps_price_aware_no_bet_out_of_roi():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    row = SimpleNamespace(
        match_id=13, selector_arm="price_aware_shadow_v1",
        entry_status="VALID", closing_status="VALID", settlement_status="SETTLED",
        settlement_result="win", entry_odds=2.0, profit_units=None, clv=0.03,
        side="Home", line=-0.25, model_probability=0.60,
        entry_debug_json={
            "decision_role": "PRICE_AWARE_COUNTERFACTUAL",
            "decision_status": "NO_BET",
        },
    )

    report = build_report([row])

    assert report["by_arm"] == {}
    coverage = report["coverage_by_arm"]["price_aware_shadow_v1"]
    assert coverage["valid_entry_rows"] == 1
    assert coverage["decision_statuses"] == {"NO_BET": 1}


def test_forward_report_segments_prefix_legacy_markers():
    """Baris pra-fix tanpa marker versi dipisahkan sebagai UNVERSIONED."""
    from backend.tools.evaluate_ah_forward_evidence import build_report

    rows = [
        SimpleNamespace(
            selector_arm="target_matched_exact_v2", match_id=31,
            entry_status="VALID", settlement_status="SETTLED", settlement_result="win",
            entry_odds=2.0, profit_units=1.0, clv=None, side="Home", line=-0.25,
            model_edge=0.05, model_probability=0.55,
            entry_debug_json={
                "model_edge_capture_version": "explicit_units_v1",
                "profit_units_version": "phantom_fixed_v1",
            },
        ),
        SimpleNamespace(
            selector_arm="target_matched_exact_v2", match_id=32,
            entry_status="VALID", settlement_status="SETTLED", settlement_result="half_loss",
            entry_odds=1.9, profit_units=-0.5, clv=None, side="Away", line=0.25,
            model_edge=0.02, model_probability=0.52,
            entry_debug_json={},
        ),
    ]

    report = build_report(rows)
    coverage = report["coverage_by_arm"]["target_matched_exact_v2"]

    assert coverage["model_edge_capture_versions"] == {"UNVERSIONED": 1, "explicit_units_v1": 1}
    assert coverage["profit_units_versions"] == {"UNVERSIONED": 1, "phantom_fixed_v1": 1}


def test_forward_report_blocks_promotion_when_one_match_arm_is_duplicated():
    from backend.tools.evaluate_ah_forward_evidence import build_report

    rows = [
        SimpleNamespace(
            id=index,
            match_id=7,
            selector_arm="exact_shadow",
            entry_status="VALID",
            settlement_status="SETTLED",
            settlement_result="win",
            entry_odds=2.0,
            profit_units=1.0,
            clv=0.03,
            side="Home",
            line=-0.25,
        )
        for index in range(1, 101)
    ]

    report = build_report(rows)

    assert report["integrity"]["duplicate_valid_match_arms"] == [
        {"match_id": 7, "selector_arm": "exact_shadow", "count": 100}
    ]
    assert report["by_arm"]["exact_shadow"]["n"] == 1
    assert report["promotion_gate"]["eligible"] is False
    assert report["promotion_gate"]["reason"] == "DUPLICATE_VALID_MATCH_ARM"
