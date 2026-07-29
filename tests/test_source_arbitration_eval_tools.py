from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.eval.source_arbitration_eval import ARBITRATION_MODES


def _records():
    rows = []
    for mode in ARBITRATION_MODES:
        rows.append(
            {
                "evaluation_group_id": "group-1",
                "match_id": 1,
                "mode": mode,
                "policy_version": "team_stats_source_policy_v2",
                "tier": "A",
                "source_provenance_json": {
                    "source_influenced": mode == "resolved_hybrid"
                },
                "probabilities_json": {
                    "home_win": 0.6,
                    "draw": 0.25,
                    "away_win": 0.15,
                    "under_2_5": 0.55,
                    "btts_yes": 0.4,
                },
                "lambda_home": 1.4,
                "lambda_away": 0.9,
                "excluded_from_metrics": False,
                "invariant_violations_json": [],
                "home_score": 1,
                "away_score": 0,
            }
        )
    return rows


def test_replay_tool_has_fixed_five_mode_contract(tmp_path):
    from backend.tools.replay_source_arbitration_ablation import run

    output_path = tmp_path / "ablation.json"
    report = run(
        records=_records(),
        bootstrap_samples=20,
        output_json=output_path,
    )

    assert report["tool"] == "replay_source_arbitration_ablation"
    assert report["modes"] == list(ARBITRATION_MODES)
    assert set(report["metrics_by_mode"]) == set(ARBITRATION_MODES)
    assert report["production_write"] is False
    assert report["llm_called"] is False
    assert json.loads(output_path.read_text())["tool"] == report["tool"]


def test_replay_db_read_defaults_to_active_policy(monkeypatch):
    from backend.core.prediction.source_arbitration import POLICY_VERSION
    from backend.tools import replay_source_arbitration_ablation as replay

    observed = {}

    def fake_load(_db, *, evaluation_group_id, policy_version):
        observed["evaluation_group_id"] = evaluation_group_id
        observed["policy_version"] = policy_version
        return _records()

    monkeypatch.setattr(replay, "load_records_from_db", fake_load)
    report = replay.run(db=object(), bootstrap_samples=20)

    assert observed == {
        "evaluation_group_id": None,
        "policy_version": POLICY_VERSION,
    }
    assert report["policy_version"] == POLICY_VERSION


def test_readiness_never_activates_production():
    from backend.tools.report_source_arbitration_readiness import run

    report = run(
        records=_records(),
        bootstrap_samples=20,
        runtime_mode="legacy",
    )

    assert report["ready_for_manual_approval"] is False
    assert report["ready_for_production"] is False
    assert report["automatic_promotion_allowed"] is False
    assert report["manual_approval_required"] is True
    assert report["current_runtime_mode"] == "legacy"
    assert report["production_write"] is False


def test_readiness_reports_validated_runtime_mode():
    from backend.tools.report_source_arbitration_readiness import run

    report = run(
        records=_records(),
        bootstrap_samples=20,
        runtime_mode="shadow",
    )

    assert report["current_runtime_mode"] == "shadow"
    assert report["ready_for_production"] is False


def test_readiness_preserves_empty_blockers_for_gate_pass():
    from backend.tools.report_source_arbitration_readiness import run

    report = run(
        ablation_report={
            "promotion_gate": {
                "eligible_for_manual_approval": True,
                "blockers": [],
            },
            "match_universe": {},
            "paired_comparisons_vs_legacy": {},
            "metrics_by_mode": {},
        }
    )

    assert report["ready_for_manual_approval"] is True
    assert report["blockers"] == []
    assert report["recommended_next_stage"] == (
        "MANUAL_APPROVAL_THEN_5_PERCENT_CANARY"
    )


def test_tools_have_no_prediction_or_database_write_path():
    from backend.tools import replay_source_arbitration_ablation as replay
    from backend.tools import report_source_arbitration_readiness as readiness

    for module in (replay, readiness):
        source = inspect.getsource(module)
        assert "db.add(" not in source
        assert "db.add_all(" not in source
        assert "db.commit(" not in source
        assert ".best_bet =" not in source
        assert "prediction_service" not in source
        assert "chat_completion(" not in source
