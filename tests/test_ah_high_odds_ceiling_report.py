"""Evaluasi kohort gate odds-tinggi AH."""
from types import SimpleNamespace


def _row(odds, result, profit, status="VALID", settle="SETTLED", decision="BET", clv=None):
    return SimpleNamespace(
        entry_status=status, settlement_status=settle, entry_odds=odds,
        profit_units=profit, settlement_result=result, clv=clv,
        entry_debug_json={"decision_status": decision},
    )


def test_report_splits_cohorts_by_ceiling():
    from backend.tools.evaluate_ah_high_odds_ceiling import build_report

    rows = [
        _row(1.5, "win", 0.5),
        _row(1.9, "loss", -1.0),
        _row(2.0, "loss", -1.0),      # >= ceiling → excluded
        _row(4.0, "win", 3.0),        # excluded
        _row(1.8, "half_loss", -0.5),
    ]

    report = build_report(rows, 2.0)

    assert report["all"]["n"] == 5
    assert report["surviving"]["n"] == 3
    assert report["excluded"]["n"] == 2
    assert report["excluded"]["profit_units"] == 2.0
    assert report["surviving"]["roi"] == round(-1.0 / 3, 4)


def test_report_excludes_non_executable_and_no_bet():
    from backend.tools.evaluate_ah_high_odds_ceiling import build_report

    rows = [
        _row(3.0, "win", 2.0, decision="NO_BET"),
        _row(None, "loss", None),
        _row(3.0, "win", 2.0, status="MISSING_EXACT_QUOTE"),
        _row(3.0, "win", 2.0),
    ]

    report = build_report(rows, 2.0)

    assert report["all"]["n"] == 1
    assert report["excluded"]["n"] == 1
    assert report["surviving"]["n"] == 0
    assert report["surviving"]["roi"] is None


def test_effective_rate_uses_stake_weighting():
    from backend.tools.evaluate_ah_high_odds_ceiling import build_report

    report = build_report([_row(1.5, "win", 0.5), _row(1.5, "half_loss", -0.5)], 2.0)

    assert report["surviving"]["effective_rate"] == round(1.0 / 1.5, 4)
