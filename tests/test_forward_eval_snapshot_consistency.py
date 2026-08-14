from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest


def test_forward_eval_uses_final_ensemble_lambda_for_both_snapshots(monkeypatch):
    import backend.models.database as models
    from backend.core.eval import forward_eval
    from backend.core.shadow import provider_config

    captured = []

    class Snapshot:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class Db:
        def add(self, row):
            captured.append(row)

        def commit(self):
            pass

    monkeypatch.setattr(models, "ForwardEvalSnapshot", Snapshot)
    monkeypatch.setattr(forward_eval, "load_ws_canonical_for_league", lambda *_: [])
    monkeypatch.setattr(provider_config, "WHOSCORED_CANDIDATE_SHADOW_ENABLED", True)
    match = SimpleNamespace(
        id=9001,
        league="Allsvenskan",
        season="2026",
        home_team="Home",
        away_team="Away",
        match_date=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    result = {
        "poisson_probs": {
            "lambda_home": 1.428,
            "lambda_away": 2.348,
            "p1x2": {"home": 22.6, "draw": 20.0, "away": 57.4},
            "p_btts": {"yes": 68.9},
            "ou_table": {"2.5": 74.6},
        },
    }

    forward_eval.run_forward_eval_snapshot(
        match=match,
        home_stats={"adj_lambda": 0.996},
        away_stats={"adj_lambda": 2.869},
        result=result,
        market_odds=None,
        db=Db(),
    )

    production, candidate = captured
    assert (production.lambda_home, production.lambda_away) == (1.428, 2.348)
    assert (candidate.lambda_home, candidate.lambda_away) == (1.428, 2.348)
    assert production.prob_home == 0.226
    assert "final_ensemble_lambda_v2" in production.guard_debug
    assert "pre_ensemble_lambda_home" in production.guard_debug


def test_forward_eval_prefers_frozen_final_btts_probability(monkeypatch):
    """BTTS policies must not be evaluated as their pre-policy ensemble input."""
    import backend.models.database as models
    from backend.core.eval import forward_eval
    from backend.core.shadow import provider_config

    captured = []

    class Snapshot:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class Db:
        def add(self, row):
            captured.append(row)

        def commit(self):
            pass

    monkeypatch.setattr(models, "ForwardEvalSnapshot", Snapshot)
    monkeypatch.setattr(forward_eval, "load_ws_canonical_for_league", lambda *_: [])
    monkeypatch.setattr(provider_config, "WHOSCORED_CANDIDATE_SHADOW_ENABLED", True)
    match = SimpleNamespace(
        id=9002, league="Allsvenskan", season="2026", home_team="Home",
        away_team="Away", match_date=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    result = {
        "poisson_probs": {
            "lambda_home": 1.4, "lambda_away": 1.1,
            "p1x2": {"home": 42.0, "draw": 27.0, "away": 31.0},
            "p_btts": {"yes": 60.0, "no": 40.0},
            "p_btts_production": {"yes": 52.0, "no": 48.0},
            "ou_table": {"2.5": 53.0},
        },
    }

    forward_eval.run_forward_eval_snapshot(
        match=match, home_stats={}, away_stats={}, result=result, market_odds=None, db=Db(),
    )

    assert captured[0].prob_btts_yes == pytest.approx(0.52)


def test_legacy_lambda_probability_mismatch_is_detected():
    from backend.tools.invalidate_forward_eval_lambda_mismatch import probability_lambda_mismatch

    # λ from the pre-DC stage, probabilities from the post-DC ensemble.
    legacy = SimpleNamespace(
        lambda_home=0.996,
        lambda_away=2.869,
        prob_home=0.226,
        prob_draw=0.200,
        prob_away=0.574,
    )

    mismatch = probability_lambda_mismatch(legacy)

    assert mismatch is not None
    assert mismatch["max_delta"] > 0.1


def test_coherent_lambda_probability_snapshot_is_not_invalidated():
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.tools.invalidate_forward_eval_lambda_mismatch import probability_lambda_mismatch

    p1x2 = _compute_ensemble_markets(1.428, 2.348)["p1x2"]
    snapshot = SimpleNamespace(
        lambda_home=1.428,
        lambda_away=2.348,
        prob_home=p1x2["home"] / 100.0,
        prob_draw=p1x2["draw"] / 100.0,
        prob_away=p1x2["away"] / 100.0,
    )

    assert probability_lambda_mismatch(snapshot) is None


def test_provider_neutral_arbitration_suppresses_legacy_whoscored_shadow():
    from backend.core.eval.forward_eval import should_capture_legacy_whoscored_snapshot

    assert should_capture_legacy_whoscored_snapshot(
        SimpleNamespace(configured_mode="shadow")
    ) is False
    assert should_capture_legacy_whoscored_snapshot(
        SimpleNamespace(configured_mode="full")
    ) is False
    assert should_capture_legacy_whoscored_snapshot(
        SimpleNamespace(configured_mode="legacy")
    ) is True
    assert should_capture_legacy_whoscored_snapshot(None) is True
