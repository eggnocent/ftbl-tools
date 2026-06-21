"""Tests for edge_calculation.py (Phase 20.5)."""
from __future__ import annotations

import json
import pytest

from backend.core.prediction.edge_calculation import calculate_market_edge, DEFAULT_REQUIRED_EDGE


# ── 1. Edge formula consistent ────────────────────────────────────────────────

def test_edge_formula():
    out = calculate_market_edge(0.604, 0.4879, 0.05)
    assert out["edge"] == pytest.approx(0.1161, abs=1e-4)


# ── 2. required_prob_to_pass correct ──────────────────────────────────────────

def test_required_prob_to_pass():
    out = calculate_market_edge(0.604, 0.4879, 0.05)
    assert out["required_prob_to_pass"] == pytest.approx(0.5379, abs=1e-4)
    assert out["passes_threshold"] is True


def test_fail_when_below_threshold():
    out = calculate_market_edge(0.521, 0.4879, 0.05)
    # 0.521 < 0.4879+0.05=0.5379 → fails
    assert out["passes_threshold"] is False
    assert out["edge"] == pytest.approx(0.0331, abs=1e-4)


# ── 3. Output JSON serializable ───────────────────────────────────────────────

def test_json_serializable():
    out = calculate_market_edge(0.6, 0.5)
    assert json.loads(json.dumps(out))["edge"] == pytest.approx(0.1, abs=1e-9)


# ── None inputs → not available, no fabrication ───────────────────────────────

def test_none_inputs():
    out = calculate_market_edge(None, 0.5)
    assert out["available"] is False
    assert out["edge"] is None


def test_default_required_edge():
    out = calculate_market_edge(0.6, 0.5)
    assert out["required_edge"] == DEFAULT_REQUIRED_EDGE
