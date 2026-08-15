"""Escape hatch audit untuk gate prematch — default MATI, dan tak boleh menulis.

Gate aslinya (`KICKOFF_DEADLINE_EXPIRED`) menegakkan DUA hal dari satu titik:

  1. `temporal_status` → `prediction_service` men-set analysis-only + mematikan
     Turn 1 (`use_llm_turn1=False`);
  2. `prematch_execution_deadline` → `PredictionLLMBudget.admit_logical` menolak
     SETIAP admission provider karena status budget bukan ACTIVE.

Mematikan salah satu saja tak berguna — yang satu memblokir jalur, yang satu
memblokir panggilannya. Karena itu bypass-nya dipasang di choke point bersama,
`evaluate_prematch_temporal_eligibility`.

Yang dijaga file ini, dan kenapa masing-masing WAJIB ada:

  * `test_gate_is_on_by_default` — tanpa ini, bypass yang tak sengaja menyala
    permanen tak akan memerahkan satu test pun, dan produksi diam-diam
    memanggil LLM untuk laga yang sudah jalan.
  * `test_bypass_forces_persist_off` — inti keamanannya. Prediksi pasca-kickoff
    yang masuk korpus terbaca sebagai prematch oleh AccuracyLog/Platt/prior.
  * `test_bypass_keeps_execution_window` — bypass menghapus batas KICKOFF, bukan
    batas waktu eksekusi; tanpa kontrol ini, "hapus semua deadline" juga lolos.
  * `test_prematch_run_is_untouched_by_the_flag` — kontrol bahwa flag ini hanya
    menyentuh laga yang SUDAH lewat deadline.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backend.core.prediction_llm_budget import (
    LLMBudgetError,
    PredictionLLMBudget,
    PredictionLLMBudgetConfig,
    evaluate_prematch_temporal_eligibility,
    prematch_temporal_gate_disabled,
)

KICKOFF = datetime(2026, 8, 15, 6, 0, tzinfo=timezone.utc)
LATE = KICKOFF + timedelta(hours=1, minutes=50)     # skenario match 23906
EARLY = KICKOFF - timedelta(hours=2)


@pytest.fixture
def gate_off(monkeypatch):
    monkeypatch.setenv("PREMATCH_TEMPORAL_GATE_OFF", "1")


@pytest.fixture
def gate_on(monkeypatch):
    monkeypatch.delenv("PREMATCH_TEMPORAL_GATE_OFF", raising=False)


def _evaluate(now):
    return evaluate_prematch_temporal_eligibility(kickoff_at=KICKOFF, now=now)


# ── Default ──────────────────────────────────────────────────────────────────

def test_gate_is_on_by_default(gate_on):
    assert prematch_temporal_gate_disabled() is False
    result = _evaluate(LATE)
    assert result["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED"
    assert result["temporal_gate_bypassed"] is False
    assert result["prematch_execution_deadline"] is not None


@pytest.mark.parametrize("value", ["0", "false", "no", "", "off"])
def test_only_explicit_truthy_values_disable_the_gate(monkeypatch, value):
    monkeypatch.setenv("PREMATCH_TEMPORAL_GATE_OFF", value)
    assert prematch_temporal_gate_disabled() is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes"])
def test_truthy_values_disable_the_gate(monkeypatch, value):
    monkeypatch.setenv("PREMATCH_TEMPORAL_GATE_OFF", value)
    assert prematch_temporal_gate_disabled() is True


# ── Perilaku bypass ──────────────────────────────────────────────────────────

def test_bypass_makes_a_late_run_eligible(gate_off):
    result = _evaluate(LATE)
    assert result["temporal_status"] == "ELIGIBLE"
    assert result["temporal_gate_bypassed"] is True
    # Deadline DIHAPUS, bukan digeser — itu yang membuat budget tetap ACTIVE.
    assert result["prematch_execution_deadline"] is None


def test_bypass_still_reports_the_true_lateness(gate_off):
    """Angkanya tetap benar: run ini bukan prematch, dan itu harus terlihat."""
    result = _evaluate(LATE)
    assert result["deadline_lateness_ms"] == pytest.approx(
        (LATE - (KICKOFF - timedelta(seconds=180))).total_seconds() * 1000, rel=1e-6
    )


def test_bypass_keeps_execution_window(gate_off):
    """KONTROL: yang dihapus batas KICKOFF, bukan batas waktu eksekusi 90 s."""
    result = _evaluate(LATE)
    window_s = (result["absolute_deadline"] - LATE).total_seconds()
    assert window_s == pytest.approx(PredictionLLMBudgetConfig().max_window_s)
    assert result["remaining_ms"] > 0


def test_prematch_run_is_untouched_by_the_flag(gate_off):
    """KONTROL: laga yang belum lewat deadline tak melihat perbedaan apa pun."""
    with_flag = _evaluate(EARLY)
    assert with_flag["temporal_status"] == "ELIGIBLE"
    assert with_flag["temporal_gate_bypassed"] is False
    assert with_flag["prematch_execution_deadline"] == KICKOFF - timedelta(seconds=180)


# ── Titik penegakan KEDUA: budget provider ───────────────────────────────────

def _budget(temporal) -> PredictionLLMBudget:
    """Budget dgn jam BEKU di `prediction_started_at` skenario.

    `admit_logical` memanggil `self._now()` = jam dinding sungguhan, sementara
    `absolute_deadline` di sini diturunkan dari kickoff yang beku (2026-08-15).
    Tanpa membekukan `_now`, test ini lulus hanya selama jam nyata masih di
    bawah deadline itu lalu GAGAL PERMANEN sesudahnya — flake yang sempat
    terjadi: hijau saat ditulis, merah di suite penuh beberapa jam kemudian
    dengan `LLM_DEADLINE_EXCEEDED`, bukan karena ada yang rusak.
    """
    budget = PredictionLLMBudget(
        prediction_id="t", match_id=1, created_at=temporal["prediction_started_at"],
        absolute_deadline=temporal["absolute_deadline"], config=PredictionLLMBudgetConfig(),
        kickoff_at=temporal["kickoff_at"],
        prematch_execution_deadline=temporal["prematch_execution_deadline"],
        llm_wallclock_deadline=temporal["llm_wallclock_deadline"],
        temporal_status=temporal["temporal_status"],
        deadline_lateness_ms=temporal["deadline_lateness_ms"],
        temporal_gate_bypassed=bool(temporal.get("temporal_gate_bypassed")),
        status=temporal["temporal_status"] if temporal["temporal_status"] != "ELIGIBLE" else "ACTIVE",
    )
    budget._now = lambda: temporal["prediction_started_at"]
    return budget


def test_budget_helper_is_time_frozen():
    """Guard anti-flake: hasilnya tak boleh bergantung kapan suite dijalankan."""
    budget = _budget(_evaluate(LATE))
    assert budget._now() == LATE


def test_budget_blocks_provider_calls_when_gate_is_on(gate_on):
    budget = _budget(_evaluate(LATE))
    with pytest.raises(LLMBudgetError) as excinfo:
        budget.admit_logical(purpose="turn1", priority="P0", logical_id="a")
    assert "KICKOFF_DEADLINE_EXPIRED" in str(excinfo.value)


def test_budget_admits_provider_calls_when_bypassed(gate_off):
    """Tanpa ini, bypass hanya membuka jalur tapi setiap panggilan tetap ditolak."""
    budget = _budget(_evaluate(LATE))
    assert budget.admit_logical(purpose="turn1", priority="P0", logical_id="a") is False
    assert budget.snapshot()["temporal_gate_bypassed"] is True


# ── Kontrak keamanan: bypass tak boleh menulis ke korpus ─────────────────────

def test_bypass_forces_persist_off():
    """Sumber `prediction_service` harus mematikan persist saat bypass aktif.

    Diperiksa di SUMBER, bukan lewat run penuh: menjalankan pipeline hanya untuk
    membuktikan satu invarian keamanan akan menuntut DB + jaringan, dan test
    yang mahal cenderung dilewati. Yang dijaga: cabang bypass menetapkan
    `persist = False`, bukan sekadar memperingatkan.
    """
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "backend/services/prediction_service.py").read_text()
    start = source.index('if _temporal.get("temporal_gate_bypassed")')
    branch = source[start:source.index('elif _temporal.get("temporal_status")', start)]
    assert "persist = False" in branch, branch
