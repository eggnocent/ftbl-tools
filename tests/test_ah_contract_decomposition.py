from types import SimpleNamespace


def test_contract_variants_compare_target_shallower_deeper_and_mirrored_pick():
    from backend.tools.audit_ah_contract_decomposition import contract_variants

    assert contract_variants("Home", -0.25) == {
        "target": ("Home", -0.25),
        "same_side_shallower": ("Home", 0.0),
        "same_side_deeper": ("Home", -0.5),
        "opposite_side_same_line": ("Away", 0.25),
    }
    assert contract_variants("Away", 0.25)["same_side_deeper"] == ("Away", 0.5)


def test_decomposition_uses_exact_quarter_settlement_and_shared_fixture_set():
    from backend.tools.audit_ah_contract_decomposition import build_report

    rows = [
        {
            "match_id": 1, "kickoff": "2026-09-01T12:00:00",
            "target": ("Home", -0.25),
            "quotes": {
                "target": 2.0, "same_side_shallower": 1.8,
                "same_side_deeper": 2.2, "opposite_side_same_line": 2.1,
            },
            "score": (1, 1),
        },
        {
            "match_id": 2, "kickoff": "2026-09-02T12:00:00",
            "target": ("Home", -0.25),
            "quotes": {"target": 2.0, "same_side_shallower": 1.8},
            "score": (2, 0),
        },
    ]

    report = build_report(rows)

    assert report["coverage"]["eligible_target_rows"] == 2
    assert report["coverage"]["complete_paired_rows"] == 1
    assert report["paired"]["target"]["n"] == 1
    # Home -0.25 on a draw is half-loss: exact-odds profit is -0.5, not -1.
    assert report["paired"]["target"]["profit_units"] == -0.5
    assert report["paired"]["same_side_shallower"]["profit_units"] == 0.0
    # Pairwise contrast can include match 2 because both target and shallow
    # prices exist there, even though the other two alternatives do not.
    assert report["paired_comparisons"]["same_side_shallower"]["n"] == 2
    assert abs(report["paired_delta"]["same_side_shallower"]["mean_profit_delta"] - 0.15) < 1e-12


def test_quote_asof_loader_rejects_quotes_after_snapshot_and_stale_quotes():
    from datetime import datetime, timedelta

    from backend.tools.audit_ah_contract_decomposition import latest_pit_quote

    as_of = datetime(2026, 9, 1, 12, 0)
    rows = [
        SimpleNamespace(handicap_line=-0.25, home_odds=1.91, away_odds=1.99,
                         fetched_at=as_of - timedelta(minutes=2)),
        SimpleNamespace(handicap_line=-0.25, home_odds=2.5, away_odds=1.5,
                         fetched_at=as_of + timedelta(seconds=1)),
        SimpleNamespace(handicap_line=0.0, home_odds=1.8, away_odds=2.1,
                         fetched_at=as_of - timedelta(minutes=6)),
    ]

    assert latest_pit_quote(rows, "Home", -0.25, as_of) == 1.91
    assert latest_pit_quote(rows, "Home", 0.0, as_of) is None
