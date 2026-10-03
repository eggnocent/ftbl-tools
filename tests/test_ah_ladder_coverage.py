"""Cakupan ladder AH: quarter vs ±0.5 (1xBet tanpa ±0.5)."""
from backend.tools.audit_ah_ladder_coverage import build_report, summarise_ladder


def test_summarise_ladder_counts_quarters_and_zero_half_ball():
    s = summarise_ladder([-2.5, -1.0, 0.0, 1.0, 1.5, 2.5])
    assert s["n_lines"] == 6
    assert s["quarter_lines"] == 0
    assert s["half_ball_0p5_lines"] == 0
    assert s["whole_lines"] == 2  # -1.0, 1.0 (±2.5/±1.5 = half-ball)


def test_summarise_ladder_detects_quarter_ladder():
    s = summarise_ladder([-0.75, -0.25, 0.0, 0.25, 0.75, 1.25])
    assert s["quarter_lines"] == 5
    assert s["half_ball_0p5_lines"] == 0


def test_summarise_ladder_tolerates_none_and_duplicates():
    s = summarise_ladder([0.0, 0.0, None, 1.0])
    assert s["n_lines"] == 2
    assert s["whole_lines"] == 1


def test_build_report_aggregates_matches():
    rows = [
        (1, [-0.75, -0.25, 0.0, 0.25, 0.75]),          # quarter ladder
        (2, [-2.5, -1.0, 0.0, 1.0, 1.5, 2.5]),          # tanpa quarter
        (3, [-0.5, 0.5]),                               # punya ±0.5 (langka)
    ]

    report = build_report(rows)

    assert report["n_matches"] == 3
    assert report["with_quarter"] == 1
    assert report["without_quarter"] == 2
    assert report["with_0p5_line"] == 1
    assert report["avg_lines"] == round((5 + 6 + 2) / 3, 2)


def test_build_report_empty():
    report = build_report([])
    assert report["n_matches"] == 0
    assert report["avg_lines"] is None
