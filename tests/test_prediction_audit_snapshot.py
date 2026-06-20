from __future__ import annotations

from unittest.mock import MagicMock, patch


def _mock_db():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = object()
    return db


def test_prediction_snapshot_includes_audit_result():
    from backend.core.prediction.snapshot_builder import build_audit_snapshot

    payload = {
        "result": "WARN",
        "failures": [],
        "warnings": ["PLAYER_FEATURE_SHADOW_ONLY"],
        "ready_for_ui": True,
        "ready_for_prematch_analysis": True,
        "ready_for_prediction_data_layer": True,
        "ready_for_prediction_production": False,
        "details": {"player_governance": {}},
    }
    with patch("backend.services.graph_integrity_service.audit_match_graph", return_value=payload):
        snap = build_audit_snapshot(_mock_db(), 15796)

    assert snap["graph_audit_result"] == "WARN"
    assert snap["graph_audit_reason"] is None
    assert snap["failures"] == []
    assert snap["hard_failures"] == []
    assert snap["warnings"] == ["PLAYER_FEATURE_SHADOW_ONLY"]
    assert snap["ready_for_ui"] is True
    assert snap["ready_for_prematch_analysis"] is True
    assert snap["ready_for_prediction_data_layer"] is True
    assert snap["ready_for_prediction_production"] is False


def test_prediction_snapshot_copies_failures_and_warnings():
    from backend.core.prediction.snapshot_builder import build_audit_snapshot

    payload = {
        "result": "FAIL",
        "failures": ["STRICT_LINEUP_HOME_CANONICAL_MISMATCH"],
        "warnings": ["ODDS_1XBET_MISSING"],
        "ready_for_ui": False,
        "ready_for_prematch_analysis": False,
        "ready_for_prediction_data_layer": False,
        "ready_for_prediction_production": False,
        "details": {},
    }
    with patch("backend.services.graph_integrity_service.audit_match_graph", return_value=payload):
        snap = build_audit_snapshot(_mock_db(), 15796)

    assert snap["graph_audit_result"] == "FAIL"
    assert snap["graph_audit_reason"] is None
    assert snap["failures"] == ["STRICT_LINEUP_HOME_CANONICAL_MISMATCH"]
    assert snap["hard_failures"] == ["STRICT_LINEUP_HOME_CANONICAL_MISMATCH"]
    assert snap["warnings"] == ["ODDS_1XBET_MISSING"]


def test_prediction_snapshot_reason_tool_error_on_exception():
    from backend.core.prediction.snapshot_builder import build_audit_snapshot

    with patch(
        "backend.services.graph_integrity_service.audit_match_graph",
        side_effect=RuntimeError("audit exploded"),
    ):
        snap = build_audit_snapshot(_mock_db(), 15796)

    assert snap["graph_audit_result"] == "UNAVAILABLE"
    assert snap["graph_audit_reason"] == "tool_error"
    assert "audit exploded" in snap["error"]
