"""Snapshot append-only saran Panel AI + evaluasinya.

Dua invariant yang dijaga di sini: snapshot tak pernah menimpa (buktinya berhenti
menggerus diri), dan evaluasi membuang saran yang lahir SETELAH kickoff.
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

from backend.models.database import AiPanelSuggestionSnapshot as Snap
from backend.models.database import Base, Match
from backend.tools import eval_ai_panel as ev


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


_KO = datetime(2026, 7, 20, 19, 0, 0)


def _finished(db, mid=1, hs=2, as_=1, league="Premier League"):
    m = Match(id=mid, league=league, home_team="H", away_team="A",
              match_date=_KO, status="finished", home_score=hs, away_score=as_)
    db.add(m)
    db.commit()
    return m


def _snap(db, *, mid=1, gen_offset_h=-3, market="over_under", sel="Over 2.5",
          bb_market="btts", bb_sel="Yes", **over):
    s = Snap(
        match_id=mid, signature="sig", generated_at=_KO + timedelta(hours=gen_offset_h),
        kickoff_at=_KO, market_type=market, selection=sel,
        bb_market=bb_market, bb_selection=bb_sel,
        odds=over.pop("odds", 1.9), edge_pp=over.pop("edge_pp", 4.0),
        edge_source=over.pop("edge_source", "pasar"), **over,
    )
    db.add(s)
    db.commit()
    return s


# ── Snapshot: append-only ────────────────────────────────────────────────────

def test_snapshot_is_append_only_not_overwritten(db):
    """Regenerasi menambah BARIS, bukan menimpa — inti dari fix ini."""
    _finished(db)
    _snap(db, gen_offset_h=-5, sel="Over 2.5")
    _snap(db, gen_offset_h=-1, sel="Under 2.5")

    rows = db.query(Snap).filter(Snap.match_id == 1).order_by(Snap.generated_at).all()
    assert len(rows) == 2
    assert [r.selection for r in rows] == ["Over 2.5", "Under 2.5"]


def test_service_writes_snapshot_on_generate(db, monkeypatch):
    """`generate_match_analysis` harus merekam snapshot, bukan hanya blob."""
    from backend.services import ai_analysis_service as svc

    m = _finished(db, mid=7)
    result = {
        "suggestion": {"market": "btts", "selection": "Yes", "odds": 1.8,
                       "edge_pp": 3.0, "edge_source": "pasar", "confidence_pct": 61},
        "signature": "abc", "generated_at": "2026-07-20T16:00:00+00:00",
    }
    svc._snapshot_suggestion(db, m, result, {"market": "over_under", "selection": "Over 2.5"},
                             is_nt=False)

    row = db.query(Snap).filter(Snap.match_id == 7).one()
    assert (row.market_type, row.selection, row.bb_market) == ("btts", "Yes", "over_under")
    assert row.kickoff_at == _KO          # kickoff disalin, tak bergantung baris matches


def test_snapshot_failure_is_non_fatal(db, monkeypatch):
    from backend.services import ai_analysis_service as svc

    m = _finished(db, mid=8)
    monkeypatch.setattr(db, "add", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))
    svc._snapshot_suggestion(db, m, {"suggestion": {}}, None, is_nt=False)   # tak boleh raise


# ── Leak guard ───────────────────────────────────────────────────────────────

def test_post_kickoff_suggestion_is_discarded(db):
    _finished(db)
    _snap(db, gen_offset_h=+2)          # dibuat 2 jam SETELAH kickoff

    rep = ev.run(db=db)

    assert rep["evaluated"] == 0
    assert rep["skipped"]["LEAKED_POST_KICKOFF"] == 1


def test_pre_kickoff_suggestion_is_evaluated(db):
    _finished(db, hs=2, as_=1)          # 3 gol → Over 2.5 BENAR
    _snap(db, gen_offset_h=-3, market="over_under", sel="Over 2.5")

    rep = ev.run(db=db)

    assert rep["evaluated"] == 1
    assert rep["panel"]["hit_rate"] == 1.0


def test_unfinished_match_is_skipped(db):
    db.add(Match(id=2, league="Premier League", home_team="H", away_team="A",
                 match_date=_KO, status="scheduled"))
    db.commit()
    _snap(db, mid=2)

    rep = ev.run(db=db)
    assert rep["evaluated"] == 0 and rep["skipped"]["MATCH_NOT_FINISHED"] == 1


# ── Evaluator produksi & konvensi push ───────────────────────────────────────

def test_uses_production_evaluator_semantics(db):
    """Pick salah harus dinilai salah oleh evaluator yang sama dgn AccuracyLog."""
    _finished(db, hs=0, as_=0)          # 0 gol → Over 2.5 SALAH
    _snap(db, market="over_under", sel="Over 2.5")

    rep = ev.run(db=db)
    assert rep["panel"]["hit_rate"] == 0.0


def test_push_is_excluded_from_denominator_not_counted_as_loss(db):
    """AH garis integer yang push → None → keluar dari penyebut."""
    _finished(db, hs=1, as_=1)          # AH Home 0.0 → push
    _snap(db, market="asian_handicap", sel="Home 0.00", bb_market=None, bb_sel=None)

    rep = ev.run(db=db)
    assert rep["panel"]["n"] == 0                 # penyebut kosong
    assert rep["panel"]["n_unevaluable"] == 1     # tapi tercatat, tak hilang


def test_no_suggestion_row_is_skipped_not_scored(db):
    _finished(db)
    _snap(db, market=None, sel=None)

    rep = ev.run(db=db)
    assert rep["evaluated"] == 0 and rep["skipped"]["NO_SUGGESTION"] == 1


# ── Perbandingan berpasangan ─────────────────────────────────────────────────

def test_head_to_head_only_counts_differing_picks(db):
    _finished(db, mid=1, hs=2, as_=1)   # 3 gol, BTTS Yes benar, Over 2.5 benar
    _snap(db, mid=1, market="over_under", sel="Over 2.5", bb_market="over_under",
          bb_sel="Over 2.5")            # pick SAMA → tak masuk head-to-head

    rep = ev.run(db=db)
    assert rep["head_to_head"]["n_diff_picks"] == 0
    assert rep["panel"]["hit_rate"] == 1.0
    assert rep["best_bet_paired"]["hit_rate"] == 1.0


def test_head_to_head_panel_win_recorded(db):
    _finished(db, mid=1, hs=3, as_=0)   # Over 2.5 benar; BTTS Yes SALAH
    _snap(db, mid=1, market="over_under", sel="Over 2.5", bb_market="btts", bb_sel="Yes")

    h = ev.run(db=db)["head_to_head"]
    assert (h["n_diff_picks"], h["panel_wins"], h["bb_wins"]) == (1, 1, 0)


def test_llm_vs_auto_selected_split(db):
    _finished(db, mid=1, hs=3, as_=0)
    _snap(db, mid=1, market="over_under", sel="Over 2.5", auto_selected=True)

    rep = ev.run(db=db)
    assert rep["auto_selected"]["n"] == 1
    assert rep["llm_selected"]["n"] == 0


# ── Legacy cache ─────────────────────────────────────────────────────────────

def test_legacy_cache_opt_in_and_labelled(db):
    m = _finished(db, mid=5, hs=3, as_=0)
    m.ai_analysis = json.dumps({
        "suggestion": {"market": "over_under", "selection": "Over 2.5"},
        "generated_at": (_KO - timedelta(hours=2)).isoformat(),
    })
    db.commit()

    off = ev.run(db=db)
    assert off["evaluated"] == 0                       # default: tak ikut

    on = ev.run(db=db, include_legacy=True)
    assert on["evaluated"] == 1
    assert on["details"][0]["source"] == ev.SOURCE_LEGACY


def test_suggestion_key_contract_is_market_not_market_type(db):
    """Guard bug nyata: snapshot/eval sempat membaca "market_type"/"pick" yang TIDAK
    ada di payload → market NULL, dan evaluasi melapor "tak ada saran" secara senyap."""
    from backend.services import ai_analysis_service as svc

    m = _finished(db, mid=9)
    svc._snapshot_suggestion(
        db, m,
        {"suggestion": {"market": "btts", "selection": "No"},
         "generated_at": "2026-07-20T16:00:00+00:00"},
        None, is_nt=False)

    row = db.query(Snap).filter(Snap.match_id == 9).one()
    assert (row.market_type, row.selection) == ("btts", "No")
