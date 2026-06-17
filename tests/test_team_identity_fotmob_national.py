from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, TeamProviderId
from backend.services.team_identity_service import TeamIdentityService
from backend.tools.backfill_team_identity_from_fotmob_national_teams import backfill


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def _write_config(tmp_path, rows):
    path = tmp_path / "fotmob_nt.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_argentina_fotmob_id_maps_to_canonical_argentina(session, tmp_path):
    cfg = _write_config(tmp_path, [{
        "canonical_name": "Argentina",
        "fotmob_team_id": "6706",
        "fotmob_team_name": "Argentina",
        "aliases": ["Argentina"],
        "status": "MANUAL_APPROVED",
    }])

    result = backfill(cfg, db=session)

    mapping = session.query(TeamProviderId).filter_by(provider="fotmob", provider_team_id="6706").one()
    assert result["provider_mappings"]["MANUAL_APPROVED"] == 1
    assert mapping.status == "MANUAL_APPROVED"


def test_usa_united_states_resolve_same_canonical(session, tmp_path):
    svc = TeamIdentityService(session)
    team = svc.upsert_canonical_team("United States", country="United States", is_national_team=True)
    svc.upsert_alias(team.id, "United States")
    session.commit()
    cfg = _write_config(tmp_path, [{
        "canonical_name": "United States",
        "fotmob_team_id": "6713",
        "fotmob_team_name": "USA",
        "aliases": ["United States", "USA"],
        "status": "MANUAL_APPROVED",
    }])

    backfill(cfg, db=session)

    mapping = session.query(TeamProviderId).filter_by(provider="fotmob", provider_team_id="6713").one()
    assert mapping.canonical_team_id == team.id


def test_south_korea_korea_republic_resolve_same_canonical(session, tmp_path):
    cfg = _write_config(tmp_path, [{
        "canonical_name": "South Korea",
        "fotmob_team_id": "7804",
        "fotmob_team_name": "South Korea",
        "aliases": ["South Korea", "Korea Republic"],
        "status": "MANUAL_APPROVED",
    }])

    backfill(cfg, db=session)
    svc = TeamIdentityService(session)

    a = svc.resolve_team_by_name("fotmob", "South Korea", is_national_team=True)[0]
    b = svc.resolve_team_by_name("fotmob", "Korea Republic", is_national_team=True)[0]
    assert a.canonical_team_id == b.canonical_team_id


def test_turkey_variants_resolve_same_canonical(session, tmp_path):
    cfg = _write_config(tmp_path, [{
        "canonical_name": "Turkey",
        "fotmob_team_id": "6595",
        "fotmob_team_name": "Turkiye",
        "aliases": ["Turkey", "Turkiye", "Türkiye"],
        "status": "MANUAL_APPROVED",
    }])

    backfill(cfg, db=session)
    svc = TeamIdentityService(session)

    ids = {
        svc.resolve_team_by_name("fotmob", name, is_national_team=True)[0].canonical_team_id
        for name in ("Turkey", "Turkiye", "Türkiye")
    }
    assert len(ids) == 1


def test_fuzzy_only_config_mapping_stays_candidate(session, tmp_path):
    svc = TeamIdentityService(session)
    svc.upsert_canonical_team("Argentina", is_national_team=True)
    session.commit()
    cfg = _write_config(tmp_path, [{
        "canonical_name": "Argentna",
        "fotmob_team_id": "x1",
        "fotmob_team_name": "Argentna",
        "aliases": ["Argentna"],
        "status": "CANDIDATE",
    }])

    backfill(cfg, db=session)

    mapping = session.query(TeamProviderId).filter_by(provider="fotmob", provider_team_id="x1").one()
    assert mapping.status == "CANDIDATE"

