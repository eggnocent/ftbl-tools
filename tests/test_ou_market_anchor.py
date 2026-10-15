"""Anchor pasar untuk O/U (`OU_MARKET_ANCHOR_LAMBDA`).

λ=1.0 (default) = perilaku lama, anchor mati. λ<1 menarik probabilitas model ke
implied pasar — p' = λ·p + (1−λ)·implied — sehingga edge' = λ·edge dan ambang floor
efektif naik menjadi floor/λ (λ=0.33 → 1.5/0.33 ≈ 4.55%).

Dua keputusan desain yang diuji di sini, keduanya sengaja TIDAK seperti yang mungkin
diharapkan:

1. Anjlok di bawah 50% **tidak** dibalik arahnya. Membalik arah berarti mengubah
   pick (sisi, garis, dan ROI-nya), bukan sekadar mengecilkan edge — dan itu di luar
   apa yang diukur. Kasus itu di-GATE, sehingga invarian "arah terbit tak melawan
   probabilitasnya" tetap utuh (lihat juga
   tests/test_ou_direction_probability_invariant.py).
2. Anchor **tidak** diterapkan tanpa kuotasi riil: menarik probabilitas ke implied
   konstanta league-avg tidak bermakna.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import backend.services.market_service as ms
from backend.core.math.ensemble import _compute_ensemble_markets

LAMBDA_OFF = 1.0
LAMBDA_ON = 0.33


def _odds(implied_over):
    over = round(1.0 / implied_over, 3)
    under = round(1.0 / (1.0 - implied_over), 3)
    row = {"line": 2.5, "over": over, "under": under,
           "implied_over": implied_over, "implied_under": 1.0 - implied_over}
    return {"totals": row, "totals_lines": [row]}


def _select(implied_over=None, *, lam_home=1.8, lam_away=1.5):
    """Pilih O/U produksi. `implied_over=None` = tanpa odds (analysis-only)."""
    return ms._python_select_markets(
        _compute_ensemble_markets(lam_home, lam_away),
        _odds(implied_over) if implied_over is not None else None,
        [], "", "Home", "Away", match_league="Danish Superliga",
    )["over_under"]


def _trace(ou, rule):
    return [e for e in (ou.get("rule_trace") or []) if e.get("rule") == rule]


# ── helper murni ─────────────────────────────────────────────────────────────

def test_anchor_blends_model_toward_market(monkeypatch):
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    trace = []
    pct, below_half = ms._anchor_ou_probability(60.0, 54.0, trace)
    assert pct == pytest.approx(LAMBDA_ON * 60.0 + (1 - LAMBDA_ON) * 54.0, abs=0.05)
    assert below_half is False
    assert trace == [{
        "rule": "market_anchor", "lambda": LAMBDA_ON,
        "model_pct": 60.0, "implied_pct": 54.0,
        "anchored_pct": pct, "below_half": False,
    }]


def test_anchor_flags_when_it_pulls_the_reported_probability_below_half(monkeypatch):
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    pct, below_half = ms._anchor_ou_probability(52.0, 45.0, [])
    assert pct == pytest.approx(LAMBDA_ON * 52.0 + (1 - LAMBDA_ON) * 45.0, abs=0.05)
    assert pct < 50.0
    assert below_half is True


def test_anchor_is_identity_at_lambda_one(monkeypatch):
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_OFF)
    pct, below_half = ms._anchor_ou_probability(60.0, 54.0, [])
    assert pct == pytest.approx(60.0)
    assert below_half is False


# ── integrasi seleksi produksi ───────────────────────────────────────────────

def test_anchor_raises_the_effective_floor_until_the_pick_is_gated(monkeypatch):
    # Floor dipatok 1.5% (nilai yang dimaksud test ini). `.env` produksi menyetel
    # OU_EDGE_FLOOR=-999 (floor dimatikan), sehingga `assert on["edge"] < floor` di
    # bawah mengukur .env, bukan efek anchor terhadap floor.
    monkeypatch.setattr(ms, "_OU_EDGE_FLOOR_CFG", 1.5)
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_OFF)
    probe = _select(0.50)
    assert probe["prediction"] == "Over"
    raw_pct = probe["model_pct"]

    # implied dipilih agar edge MENTAH persis +3.0pp: lolos floor 1.5% saat λ=1.0,
    # tapi di bawah floor/λ ≈ 4.55% saat λ=0.33.
    implied_over = (raw_pct - 3.0) / 100.0
    base = _select(implied_over)
    assert base["edge"] == pytest.approx(3.0, abs=0.1)
    assert base["gated"] is False

    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    on = _select(implied_over)
    assert on["model_pct"] == pytest.approx(
        LAMBDA_ON * raw_pct + (1 - LAMBDA_ON) * implied_over * 100.0, abs=0.1)
    assert on["edge"] == pytest.approx(LAMBDA_ON * base["edge"], abs=0.1)
    assert on["edge"] < ms._OU_EDGE_FLOOR_CFG
    assert on["gated"] is True
    assert "OU-EdgeFloor" in on["gate_reason"]
    assert len(_trace(on, "market_anchor")) == 1


def test_anchor_gates_instead_of_flipping_when_it_pulls_below_half(monkeypatch):
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_OFF)
    probe = _select(0.50, lam_home=1.5, lam_away=1.2)
    assert probe["prediction"] == "Over"
    raw_pct = probe["model_pct"]

    implied_over = (raw_pct - 7.0) / 100.0  # edge mentah +7.0pp → lolos floor/λ
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    on = _select(implied_over, lam_home=1.5, lam_away=1.2)

    assert on["model_pct"] < 50.0
    assert on["edge"] >= ms._OU_EDGE_FLOOR_CFG   # ...lolos floor...
    assert on["prediction"] == "Over"            # ...tapi arah TIDAK dibalik
    assert on["gated"] is True
    assert "OU-MarketAnchor" in on["gate_reason"]
    assert _trace(on, "direction_probability_consistency") == []


def test_anchor_is_not_applied_without_real_odds(monkeypatch):
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_OFF)
    base = _select(None)
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    on = _select(None)
    assert on["model_pct"] == base["model_pct"]
    assert _trace(on, "market_anchor") == []


def test_emitted_pick_never_reports_a_probability_below_half(monkeypatch):
    """Invarian yang dijaga gate: pick yang lolos tak pernah <50%."""
    monkeypatch.setattr(ms, "_OU_MARKET_ANCHOR_LAMBDA_CFG", LAMBDA_ON)
    for implied_over, lam_home, lam_away in (
        (0.50, 1.8, 1.5),
        (0.611, 1.8, 1.5),
        (0.436, 1.5, 1.2),
        (0.30, 1.2, 1.1),
    ):
        ou = _select(implied_over, lam_home=lam_home, lam_away=lam_away)
        if not ou["gated"]:
            assert ou["model_pct"] >= 50.0, (
                implied_over, lam_home, lam_away, ou["prediction"], ou["model_pct"])
