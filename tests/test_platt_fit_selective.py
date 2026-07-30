"""Fit Platt selektif: `markets` + `merge` + `fix_slope`.

Tiga invariant yang dijaga:
  1. fit satu market TIDAK boleh membuang koefisien market lain (dulu file
     di-overwrite total → refit satu market menghapus sisanya);
  2. `fix_slope` mengunci `a` sehingga urutan confidence tak bisa terbalik —
     dibutuhkan untuk `double_chance` yang confidence-nya ber-korelasi NEGATIF
     dengan menang, di mana fit bebas menghasilkan slope negatif;
  3. market di bawah `_MIN_SAMPLES` tetap dilewati.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.eval import calibration as cal
from backend.models.database import AccuracyLog, Base, Match, Prediction


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def platt_file(tmp_path, monkeypatch):
    path = tmp_path / "platt_coefficients.json"
    monkeypatch.setattr(cal, "_PLATT_PATH", path)
    return path


def _seed(db, market: str, rows: list[tuple[float, int]], start_id: int = 0):
    """rows = [(raw_confidence, was_correct)]"""
    base = datetime(2026, 1, 1)
    for i, (conf, ok) in enumerate(rows):
        mid = start_id + i + 1
        db.add(Match(id=mid, league="Premier League", home_team="H", away_team="A",
                     match_date=base + timedelta(days=i), status="finished",
                     home_score=1, away_score=0))
        p = Prediction(id=mid, match_id=mid, prediction_type=market,
                       prediction_value="X", confidence=conf, raw_confidence=conf,
                       created_at=base + timedelta(days=i))
        db.add(p)
        db.flush()
        db.add(AccuracyLog(prediction_id=p.id, was_correct=bool(ok)))
    db.commit()


def _rising(n=60):
    """conf naik seiring peluang menang — sinyal SEHAT."""
    return [(0.50 + 0.004 * i, 1 if i % 3 else 0) for i in range(n)]


def _inverted(n=60):
    """conf TINGGI justru lebih sering kalah — pola `double_chance` riil."""
    return [(0.50 + 0.004 * i, 0 if i > n // 2 else 1) for i in range(n)]


def test_merge_keeps_other_markets(db, platt_file):
    platt_file.write_text(json.dumps({
        "over_under": {"a": 2.1, "b": -0.63, "n_samples": 4548},
        "asian_handicap": {"a": 1.34, "b": -0.43, "n_samples": 4547},
    }))
    _seed(db, "double_chance", _rising())

    out = cal.fit_platt_scaling(db, markets={"double_chance"}, merge=True)

    assert set(out) == {"double_chance"}
    saved = json.loads(platt_file.read_text())
    assert set(saved) == {"over_under", "asian_handicap", "double_chance"}
    assert saved["over_under"]["a"] == 2.1          # tak tersentuh
    assert saved["asian_handicap"]["b"] == -0.43


def test_merge_false_restores_overwrite(db, platt_file):
    platt_file.write_text(json.dumps({"over_under": {"a": 2.1, "b": -0.63}}))
    _seed(db, "double_chance", _rising())

    cal.fit_platt_scaling(db, markets={"double_chance"}, merge=False)

    saved = json.loads(platt_file.read_text())
    assert set(saved) == {"double_chance"}          # perilaku lama: sisanya hilang


def test_markets_filter_limits_the_fit(db, platt_file):
    _seed(db, "double_chance", _rising(), start_id=0)
    _seed(db, "btts", _rising(), start_id=1000)

    out = cal.fit_platt_scaling(db, markets={"double_chance"}, merge=True)

    assert set(out) == {"double_chance"}


def test_fix_slope_locks_a_and_preserves_order(db, platt_file):
    """Pada sinyal TERBALIK, fit bebas menghasilkan a<0 (membalik confidence);
    fix_slope menahan a=1 sehingga urutan terjaga."""
    _seed(db, "double_chance", _inverted())

    free = cal.fit_platt_scaling(db, markets={"double_chance"}, merge=False)
    locked = cal.fit_platt_scaling(db, markets={"double_chance"}, merge=False,
                                   fix_slope=1.0)

    assert free["double_chance"]["a"] < 0            # fit bebas MEMBALIK
    assert locked["double_chance"]["a"] == 1.0       # dikunci
    # monotonik naik: conf lebih tinggi → hasil kalibrasi lebih tinggi
    b = locked["double_chance"]["b"]
    assert cal._sigmoid(1.0 * 0.70 + b) > cal._sigmoid(1.0 * 0.55 + b)


def test_below_min_samples_is_skipped(db, platt_file):
    _seed(db, "double_chance", _rising(n=cal._MIN_SAMPLES - 1))

    out = cal.fit_platt_scaling(db, markets={"double_chance"}, merge=True)

    assert out == {}
    assert not platt_file.exists() or "double_chance" not in json.loads(platt_file.read_text())


def test_default_behaviour_unchanged_for_all_markets(db, platt_file):
    """Tanpa `markets`, semua market yang cukup sampel tetap di-fit seperti dulu."""
    _seed(db, "double_chance", _rising(), start_id=0)
    _seed(db, "btts", _rising(), start_id=1000)

    out = cal.fit_platt_scaling(db)

    assert set(out) == {"double_chance", "btts"}
