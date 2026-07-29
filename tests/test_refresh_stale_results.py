"""Tool refresh hasil match basi: dry-run default, tak pernah INSERT, alias aman.

`fetch` di-inject sehingga nol jaringan.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.models.database import Base, Match, Prediction
from backend.tools import refresh_stale_results as rsr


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


_TODAY = rsr._wib_midnight_today()


def _match(db, *, mid, league, espn_id, days_ago, home="A FC", away="B FC",
           status="scheduled", hs=None, as_=None):
    m = Match(
        id=mid, league=league, sofascore_id=espn_id,
        home_team=home, away_team=away,
        match_date=_TODAY - timedelta(days=days_ago),
        status=status, home_score=hs, away_score=as_,
    )
    db.add(m)
    db.commit()
    return m


def _event(espn_id, *, home="A FC", away="B FC", hs=2, as_=1, match_date=None):
    return {
        "espn_id": espn_id, "home_team": home, "away_team": away,
        "home_score": hs, "away_score": as_, "status": "finished",
        "match_date": match_date,
    }


def _fetch_of(mapping):
    """fetch(league, days_back) -> events; merekam panggilan ke .calls."""
    calls = []

    def _fetch(league, days_back):
        calls.append((league, days_back))
        return mapping.get(league, [])

    _fetch.calls = calls
    return _fetch


# ── dry-run / apply ──────────────────────────────────────────────────────────

def test_dry_run_does_not_write(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    _match(db, mid=2, league="J1 League", espn_id="402", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("401"), _event("402")]})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["would_update"] == 2
    assert rep["updated"] == 0
    for m in db.query(Match).all():
        assert m.status == "scheduled" and m.home_score is None


def test_apply_updates_only_stale_rows(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    # baris yang SUDAH finished dan juga dikembalikan stub → wajib tak tersentuh
    _match(db, mid=2, league="J1 League", espn_id="402", days_ago=4,
           status="finished", hs=0, as_=0)
    fetch = _fetch_of({"J1 League": [_event("401", hs=2, as_=1),
                                     _event("402", hs=9, as_=9)]})

    rep = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)

    assert rep["updated"] == 1
    assert (db.query(Match).get(1).status, db.query(Match).get(1).home_score) == ("finished", 2)
    kept = db.query(Match).get(2)
    assert (kept.home_score, kept.away_score) == (0, 0)


def test_rerun_is_idempotent(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("401")]})

    rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)
    second = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)

    assert second["stale_total"] == 0 and second["would_update"] == 0


# ── window per liga ──────────────────────────────────────────────────────────

def test_days_back_derived_per_league_with_pad_and_cap(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    _match(db, mid=2, league="Eredivisie", espn_id="501", days_ago=120)
    fetch = _fetch_of({})

    rsr.run(db=db, fetch=fetch, apply=False, pad_days=2, max_days=30)

    got = dict(fetch.calls)
    assert got["J1 League"] == 5            # 3 + pad 2
    assert got["Eredivisie"] == 30          # 122 di-clamp ke max_days


# ── alias & slug ─────────────────────────────────────────────────────────────

def test_alias_label_is_the_db_label(db):
    """`mex.1` punya dua nama; scrape harus pakai label DB, dan `league` tak ditulis."""
    _match(db, mid=1, league="Mexican Liga BBVA MX", espn_id="401", days_ago=3)
    fetch = _fetch_of({"Mexican Liga BBVA MX": [_event("401")]})

    rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)

    assert [c[0] for c in fetch.calls] == ["Mexican Liga BBVA MX"]
    assert db.query(Match).get(1).league == "Mexican Liga BBVA MX"


def test_nt_competition_resolves_even_though_not_in_LEAGUES(db):
    """FIFA Friendlies hanya ada di NT_COMPETITIONS — harus tetap ter-scrape."""
    from backend.scraper.espn import LEAGUES

    assert "FIFA Friendlies" not in LEAGUES        # premis yang menjaga test ini jujur
    _match(db, mid=1, league="FIFA Friendlies", espn_id="401", days_ago=100)
    fetch = _fetch_of({"FIFA Friendlies": [_event("401")]})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["leagues"][0]["status"] == rsr.LEAGUE_OK
    assert rep["would_update"] == 1


def test_league_without_slug_is_reported_not_silent(db):
    _match(db, mid=1, league="Made Up League", espn_id="401", days_ago=3)
    fetch = _fetch_of({})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["leagues"][0]["status"] == rsr.LEAGUE_NO_SLUG
    assert fetch.calls == []                      # tak boleh buang request
    assert rep["rows"][0]["code"] == rsr.ROW_NO_RESULT


def test_zero_events_flagged_as_league_empty(db):
    _match(db, mid=1, league="Colombian Primera B", espn_id="401", days_ago=3)
    fetch = _fetch_of({})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["leagues"][0]["status"] == rsr.LEAGUE_EMPTY


# ── guard ────────────────────────────────────────────────────────────────────

def test_finished_without_scores_is_skipped(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("401", hs=None, as_=None)]})

    rep = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)

    assert rep["updated"] == 0
    assert db.query(Match).get(1).status == "scheduled"
    assert rep["rows"][0]["code"] == rsr.ROW_NO_SCORE


def test_no_rows_inserted_for_unknown_espn_events(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("401"), _event("999", home="X", away="Y")]})
    before = db.query(Match).count()

    rep = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)

    assert db.query(Match).count() == before      # tool TAK PERNAH insert
    assert rep["leagues"][0]["not_in_db"] == 1


def test_unresolved_row_reported(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("999")]})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["still_unresolved"] == 1
    assert any(r["code"] == rsr.ROW_NO_RESULT for r in rep["rows"])


# ── link-by-teams ────────────────────────────────────────────────────────────

def test_link_by_teams_default_off(db):
    """Baris ber-id Sofascore (bukan ESPN) tak boleh ditautkan tanpa opt-in."""
    when = _TODAY - timedelta(days=3)
    _match(db, mid=1, league="Championship", espn_id="15340573", days_ago=3,
           home="H FC", away="A FC")
    ev = _event("745032", home="H FC", away="A FC", match_date=when)
    fetch = _fetch_of({"Championship": [ev]})

    off = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)
    assert off["updated"] == 0
    assert db.query(Match).get(1).sofascore_id == "15340573"

    on = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False, link_by_teams=True)
    assert on["updated"] == 1
    assert db.query(Match).get(1).sofascore_id == "745032"


def test_link_by_teams_collision_is_guarded(db):
    """`matches.sofascore_id` UNIQUE — kolisi harus menolak BARIS, bukan batch."""
    when = _TODAY - timedelta(days=3)
    _match(db, mid=1, league="Championship", espn_id="15340573", days_ago=3,
           home="H FC", away="A FC")
    _match(db, mid=2, league="Championship", espn_id="745032", days_ago=9,
           home="Q FC", away="R FC", status="finished", hs=1, as_=1)
    ev = _event("745032", home="H FC", away="A FC", match_date=when)
    fetch = _fetch_of({"Championship": [ev]})

    rep = rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False, link_by_teams=True)

    assert rep["updated"] == 0
    assert db.query(Match).get(1).sofascore_id == "15340573"
    assert any(r["code"] == rsr.ROW_COLLISION for r in rep["rows"])


# ── check_accuracy ───────────────────────────────────────────────────────────

def test_check_accuracy_only_on_apply(db, monkeypatch):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    fetch = _fetch_of({"J1 League": [_event("401")]})
    seen = []
    monkeypatch.setattr(rsr, "_run_check_accuracy", lambda _db: seen.append(1) or {"ok": 1})

    rsr.run(db=db, fetch=fetch, apply=False)
    assert seen == []                                        # dry-run tak pernah

    rsr.run(db=db, fetch=fetch, apply=True, check_accuracy=False)
    assert seen == []                                        # opt-out dihormati

    _match(db, mid=2, league="J1 League", espn_id="402", days_ago=3)
    fetch2 = _fetch_of({"J1 League": [_event("402")]})
    rsr.run(db=db, fetch=fetch2, apply=True, check_accuracy=True)
    assert seen == [1]


def test_predictions_affected_counted_for_dry_run(db):
    _match(db, mid=1, league="J1 League", espn_id="401", days_ago=3)
    db.add(Prediction(match_id=1, prediction_type="1x2", prediction_value="Home",
                      confidence=0.6))
    db.commit()
    fetch = _fetch_of({"J1 League": [_event("401")]})

    rep = rsr.run(db=db, fetch=fetch, apply=False)

    assert rep["predictions_affected"] == {"matches": 1, "predictions": 1}
