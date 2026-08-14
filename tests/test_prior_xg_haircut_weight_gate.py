"""Haircut estimasi xG hanya berlaku bila prior musim lalu benar-benar terpakai.

Ditemukan saat membaca log produksi match 23904 (Rosenborg–Viking, Eliteserien,
2026-08-14).  Kedua tim sudah main 14 laga → `current_season_weight(14) == 1.0`
→ prior musim lalu menyumbang NOL, tapi `xg_estimate_confidence_haircut = 0.08`
tetap dipasang dan memicu DUA konsekuensi hilir:

  (a) `_resolve_xga` (`llm_service.py`) short-circuit di paling atas → xGA venue
      musim INI yang riil (0.72 / 1.21) ditandai `estimated_non_goal`, tag yang
      tak ada di `_TRUSTED_XGA_SOURCES` → `[PySelect] xGA nulled` → gate BTTS
      mati + `[BB-Score] O/U no-xGA prior penalty ×0.70`;
  (b) `-0.08` dipotong dari confidence SEMUA market.

Terukur di jendela 10 hari: 36 dari 62 sisi-tim ber-haircut duduk di
`prior_weight == 0` — jadi ini bukan kasus tepi.

Kontrol yang WAJIB ada di file ini (tanpa masing-masing, implementasi yang
salah tetap hijau):

  * `test_blended_prior_keeps_the_haircut` — tanpa ini, "selalu kembalikan 0.0"
    lolos dan mekanisme haircut mati total tanpa satu test pun memerah.
  * `test_unknown_prior_weight_keeps_the_haircut` — arah gagal harus
    mempertahankan penalti; menghapusnya diam-diam tak terlihat di output mana
    pun.
  * `test_production_and_replay_tool_agree` — dua titik tulis; kalau salah satu
    di-fix sendirian, replay historis jadi divergen dari pipeline yang direplay.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from backend.core.prediction.seasonal_stats_blend import (
    applied_confidence_haircut,
    blend_lambda_inputs,
    current_season_weight,
)

_REPO = Path(__file__).resolve().parents[1]


# ── Kontrak helper ───────────────────────────────────────────────────────────

def test_mature_season_drops_the_haircut():
    """prior_weight == 0 → prior tak menyumbang apa pun → tak ada penalti."""
    assert applied_confidence_haircut({"prior_weight": 0.0}, 0.08) == 0.0


def test_blended_prior_keeps_the_haircut():
    """KONTROL: bobot positif = konten estimasi sungguh masuk ke angka."""
    assert applied_confidence_haircut({"prior_weight": 0.25}, 0.08) == 0.08


@pytest.mark.parametrize("weight", [0.10, 0.25, 0.50, 0.75, 1.0])
def test_gate_is_binary_not_proportional(weight):
    """Bobot positif berapa pun mempertahankan haircut PENUH.

    Mengecilkan penalti sebanding bobot akan melemahkan peringatan yang memang
    layak; yang dimatikan hanya kasus yang terbukti salah (bobot nol).
    """
    assert applied_confidence_haircut({"prior_weight": weight}, 0.08) == 0.08


def test_unknown_prior_weight_keeps_the_haircut():
    """Metadata blend absen → bobot tak diketahui → penalti dipertahankan."""
    assert applied_confidence_haircut(None, 0.08) == 0.08
    assert applied_confidence_haircut({}, 0.08) == 0.08
    assert applied_confidence_haircut({"prior_weight": None}, 0.08) == 0.08


def test_prior_only_metric_keeps_the_haircut_despite_zero_weight():
    """`prior_only` = nilai 100% dari prior, melewati jadwal bobot.

    Ditemukan lewat E2E match 23904 sesudah agregat PIT tipis disaring: sebuah
    rate bisa sepenuhnya turunan estimasi sementara `prior_weight == 0.0`.
    Tanpa cabang ini, gate-nya melewatkan justru kasus paling murni.
    """
    blend = {"prior_weight": 0.0, "metrics": {"xg_away_pm": "prior_only"}}
    assert applied_confidence_haircut(blend, 0.08) == 0.08


def test_current_only_metrics_do_not_trigger_the_haircut():
    """KONTROL: tanpa ini, "ada metrics → hukum" juga lolos dan gate mati."""
    blend = {
        "prior_weight": 0.0,
        "metrics": {"xg_home_pm": "current_only", "xg_away_pm": "current_only"},
    }
    assert applied_confidence_haircut(blend, 0.08) == 0.0


def test_blended_metric_also_keeps_the_haircut():
    blend = {"prior_weight": 0.25, "metrics": {"xg_home_pm": "blended"}}
    assert applied_confidence_haircut(blend, 0.08) == 0.08


def test_native_prior_has_no_haircut_to_begin_with():
    """Prior xG native (bukan estimasi) → 0 apa pun bobotnya."""
    assert applied_confidence_haircut({"prior_weight": 0.75}, 0.0) == 0.0
    assert applied_confidence_haircut({"prior_weight": 0.0}, None) == 0.0


def test_non_numeric_inputs_do_not_crash():
    assert applied_confidence_haircut({"prior_weight": "0.5"}, 0.08) == 0.08
    assert applied_confidence_haircut({"prior_weight": 0.5}, "0.08") == 0.0


# ── Terhubung ke jadwal blend yang sesungguhnya ──────────────────────────────

def test_schedule_boundary_matches_the_gate():
    """Gerbangnya harus jatuh persis di titik prior berhenti menyumbang.

    Mengunci hubungan ke `SEASONAL_BLEND_SCHEDULE`: kalau jadwalnya digeser
    kelak, test ini yang memberi tahu bahwa maknanya ikut bergeser.
    """
    for completed, expect_haircut in ((7, True), (9, True), (10, False), (14, False)):
        blend = {"prior_weight": round(1.0 - current_season_weight(completed), 3)}
        applied = applied_confidence_haircut(blend, 0.08)
        assert (applied > 0) is expect_haircut, f"completed={completed}"


def test_real_blend_output_at_fourteen_matches_carries_no_prior():
    """Bentuk nyata dari `blend_lambda_inputs`, bukan dict karangan test."""
    current = {"xg_per_match": 1.16, "xga_per_match": 1.51}
    prior = {"xg_per_match": 1.75, "xga_per_match": 1.33}
    blended = blend_lambda_inputs(
        current, prior, completed_matches=14,
        prior_source="calibrated_non_goal_v1", prior_matches=30,
    )
    meta = blended["seasonal_blend"]
    assert meta["prior_weight"] == 0.0
    assert applied_confidence_haircut(meta, 0.08) == 0.0
    # Nilai yang dipublikasikan memang murni musim berjalan — itulah alasan
    # penalti prior tak berlaku.
    assert blended["xg_per_match"] == pytest.approx(1.16)


def test_early_season_blend_still_earns_the_haircut():
    """KONTROL pasangan test di atas: musim muda memang bercampur estimasi."""
    current = {"xg_per_match": 1.16, "xga_per_match": 1.51}
    prior = {"xg_per_match": 1.75, "xga_per_match": 1.33}
    blended = blend_lambda_inputs(
        current, prior, completed_matches=3,
        prior_source="calibrated_non_goal_v1", prior_matches=30,
    )
    meta = blended["seasonal_blend"]
    assert meta["prior_weight"] > 0
    assert applied_confidence_haircut(meta, 0.08) == 0.08
    assert blended["xg_per_match"] != pytest.approx(1.16)


# ── Provenance mentah tak boleh ikut hilang ──────────────────────────────────

def test_raw_provenance_is_never_mutated():
    """Yang digerbangi hanya field TERAPAN; faktanya tetap terekam utuh."""
    provenance = {
        "source": "calibrated_non_goal_v1",
        "estimated": True,
        "confidence_haircut": 0.08,
    }
    before = dict(provenance)
    applied_confidence_haircut({"prior_weight": 0.0}, provenance["confidence_haircut"])
    assert provenance == before


# ── Anti-drift antara dua titik tulis ────────────────────────────────────────

def _haircut_assignments(path: Path) -> list[ast.AST]:
    """Setiap ekspresi yang di-assign ke `xg_estimate_confidence_haircut`."""
    tree = ast.parse(path.read_text())
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "xg_estimate_confidence_haircut"
                ):
                    found.append(node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "xg_estimate_confidence_haircut"
                ):
                    found.append(value)
    return found


@pytest.mark.parametrize(
    "relative_path",
    [
        "backend/services/prediction_service.py",
        "backend/tools/recalculate_python_only_historical.py",
    ],
)
def test_production_and_replay_tool_agree(relative_path):
    """Kedua penulis field ini harus lewat helper yang sama.

    Kalau salah satu kembali menghitung sendiri dari provenance, replay
    historis akan menilai match dengan aturan yang berbeda dari pipeline
    produksi — dan divergensi itu tak terlihat di output mana pun.
    """
    assignments = _haircut_assignments(_REPO / relative_path)
    assert assignments, f"tak ada penulisan haircut di {relative_path}"
    for value in assignments:
        assert isinstance(value, ast.Call), ast.dump(value)
        assert getattr(value.func, "id", None) == "applied_confidence_haircut", (
            f"{relative_path} menghitung haircut sendiri: {ast.dump(value)}"
        )
