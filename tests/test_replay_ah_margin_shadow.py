from datetime import datetime, timedelta


def _row(*, fetched_at, cutoff_at, actual_home=2, actual_away=0):
    return {
        "match_id": 1,
        "kickoff_at": "2026-08-08T12:00:00",
        "cutoff_at": cutoff_at,
        "lambda_home": 1.8,
        "lambda_away": 0.7,
        "variance_context": {},
        "odds_summary": {
            "fetched_at": fetched_at,
            "spreads_lines": [
                {"line": -0.5, "home": 1.95, "away": 1.85, "implied_home": 0.51, "implied_away": 0.49}
            ],
        },
        "actual_home_score": actual_home,
        "actual_away_score": actual_away,
    }


def test_pit_replay_evaluates_valid_snapshot_and_rejects_post_kickoff_data():
    from backend.tools.replay_ah_margin_shadow import evaluate_rows

    valid = _row(fetched_at="2026-08-08T10:00:00", cutoff_at="2026-08-08T11:00:00")
    invalid = _row(fetched_at="2026-08-08T12:01:00", cutoff_at="2026-08-08T11:00:00")
    report = evaluate_rows([valid, invalid])

    assert report["counts"]["processed"] == 1
    assert report["counts"]["skipped"] == 1
    assert report["rows"][0]["selector"]["production_write"] is False
    assert report["rows"][0]["actual_score"] == "2-0"
    assert report["skipped_rows"][0]["reason"] == "ODDS_AFTER_CUTOFF_OR_KICKOFF"


def test_pit_replay_requires_pre_kickoff_cutoff():
    from backend.tools.replay_ah_margin_shadow import evaluate_rows

    row = _row(fetched_at="2026-08-08T10:00:00", cutoff_at="2026-08-08T13:00:00")
    report = evaluate_rows([row])

    assert report["counts"] == {"input": 1, "processed": 0, "skipped": 1}
    assert report["skipped_rows"][0]["reason"] == "CUTOFF_NOT_PRE_KICKOFF"
