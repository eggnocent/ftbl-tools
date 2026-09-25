"""Acceptance-gate coverage for the read-only domestic DC guard validator."""

from types import SimpleNamespace


def test_dc_guard_validator_refuses_activation_with_insufficient_shadow_rows():
    from backend.tools.validate_dc_league_guard import evaluate_guard_rows

    report = evaluate_guard_rows(
        [
            {
                "legacy_lambda": {"home": 3.5, "away": 1.0},
                "guarded_lambda": {"home": 2.2, "away": 1.0},
                "actual_total": 2,
            }
        ]
    )

    assert report["activation_ready"] is False
    assert "MIN_TOTAL_ROWS" in report["failed_gates"]
    assert "MIN_EXTREME_ROWS" in report["failed_gates"]


def test_dc_guard_validator_accepts_material_extreme_bias_reduction():
    from backend.tools.validate_dc_league_guard import evaluate_guard_rows

    report = evaluate_guard_rows(
        [
            {
                "legacy_lambda": {"home": 3.5, "away": 1.0},
                "guarded_lambda": {"home": 1.2, "away": 0.8},
                "actual_total": 2,
            }
            for _ in range(500)
        ]
    )

    assert report["activation_ready"] is True
    assert report["failed_gates"] == []


def test_dc_guard_validator_reports_quality_and_deduplicates_matches():
    from backend.tools.validate_dc_league_guard import evaluate_guard_rows

    rows = [
        {
            "match_id": 10,
            "league": "league-a",
            "eligible": True,
            "legacy_lambda": {"home": 1.4, "away": 1.1},
            "guarded_lambda": {"home": 1.3, "away": 1.0},
            "actual_total": 1,
        },
        {
            "match_id": 10,
            "league": "league-a",
            "eligible": True,
            "legacy_lambda": {"home": 1.4, "away": 1.1},
            "guarded_lambda": {"home": 1.3, "away": 1.0},
            "actual_total": 1,
        },
        {
            "match_id": 11,
            "league": "league-b",
            "eligible": False,
            "legacy_lambda": {"home": 1.4, "away": 1.1},
            "guarded_lambda": {"home": 1.3, "away": 1.0},
            "actual_total": 1,
        },
        {
            "match_id": 12,
            "league": "league-a",
            "eligible": True,
            "legacy_lambda": {"home": 1.4, "away": 1.1},
            "guarded_lambda": {"home": 1.3, "away": 1.0},
            "actual_total": "not-a-score",
        },
    ]

    report = evaluate_guard_rows(rows)

    assert report["n"] == 1
    assert report["data_quality"] == {
        "input_rows": 4,
        "evaluated_rows": 1,
        "invalid_rows": 1,
        "duplicate_rows": 1,
        "ineligible_rows": 1,
        "missing_match_id_rows": 0,
        "missing_league_rows": 0,
        "missing_match_date_rows": 1,
        "date_start": None,
        "date_end": None,
        "mode_counts": {"unknown": 1},
        "coverage": 0.25,
    }
    assert report["cohort_by_league"] == {"league-a": {"n": 1}}


def test_dc_guard_validator_exposes_paired_metric_intervals():
    from backend.tools.validate_dc_league_guard import evaluate_guard_rows

    rows = [
        {
            "match_id": index,
            "league": "league-a",
            "eligible": True,
            "legacy_lambda": {"home": 1.0, "away": 1.0},
            "guarded_lambda": {"home": 0.8, "away": 0.8},
            "actual_total": 0 if index % 2 == 0 else 4,
        }
        for index in range(40)
    ]

    report = evaluate_guard_rows(rows)

    assert set(report["paired_deltas"]) == {"brier", "logloss"}
    for interval in report["paired_deltas"].values():
        assert set(interval) == {"estimate", "ci95_low", "ci95_high", "n"}
        assert interval["n"] == 40


def test_dc_guard_validator_writes_nested_report_path(tmp_path, monkeypatch):
    from backend.tools import validate_dc_league_guard

    report_path = tmp_path / "reports" / "dc_guard.json"
    monkeypatch.setattr(
        "sys.argv",
        ["validate_dc_league_guard", "--output-json", str(report_path)],
    )

    assert validate_dc_league_guard.main() == 0
    assert report_path.exists()


def test_historical_replay_builds_paired_guard_row_from_pit_dc_trace():
    from backend.tools.validate_dc_league_guard import build_historical_guard_row

    candidate = build_historical_guard_row(
        match_id=42,
        league="league-a",
        match_date="2026-01-20T12:00:00",
        actual_total=2,
        pit_result={
            "available": True,
            "pit_safe": True,
            "trace": [
                {
                    "name": "dc_ratings_blend",
                    "dc_w": 0.5,
                    "dc_lambda_home": 3.0,
                    "dc_lambda_away": 0.2,
                    "home_before": 1.5,
                    "home_after": 2.25,
                    "away_before": 1.0,
                    "away_after": 0.6,
                }
            ],
        },
        dc_meta={"apps": {"Home": 12, "Away": 12}},
        home_team="Home",
        away_team="Away",
    )

    assert candidate == {
        "match_id": 42,
        "league": "league-a",
        "match_date": "2026-01-20T12:00:00",
        "eligible": True,
        "mode": "historical_replay",
        "legacy_lambda": {"home": 2.25, "away": 0.6},
        # ratio cap 1.5 (audit 2026-09-25): dc_home 3.0/1.5 clamp ke 1.5 → 2.25,
        # blend 0.5 → 1.875 (dulu 2.25 saat cap 2.0).
        "guarded_lambda": {"home": 1.875, "away": 0.75},
        "actual_total": 2,
        "diagnostics": {
            "applied": True,
            "reason": "OK",
            "apps_min": 12,
            "weight_configured": 0.5,
            "weight_effective": 0.5,
            "ratio_clamped": True,
            "total_capped": False,
        },
    }


def test_historical_replay_cannot_authorize_production_without_forward_confirmation():
    from backend.tools.validate_dc_league_guard import evaluate_historical_guard_rows

    rows = [
        {
            "legacy_lambda": {"home": 3.5, "away": 1.0},
            "guarded_lambda": {"home": 1.2, "away": 0.8},
            "actual_total": 2,
        }
        for _ in range(500)
    ]

    report = evaluate_historical_guard_rows(rows, {"matches_scanned": 500})

    assert report["metric_gates_passed"] is True
    assert report["activation_ready"] is False
    assert "FORWARD_CONFIRMATION_REQUIRED" in report["failed_gates"]
    assert report["source"] == "historical_replay"
    assert report["replay_summary"] == {"matches_scanned": 500}


def test_historical_replay_reads_snapshot_cohort_without_database_writes():
    from backend.tools.validate_dc_league_guard import replay_historical_guard_rows

    match = SimpleNamespace(
        id=42,
        league="league-a",
        match_date=SimpleNamespace(isoformat=lambda: "2026-01-20T12:00:00"),
        home_team="Home",
        away_team="Away",
        home_score=1,
        away_score=1,
    )
    prediction = SimpleNamespace(
        feature_snapshot='{"lambda_trace_v1":{"legacy":{"has_legacy":true}}}'
    )

    rows, summary = replay_historical_guard_rows(
        db=object(),
        records=[(prediction, match)],
        pit_lambda_fn=lambda *_args, **_kwargs: {
            "available": True,
            "pit_safe": True,
            "trace": [
                {
                    "name": "dc_ratings_blend",
                    "dc_w": 0.5,
                    "dc_lambda_home": 3.0,
                    "dc_lambda_away": 0.2,
                    "home_before": 1.5,
                    "home_after": 2.25,
                    "away_before": 1.0,
                    "away_after": 0.6,
                }
            ],
        },
        dc_lambda_fn=lambda *_args, **_kwargs: (
            3.0,
            0.2,
            {"apps": {"Home": 12, "Away": 12}},
        ),
    )

    assert len(rows) == 1
    assert summary == {
        "matches_scanned": 1,
        "eligible_rows": 1,
        "skipped_rows": 0,
        "skipped_reasons": {},
        "production_write": False,
    }


def test_validator_run_routes_historical_replay_as_preliminary_only():
    from backend.tools.validate_dc_league_guard import run

    report = run(
        db=object(),
        source="historical-replay",
        historical_records=[],
    )

    assert report["source"] == "historical_replay"
    assert report["historical_preliminary"] is True
    assert report["forward_confirmation_required"] is True
    assert report["replay_summary"]["matches_scanned"] == 0
