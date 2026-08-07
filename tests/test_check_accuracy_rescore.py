"""Guard deteksi verdict basi di `PredictionService.check_accuracy` (2026-08-07).

LATAR: 83 baris `accuracy_log` (33 laga, Maret 2026) menyimpan verdict yang
dihitung terhadap skor **0-0 palsu** (residu bug "laga ditunda tersimpan sebagai
finished 0-0"). Skor aslinya masuk belakangan, tapi `check_accuracy` MELEWATI
prediksi yang sudah punya baris log — jadi verdict basi itu permanen. Efeknya
tidak terlihat di agregat (total benar bergeser +1) tapi BESAR per market:
BTTS 31/33 → 13/33, O/U 30/33 → 22/33, 1x2 4/33 → 17/33.

Yang dikunci di sini, dan urutannya mencerminkan bobotnya:

  1. baris BARU merekam skor yang dipakai  → tanpa ini deteksi mustahil
  2. skor berubah → verdict dihitung ulang  → inti perbaikannya
  3. baris LEGACY (skor NULL) di-backfill TANPA dihitung ulang  ← PALING PENTING
  4. skor sama → tak ada tulisan sama sekali (jalur cepat tetap cepat)

Poin 3 adalah kontrol diskriminatif utama. Implementasi malas "hitung ulang
semuanya" akan lolos poin 1, 2, dan 4 — tapi ia menghakimi korpus lama dengan
aturan evaluator HARI INI, mencampur "skor berubah" (harus diperbaiki) dengan
"aturan berubah" (tak boleh surut). Itu justru kesalahan yang sedang dihindari.
"""

import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, Prediction, AccuracyLog
from backend.services.prediction_service import PredictionService

LIGA = "Liga Uji"
KICK = datetime.utcnow() - timedelta(days=3)


def _svc(home=1, away=1):
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=eng)
    db = sessionmaker(bind=eng)()
    db.add(Match(id=1, sofascore_id="x1", home_team="A", away_team="B", league=LIGA,
                 match_date=KICK, status="finished", home_score=home, away_score=away))
    db.add(Prediction(id=1, match_id=1, prediction_type="btts",
                      prediction_value="Yes", confidence=0.6))
    db.commit()
    svc = PredictionService.__new__(PredictionService)
    svc.db = db
    return svc, db


def _log(db):
    return db.query(AccuracyLog).filter(AccuracyLog.prediction_id == 1).one()


# ── 1. baris baru merekam skor ────────────────────────────────────────────────

def test_new_row_records_the_score_it_was_judged_against():
    svc, db = _svc(home=1, away=1)
    svc.check_accuracy()
    lg = _log(db)
    assert lg.was_correct is True                     # 1-1 → BTTS Yes benar
    assert (lg.home_score_at_check, lg.away_score_at_check) == (1, 1)


# ── 2. skor berubah → verdict dihitung ulang ──────────────────────────────────

def test_changed_score_rescoresthe_verdict():
    svc, db = _svc(home=1, away=1)
    svc.check_accuracy()
    assert _log(db).was_correct is True

    # skor dikoreksi jadi 2-0 → BTTS Yes kini SALAH
    db.query(Match).filter(Match.id == 1).one().home_score = 2
    db.query(Match).filter(Match.id == 1).one().away_score = 0
    db.commit()

    res = svc.check_accuracy()
    lg = _log(db)
    assert lg.was_correct is False
    assert (lg.home_score_at_check, lg.away_score_at_check) == (2, 0)
    assert res["rescored"] == 1
    assert res["backfilled"] == 0


def test_phantom_nil_nil_scenario_end_to_end():
    """Skenario NYATA yang memicu perbaikan ini: laga tercatat 0-0 palsu, pick
    BTTS No dinilai BENAR, lalu skor asli 1-2 masuk."""
    svc, db = _svc(home=0, away=0)
    db.query(Prediction).filter(Prediction.id == 1).one().prediction_value = "No"
    db.commit()
    svc.check_accuracy()
    assert _log(db).was_correct is True                # 0-0 → "No" tampak benar

    m = db.query(Match).filter(Match.id == 1).one()
    m.home_score, m.away_score = 1, 2
    db.commit()

    res = svc.check_accuracy()
    assert _log(db).was_correct is False               # 1-2 → "No" SALAH
    assert res["rescored"] == 1


# ── 3. KONTROL DISKRIMINATIF: legacy di-backfill, TIDAK dihitung ulang ────────

def test_legacy_row_is_backfilled_but_never_rejudged():
    """Baris legacy (skor NULL) yang verdict-nya SALAH menurut aturan hari ini
    HARUS dibiarkan apa adanya — hanya skornya yang direkam.

    Tanpa guard ini, implementasi "hitung ulang semuanya" akan menulis ulang
    korpus historis di bawah aturan evaluator yang mungkin sudah berubah.
    """
    svc, db = _svc(home=1, away=1)
    stamp = datetime(2020, 1, 1, 12, 0, 0)
    db.add(AccuracyLog(prediction_id=1, was_correct=False,   # SALAH: 1-1 harusnya True
                       checked_at=stamp,
                       home_score_at_check=None, away_score_at_check=None))
    db.commit()

    res = svc.check_accuracy()
    lg = _log(db)
    assert lg.was_correct is False, "baris legacy TIDAK boleh dihakimi ulang"
    assert lg.checked_at == stamp, "checked_at legacy tak boleh digeser"
    assert (lg.home_score_at_check, lg.away_score_at_check) == (1, 1)
    assert res["backfilled"] == 1
    assert res["rescored"] == 0


def test_backfilled_row_is_protected_from_then_on():
    """Sesudah di-backfill, perubahan skor BERIKUTNYA harus terdeteksi — itu
    yang membuat backfill bukan sekadar kosmetik."""
    svc, db = _svc(home=1, away=1)
    db.add(AccuracyLog(prediction_id=1, was_correct=True, checked_at=datetime(2020, 1, 1)))
    db.commit()
    svc.check_accuracy()                                # backfill 1-1

    m = db.query(Match).filter(Match.id == 1).one()
    m.home_score, m.away_score = 3, 0
    db.commit()
    res = svc.check_accuracy()
    assert _log(db).was_correct is False
    assert res["rescored"] == 1


# ── 4. jalur cepat tetap cepat ────────────────────────────────────────────────

def test_unchanged_score_touches_nothing():
    svc, db = _svc(home=2, away=1)
    svc.check_accuracy()
    before = _log(db)
    stamp, verdict = before.checked_at, before.was_correct

    res = svc.check_accuracy()
    lg = _log(db)
    assert lg.checked_at == stamp and lg.was_correct == verdict
    assert res["rescored"] == 0 and res["backfilled"] == 0


def test_score_change_that_does_not_flip_verdict_keeps_checked_at():
    """1-1 → 2-1 untuk pick BTTS Yes: skor berubah, verdict tidak. Skor tersimpan
    dimutakhirkan, tapi `checked_at` TIDAK digeser — waktu penetapan verdict tetap
    jujur."""
    svc, db = _svc(home=1, away=1)
    svc.check_accuracy()
    stamp = _log(db).checked_at

    m = db.query(Match).filter(Match.id == 1).one()
    m.home_score, m.away_score = 2, 1
    db.commit()
    res = svc.check_accuracy()

    lg = _log(db)
    assert lg.was_correct is True
    assert (lg.home_score_at_check, lg.away_score_at_check) == (2, 1)
    assert lg.checked_at == stamp
    assert res["rescored"] == 0


def test_counters_are_reported_separately():
    """`rescored` adalah ALARM (verdict tersimpan pernah salah), `backfilled` cuma
    higienitas. Menggabungkannya menenggelamkan alarm di bawah ribuan backfill."""
    svc, db = _svc(home=1, away=1)
    res = svc.check_accuracy()
    assert "rescored" in res and "backfilled" in res
    assert res["rescored"] != res["backfilled"] or res["rescored"] == 0
