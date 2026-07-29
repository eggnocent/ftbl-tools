"""
Phase 4.5 — Parity tests: lambda_computer.py vs materialized production pipeline output.

The materialized snapshot is the ground truth (real enriched stats + real DC-NT ratings).
lambda_computer must reproduce the same final λ within tolerance 1e-3 (rounding in both paths).

PERINGATAN SIFAT TEST INI: `test_parity_vs_reference_via_materialize` menghitung λ
LIVE dari DB produksi, jadi ia ikut gagal saat DATA berubah (skuad/stats/rating DC-NT
baru), bukan hanya saat KODE regresi. Nilai REFERENCE karena itu wajib diregenerasi
secara SADAR — dan mismatch harus dibaca sebagai "pipeline ATAU data bergeser,
selidiki yang mana", bukan otomatis bug. Parity murni antar-jalur-kode (bebas data)
sudah dijaga `test_parity_lambda_computer_vs_materialize_per_step` di bawah; itu
yang menangkap regresi `lambda_computer` sesungguhnya.

REFERENCE regenerasi KEDUA 2026-07-29 — sebab DATA, bukan kode: tool
`refresh_stale_results` memasukkan 74 hasil laga NT yang selama ini hilang (68 FIFA
Friendlies + 4 UEFA WC Qualifiers + 2 Nations League), dan itu memberi makan
`dc_ratings_nt` → λ keempat fixture NT ini bergeser. Ini justru perilaku test yang
DIINGINKAN: ia menangkap bahwa dasar datanya berubah. Nilai lama (regenerasi pertama
hari yang sama): 2.810/0.752, 0.706/1.656, 1.602/0.791, 1.754/1.200.

REFERENCE aktif (run materialize_shadow_prediction_snapshot):
  15796 Brazil vs Haiti:        lam_h=2.667  lam_a=0.740   (skor riil 3-0)
  15789 Uzbekistan vs Colombia: lam_h=0.722  lam_a=1.556   (skor riil 1-3)
  15786 Portugal vs Congo DR:   lam_h=1.572  lam_a=0.766   (skor riil 1-1)
  15787 England vs Croatia:     lam_h=1.766  lam_a=1.202   (skor riil 4-2)

Nilai lama (beku 2026-06-20) sudah merah sejak sebelum 2026-07-29 — terverifikasi
gagal juga di commit sebelumnya, jadi driftnya menumpuk dari dua sumber: perubahan
data NT, plus fix zero-sentinel xG 2026-07-29 yang memang menyentuh baris NT (empat
fixture ini semuanya NT). Keempat nilai baru sudah di-sanity-check searah hasil riil.

If production snapshot is regenerated and values change, update the REFERENCE dict EXPLICITLY here
(not silently — diff must be visible in PR).
"""
from __future__ import annotations

import json
import os
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Tolerance for float comparison (rounding in both pipeline paths)
_LAMBDA_TOL = 1e-3

# Ground-truth reference from materialized pipeline (regenerasi 2026-07-29)
# Update EXPLICITLY when regenerating — changes here must be intentional
REFERENCE = {
    15796: {"lam_h": 2.667, "lam_a": 0.740, "fixture": "Brazil vs Haiti"},
    15789: {"lam_h": 0.722, "lam_a": 1.556, "fixture": "Uzbekistan vs Colombia"},
    15786: {"lam_h": 1.572, "lam_a": 0.766, "fixture": "Portugal vs Congo DR"},
    15787: {"lam_h": 1.766, "lam_a": 1.202, "fixture": "England vs Croatia"},
}


# ── Integration helpers ────────────────────────────────────────────────────────

def _load_snapshot(match_id: int) -> dict | None:
    """Try to load per-match materialized snapshot from file, return None if absent."""
    path = Path("/tmp/shadow_prediction_snapshots.json")
    if not path.exists():
        return None
    with open(path) as f:
        data = json.load(f)
    for r in data.get("results", []):
        if r.get("match_id") == match_id:
            return r
    return None


# ── 1. Trace structure test ────────────────────────────────────────────────────

def test_lambda_trace_structure():
    """include_trace=True must return structured per-step dict with required keys."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"adj_lambda": 1.5, "xg_per_match": 1.5, "avg_goals_for": 1.5}
    away_stats = {"adj_lambda": 0.9, "xg_per_match": 0.9, "avg_goals_for": 0.9}
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "Premier League",
                                       include_trace=True)
    trace = meta["trace"]
    assert "raw_lambda" in trace
    assert "cup_dampen" in trace
    assert "nt_shrinkage" in trace
    assert "offeff_correction" in trace
    assert "l5_momentum" in trace
    assert "l5_defensive_momentum" in trace
    assert "dc_blend" in trace
    assert "final_lambda" in trace
    assert trace["raw_lambda"]["home"] > 0
    assert trace["final_lambda"]["home"] > 0


def test_lambda_trace_raw_lambda_fields():
    """raw_lambda must equal the Step-1 selection values."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"xg_per_match": 1.8}
    away_stats = {"xg_per_match": 1.1}
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "Premier League",
                                       include_trace=True)
    trace = meta["trace"]
    assert trace["raw_lambda"]["home"] == pytest.approx(1.8, abs=_LAMBDA_TOL)
    assert trace["raw_lambda"]["away"] == pytest.approx(1.1, abs=_LAMBDA_TOL)


def test_lambda_trace_dc_blend_applied_when_present():
    """dc_blend.applied must be True; step math must be (1-w)*before + w*dc_lambda."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"adj_lambda": 1.5, "dc_lambda": 1.8, "dc_blend_w": 0.5}
    away_stats = {"adj_lambda": 0.9, "dc_lambda": 0.7, "dc_blend_w": 0.5}
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "FIFA World Cup",
                                       include_trace=True)
    trace = meta["trace"]
    assert trace["dc_blend"]["applied"] is True
    # DC step math: home_after = (1-0.5)*home_before + 0.5*dc_lambda_home
    dc = trace["dc_blend"]
    expected_after_h = round((1 - 0.5) * dc["home_before"] + 0.5 * 1.8, 3)
    assert dc["home_after"] == pytest.approx(expected_after_h, abs=_LAMBDA_TOL)
    # final lambda must equal dc_blend.home_after (dc is last step)
    assert trace["final_lambda"]["home"] == pytest.approx(dc["home_after"], abs=_LAMBDA_TOL)


def test_lambda_trace_no_trace_by_default():
    """include_trace=False (default) must not include trace in meta."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"adj_lambda": 1.5}
    away_stats = {"adj_lambda": 0.9}
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "Premier League")
    assert "trace" not in meta


def test_lambda_trace_nt_shrinkage_applied():
    """NT shrinkage must be captured in trace when match is NT."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"xg_per_match": 2.0}
    away_stats = {"xg_per_match": 0.6}
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "FIFA World Cup",
                                       include_trace=True)
    trace = meta["trace"]
    assert trace["nt_shrinkage"]["applied"] is True
    # After shrinkage toward 1.35 at 18%: 2.0*0.82 + 1.35*0.18 ≈ 1.883
    assert trace["final_lambda"]["home"] != pytest.approx(2.0, abs=_LAMBDA_TOL)


# ── 2. Parity: lambda_computer vs REFERENCE (integration) ─────────────────────

@pytest.mark.integration
@pytest.mark.parametrize("match_id", [15796, 15789, 15786, 15787])
def test_parity_vs_reference_via_materialize(match_id: int):
    """
    Lambda from materialize tool must match REFERENCE values within tolerance.
    Materialized snapshot = exact production math (no LLM).
    Fails if reference constants drift from actual pipeline output.
    """
    from backend.models.database import SessionLocal
    from backend.tools.materialize_shadow_prediction_snapshot import materialize_match

    db = SessionLocal()
    try:
        result = materialize_match(db, match_id)
    finally:
        db.close()

    ref = REFERENCE[match_id]
    actual_h = result["legacy_lambda"]["home"]
    actual_a = result["legacy_lambda"]["away"]

    assert actual_h == pytest.approx(ref["lam_h"], abs=_LAMBDA_TOL), (
        f"[{ref['fixture']}] λ_home mismatch: expected {ref['lam_h']} got {actual_h}. "
        f"Test ini data-dependent: cek dulu apakah DATA (stats/rating DC-NT) yang "
        f"bergeser atau KODE yang regresi, baru regenerasi REFERENCE secara sadar."
    )
    assert actual_a == pytest.approx(ref["lam_a"], abs=_LAMBDA_TOL), (
        f"[{ref['fixture']}] λ_away mismatch: expected {ref['lam_a']} got {actual_a}. "
        f"Test ini data-dependent: cek dulu apakah DATA (stats/rating DC-NT) yang "
        f"bergeser atau KODE yang regresi, baru regenerasi REFERENCE secara sadar."
    )


@pytest.mark.integration
@pytest.mark.parametrize("match_id", [15796, 15789, 15786, 15787])
def test_parity_lambda_computer_vs_materialize_per_step(match_id: int):
    """
    lambda_computer should reproduce materialize output within tolerance.
    Reports which step caused the mismatch if tolerance exceeded.
    """
    from backend.models.database import SessionLocal
    from backend.tools.materialize_shadow_prediction_snapshot import (
        _enrich_stats_for_match, materialize_match,
    )
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    from backend.models.database import Match as _Match

    db = SessionLocal()
    try:
        match = db.query(_Match).filter(_Match.id == match_id).first()
        if match is None:
            pytest.skip(f"Match {match_id}: not found in DB")
        enriched = _enrich_stats_for_match(db, match)
        reference = materialize_match(db, match_id)
    finally:
        db.close()

    if enriched is None:
        pytest.skip(f"Match {match_id}: enrichment returned None")

    # _enrich_stats_for_match returns (home_stats, away_stats) tuple
    home_stats, away_stats = enriched
    league = match.league

    lam_h, lam_a, meta = compute_legacy_lambda(
        home_stats, away_stats, league, include_trace=True,
    )
    ref_h = reference["legacy_lambda"]["home"]
    ref_a = reference["legacy_lambda"]["away"]

    trace = meta.get("trace", {})
    steps_summary = "\n".join(
        f"  {s['name']}: h={s.get('home_after', s.get('home', '?'))} a={s.get('away_after', s.get('away', '?'))}"
        for s in meta.get("steps", [])
    )

    assert lam_h == pytest.approx(ref_h, abs=_LAMBDA_TOL), (
        f"[{match_id}] λ_home mismatch: lambda_computer={lam_h} materialize={ref_h}\n"
        f"Steps:\n{steps_summary}"
    )
    assert lam_a == pytest.approx(ref_a, abs=_LAMBDA_TOL), (
        f"[{match_id}] λ_away mismatch: lambda_computer={lam_a} materialize={ref_a}\n"
        f"Steps:\n{steps_summary}"
    )


# ── 3. No drift test (production λ consistency) ────────────────────────────────

@pytest.mark.integration
def test_no_silent_drift_from_snapshot():
    """
    If snapshot JSON exists at /tmp, all matches must match REFERENCE within tolerance.
    Prevents silent drift where snapshot regeneration changes values without updating tests.
    """
    snap_path = "/tmp/shadow_prediction_snapshots.json"
    if not os.path.exists(snap_path):
        pytest.skip("No snapshot file at /tmp/shadow_prediction_snapshots.json")

    with open(snap_path) as f:
        data = json.load(f)

    for r in data.get("results", []):
        mid = r.get("match_id")
        if mid not in REFERENCE:
            continue
        ref = REFERENCE[mid]
        actual_h = r["legacy_lambda"]["home"]
        actual_a = r["legacy_lambda"]["away"]
        assert actual_h == pytest.approx(ref["lam_h"], abs=_LAMBDA_TOL), (
            f"[{mid} {ref['fixture']}] Snapshot λ_home drifted: was {ref['lam_h']} now {actual_h}. "
            "Update REFERENCE if this is intentional."
        )
        assert actual_a == pytest.approx(ref["lam_a"], abs=_LAMBDA_TOL), (
            f"[{mid} {ref['fixture']}] Snapshot λ_away drifted: was {ref['lam_a']} now {actual_a}. "
            "Update REFERENCE if this is intentional."
        )


# ── 4. Unit tests: lambda_computer internal math ──────────────────────────────

def test_lambda_computer_default_fallback():
    """Empty stats must fall back to 1.3 with LAMBDA_PLACEHOLDER_1_3 warning."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    lam_h, lam_a, meta = compute_legacy_lambda({}, {}, "Premier League")
    assert lam_h == pytest.approx(1.3, abs=_LAMBDA_TOL)
    assert lam_a == pytest.approx(1.3, abs=_LAMBDA_TOL)
    assert "LAMBDA_PLACEHOLDER_1_3" in meta["warnings"]


def test_lambda_computer_preserves_explicit_zero_without_placeholder_fallback():
    """Canonical zero is observed data, not a request for the 1.3 placeholder."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    lam_h, lam_a, meta = compute_legacy_lambda(
        {"adj_lambda": 0.0},
        {"xg_away_pm": 0.0},
        "Premier League",
    )

    assert lam_h == 0.0
    assert lam_a == 0.0
    assert "LAMBDA_PLACEHOLDER_1_3" not in meta["warnings"]
    raw = next(step for step in meta["steps"] if step["name"] == "raw_lambda_selection")
    assert raw["source_home"] == "adj_lambda"
    assert raw["source_away"] == "xg_away_pm"


def test_lambda_computer_nt_shrinkage_math():
    """NT shrinkage must follow Gelman & Hill: (1-s)*λ + s*μ."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"xg_per_match": 2.0}  # No avg_shots → shrink=0.18
    away_stats = {"xg_per_match": 0.6}
    lam_h, lam_a, meta = compute_legacy_lambda(home_stats, away_stats, "FIFA World Cup")
    # After shrinkage toward 1.35 at 18%
    expected_h = round(2.0 * 0.82 + 1.35 * 0.18, 3)
    expected_a = round(0.6 * 0.82 + 1.35 * 0.18, 3)
    # Final may differ due to l5_def_momentum; check shrinkage was recorded
    nt_step = next((s for s in meta["steps"] if s["name"] == "nt_shrinkage"), None)
    assert nt_step is not None
    assert nt_step["home_after"] == pytest.approx(expected_h, abs=_LAMBDA_TOL)
    assert nt_step["away_after"] == pytest.approx(expected_a, abs=_LAMBDA_TOL)


def test_lambda_computer_dc_blend_math():
    """DC blend = (1-w)*λ_momentum + w*λ_dc."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    home_stats = {"adj_lambda": 1.5, "dc_lambda": 2.0, "dc_blend_w": 0.5}
    away_stats = {"adj_lambda": 1.0, "dc_lambda": 0.7, "dc_blend_w": 0.5}
    lam_h, lam_a, meta = compute_legacy_lambda(home_stats, away_stats, "Premier League")
    # With adj_lambda set, offeff skipped; l5_momentum may adjust; dc blend at end
    dc_step = next((s for s in meta["steps"] if s["name"] == "dc_ratings_blend"), None)
    assert dc_step is not None
    # dc blend: home = (1-0.5)*before + 0.5*2.0
    pre_h = dc_step["home_before"]
    expected_h = round((1 - 0.5) * pre_h + 0.5 * 2.0, 3)
    assert dc_step["home_after"] == pytest.approx(expected_h, abs=_LAMBDA_TOL)


def test_lambda_computer_offeff_capped():
    """OffEff factor must be capped to [0.82, 1.22]."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda
    # goals_for=3.0 / xg=1.0 → ratio=3.0 → capped to 1.22
    home_stats = {"xg_per_match": 1.0, "avg_goals_for": 3.0}
    away_stats = {"xg_per_match": 1.0, "avg_goals_for": 0.1}  # ratio=0.1 → capped to 0.82
    _, _, meta = compute_legacy_lambda(home_stats, away_stats, "Premier League")
    off_h = next((s for s in meta["steps"] if s["name"] == "off_eff_home"), None)
    off_a = next((s for s in meta["steps"] if s["name"] == "off_eff_away"), None)
    if off_h:
        assert off_h["factor"] <= 1.22 + 1e-6
    if off_a:
        assert off_a["factor"] >= 0.82 - 1e-6


def test_lambda_computer_no_production_import():
    """lambda_computer must not import llm_service, openai, or market_service."""
    import inspect
    import backend.core.prediction.lambda_computer as lc
    src = inspect.getsource(lc)
    # Check actual import statements, not comment mentions
    for banned in ("import llm_service", "import openai",
                   "import market_service", "from backend.services.market_service",
                   "chat_completion", "openai.Client"):
        assert banned not in src, f"Banned import/call found: '{banned}'"
