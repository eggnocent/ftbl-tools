"""Edge mentah O/U direkam terpisah dari edge teredam.

MASALAH: `result_ou["edge"]` memikul DUA peran sekaligus — sasaran peredam
keyakinan (`[Cross-6]` ×0,7, `[DCI-OverPenalty]` ×0,6) DAN uji nilai untuk gate
`OU-EdgeFloor` (`edge < 1,5% → gated`). Tanpa merekam angka sebelum peredam,
"model melihat value" dan "aturan keyakinan menekan angkanya" tak bisa dipisahkan
dari tabel mana pun.

TEMUAN YANG MEMBATASI KEKHAWATIRAN ITU (2026-09-24): 42 baris (10,9% kohort,
SEMUANYA Over) memang teredam, TAPI hanya 1 di antaranya berpindah bucket gate —
peredam hanya bisa memindahkan edge mentah yang jatuh di pita [floor, floor/0,6).
Kriteria atas edge mentah memberi set hampir identik (terbit 213 vs 212; ROI
−9,6% vs −10,0%). Jadi peredam BUKAN tuas publikasi; saluran sesungguhnya `conf`.

Yang dikunci di sini:
  1. `edge_raw` = angka SEBELUM peredam; `edge` tetap yang teredam.
  2. Peredam yang menyala tercatat namanya, jadi audit tahu SIAPA yang memindahkan.
  3. Peredam tidak meng-gate pick yang edge mentahnya jelas di atas floor.
  4. Tabel eval menyimpannya, karena tanpa itu pemisahan ini tak bisa dipakai.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.models.database import Base, Match, Prediction  # noqa: E402
from backend.services.market_service import _python_select_markets  # noqa: E402

TOTALS = [{"line": 2.5, "over": 1.90, "under": 1.90,
           "implied_over": 0.50, "implied_under": 0.50}]

# Distribusi gol bulat yang SAH (massa = 1). Tanpa ini selektor menolak dengan
# INVALID_CANONICAL_OU_DISTRIBUTION dan jatuh ke model 50% → edge 0, sehingga
# fixture-nya tak bisa membedakan "peredam bekerja" dari "edge memang nol".
_DIST = {"0": 0.05, "1": 0.13, "2": 0.20, "3": 0.22,
         "4": 0.18, "5": 0.12, "6": 0.07, "7": 0.03}


def _poisson(*, p_btts_yes):
    return {
        "p1x2": {"home": 45.0, "draw": 27.0, "away": 28.0},
        "p_btts": {"yes": p_btts_yes},
        "ou_table": {"1.5": 82.0, "2.5": 62.0, "3.5": 40.0},
        "total_distribution": dict(_DIST),
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.7, "lambda_away": 1.3,
        "expected_margin": 0.4,
        "margin_distribution": {"-1": 0.2, "0": 0.3, "1": 0.25, "2": 0.15, "3": 0.1},
        "top_scores": [{"score": "2-1", "prob_pct": 9.0}], "p_1_1_pct": 10.0,
    }


# `_BTTS_BASE_YES_THR = 50.0`: di atas → "Yes", di bawah → "No" (memicu Cross-6).
_BTTS_YES = 55.0
_BTTS_NO = 40.0


def _select(p_btts_yes, totals=TOTALS):
    return _python_select_markets(
        poisson_data=_poisson(p_btts_yes=p_btts_yes),
        market_odds=({"totals_lines": totals} if totals else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )


def test_clean_pick_records_raw_equal_to_edge():
    """Tanpa peredam: `edge_raw == edge` dan daftar kosong.

    Ini penjaga terhadap dua kegagalan yang berlawanan: merekam angka yang salah
    sebagai raw, atau menandai peredam yang tak menyala.
    """
    ou = _select(_BTTS_YES)["over_under"]
    assert ou["edge_dampeners"] == []
    assert ou["edge_raw"] == ou["edge"]
    assert ou["edge"] != 0.0, "fixture harus punya edge nyata, bukan nol"


def test_cross6_preserves_raw_edge_and_names_the_dampener():
    """BTTS=No + Over ≥ 2,5 → edge ×0,7, tapi `edge_raw` TIDAK boleh ikut teredam.

    Kalau raw ikut dikalikan, seluruh tujuan perekaman ini hilang — dan itu justru
    kegagalan yang paling mudah terjadi (menulis raw setelah peredam).
    """
    ou = _select(_BTTS_NO)["over_under"]
    assert ou["prediction"] == "Over", "prasyarat: pick harus Over"
    assert float(ou["line"]) >= 2.5, "prasyarat: garis harus ≥ 2,5"
    assert ou["edge_dampeners"] == ["Cross-6"]
    assert ou["edge"] == round(ou["edge_raw"] * 0.7, 1), "edge harus tepat 0,7 × raw"
    assert ou["edge"] != ou["edge_raw"], "peredam harus benar-benar mengubah edge"


def test_dampener_names_are_the_known_ones():
    """Nama peredam yang mungkin muncul hanya dua, dan kombinasinya berarti 0,42."""
    ou = _select(_BTTS_YES)["over_under"]
    assert set(ou["edge_dampeners"]) <= {"Cross-6", "DCI-OverPenalty"}


def test_dampener_does_not_gate_a_pick_with_clear_raw_edge():
    """Peredam BUKAN tuas publikasi.

    Edge mentah 12% yang teredam jadi 8,4% tetap jauh di atas floor 1,5%, jadi
    baris ini tidak boleh ter-gate. Inilah alasan temuan "42 baris" tadi hanya
    menyisakan 1 baris yang benar-benar berpindah bucket: peredam cuma bisa
    memindahkan edge mentah yang jatuh di pita [floor, floor/0,6). Kalau suatu saat
    peredam jadi tuas publikasi untuk pick ber-edge jelas, tes ini gagal.
    """
    ou = _select(_BTTS_NO)["over_under"]
    assert ou["edge_dampeners"] == ["Cross-6"], "prasyarat: peredam menyala"
    assert ou["edge_raw"] > 1.5 and ou["edge"] > 1.5
    assert not ou.get("gated"), "edge 8,4% jauh di atas floor → tak boleh gated"


# ── kontrak perekaman di tabel eval ─────────────────────────────────────────

def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)()


@pytest.mark.parametrize("dampeners", [[], ["Cross-6"], ["DCI-OverPenalty"],
                                       ["Cross-6", "DCI-OverPenalty"]])
def test_eval_records_raw_edge_and_dampener_names(dampeners):
    """Tabel eval harus menyimpan keduanya — termasuk kasus kena dua peredam (0,42).

    Dijalankan untuk SEMUA nama peredam, bukan hanya yang bisa dipicu fixture:
    yang diuji di sini adalah kontrak perekamannya, sehingga peredam baru tidak
    bisa lolos tanpa terekam.
    """
    from backend.services.ou_forward_evaluation_service import capture_entry_snapshot

    session = _session()
    now = datetime(2026, 8, 9, 10, 0, 0)
    match = Match(home_team="H", away_team="A", league="Championship",
                  match_date=now + timedelta(minutes=10), status="scheduled")
    session.add(match)
    session.commit()
    result = {
        "over_under": {"prediction": "Over", "line": 2.5, "edge": 3.5,
                       "edge_raw": 8.0, "edge_dampeners": dampeners},
        "bb_excluded_markets": ["over_under"],
    }
    row = capture_entry_snapshot(session, match=match, result=result,
                                market_odds={"totals_lines": TOTALS}, captured_at=now)

    debug = row.entry_debug_json
    assert debug["edge_raw"] == 8.0
    assert debug["edge_dampeners"] == dampeners
    # Kolom tetap memuat edge TEREDAM — perilaku produksi tak berubah.
    assert row.model_edge == 3.5
