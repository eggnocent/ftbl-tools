from types import SimpleNamespace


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
    assert report["promotion_gate"]["minimum_executable_rows"] == 100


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
