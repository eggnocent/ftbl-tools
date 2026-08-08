from backend.tools.audit_ah_odds_edge import audit_odds_row, build_report, render_markdown


def _row(**overrides):
    row = {
        "prediction_id": 1,
        "selection": "Home -0.25",
        "reasoning": "side=Home line=-0.25 model=56.6% vs implied=45.7% edge=+10.9%",
        "odds_at_prediction": '{"spreads": {"line": -0.25}}',
        "market_implied_prob": None,
        "value_bet_edge": None,
    }
    row.update(overrides)
    return row


def test_audit_detects_selected_line_not_present_in_main_snapshot():
    result = audit_odds_row(
        _row(odds_at_prediction='{"spreads": {"line": -1.5, "implied_home": 0.55}}')
    )

    assert result["reasoning_parseable"] is True
    assert result["reasoning_edge_arithmetic_ok"] is True
    assert result["snapshot_main_line"] == -1.5
    assert result["snapshot_selected_line_match"] is False
    assert result["entry_quote_reconstructible"] is False


def test_no_odds_policy_zero_edge_is_not_reported_as_arithmetic_failure():
    result = audit_odds_row(
        _row(
            reasoning="[AH-no-odds] side=Home line=-0.25 model=56.6% vs implied=50.0% edge=+0.0%"
        )
    )

    assert result["no_odds_policy"] is True
    assert result["reasoning_edge_arithmetic_ok"] is True


def test_audit_classifies_stale_persisted_derived_fields():
    result = audit_odds_row(
        _row(market_implied_prob=0.5056, value_bet_edge=0.0604)
    )

    assert result["derived_field_status"] == "edge_and_implied_stale"


def test_report_and_markdown_keep_missing_stored_fields_safe():
    report = build_report({"rows": [_row()]})

    assert report["counts"]["valid_predictions"] == 1
    markdown = render_markdown(report)
    assert "Derived-Field Mismatches" not in markdown
