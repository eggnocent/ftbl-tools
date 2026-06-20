"""
Tests for data_usage_audit.generate_data_usage_report.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def report_fn():
    from backend.core.prediction.data_usage_audit import generate_data_usage_report
    return generate_data_usage_report


def _make_mock_db(match=None):
    db = MagicMock()
    mock_query = MagicMock()
    mock_filter = MagicMock()
    mock_filter.first.return_value = match
    mock_filter.count.return_value = 0
    mock_filter.all.return_value = []
    mock_filter.filter.return_value = mock_filter
    mock_filter.order_by.return_value = mock_filter
    mock_filter.limit.return_value = mock_filter
    mock_filter.in_.return_value = mock_filter
    mock_query.filter.return_value = mock_filter
    db.query.return_value = mock_query
    return db


# ── Test 1: sources list present ─────────────────────────────────────────────
def test_data_usage_report_has_sources_list(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    assert "sources" in report
    assert isinstance(report["sources"], list)
    assert len(report["sources"]) > 0


# ── Test 2: summary present ───────────────────────────────────────────────────
def test_data_usage_report_has_summary(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    assert "summary" in report
    summary = report["summary"]
    assert "total_sources" in summary
    assert "sources_used_by_prediction" in summary
    assert "sources_shadow_only" in summary
    assert "sources_not_used" in summary


# ── Test 3: whoscored team stats used by legacy prediction ───────────────────
def test_whoscored_used_by_legacy_prediction(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    sources = {s["source"]: s for s in report["sources"]}
    assert "whoscored_team_statistics" in sources
    assert sources["whoscored_team_statistics"]["used_by_legacy_prediction"] is True
    assert sources["whoscored_team_statistics"]["used_by_lambda"] is True


# ── Test 4: llm_signal marked shadow or used by prediction ───────────────────
def test_llm_signal_marked_shadow_or_ui_only(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    sources = {s["source"]: s for s in report["sources"]}
    assert "llm_signal" in sources
    llm = sources["llm_signal"]
    # LLM is used by prediction (Framework B) but it's a runtime signal, not DB snapshot
    assert "used_by_legacy_prediction" in llm
    assert "risk_flags" in llm


# ── Test 5: player_stats_season_profile shadow-only flagged ──────────────────
def test_player_stats_shadow_only_flagged(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    sources = {s["source"]: s for s in report["sources"]}
    assert "player_stats_season_profile" in sources
    ps = sources["player_stats_season_profile"]
    assert ps["used_by_legacy_prediction"] is False
    assert any("shadow" in f for f in ps["risk_flags"])


# ── Test 6: graph_audit_snapshot in report ───────────────────────────────────
def test_graph_audit_in_report(report_fn):
    db = _make_mock_db()
    report = report_fn(db, 15796)
    sources = {s["source"]: s for s in report["sources"]}
    assert "graph_audit_snapshot" in sources
    audit = sources["graph_audit_snapshot"]
    assert "used_by_snapshot" in audit
    assert audit["used_by_snapshot"] is True


# ── Test 7: real DB report for match 15796 ───────────────────────────────────
@pytest.mark.integration
def test_real_db_report_15796():
    try:
        from backend.models.database import SessionLocal
        from backend.core.prediction.data_usage_audit import generate_data_usage_report
    except ImportError:
        pytest.skip("backend not importable")

    db = SessionLocal()
    try:
        report = generate_data_usage_report(db, 15796)
    finally:
        db.close()

    assert "sources" in report
    assert "summary" in report
    assert report["summary"]["total_sources"] > 10

    # At minimum, ESPN IDs should be available for known matches
    sources = {s["source"]: s for s in report["sources"]}
    assert "espn_provider_ids" in sources
    assert "onexbet_odds" in sources
    assert "whoscored_team_statistics" in sources
