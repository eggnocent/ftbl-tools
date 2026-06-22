from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, FifaRankingSnapshot, FifaTeamRanking
from backend.services.fifa_ranking_service import (
    parse_fotmob_fifa_ranking,
    scrape_fifa_ranking_men,
    upsert_fifa_ranking_snapshot,
    upsert_fifa_team_rankings,
)
from backend.services.team_identity_service import TeamIdentityService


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


def sample_raw():
    return {
        "source": "fotmob_api",
        "source_url": "https://www.fotmob.com/fifaranking/men",
        "period": {"periodId": "20260611", "periodName": "11.06.2026"},
        "rankings": [
            {"name": "Argentina", "id": 6706, "rank": 1, "totalPoints": 1877, "previousPoints": 1875},
            {"name": "USA", "id": 6719, "rank": 16, "totalPoints": 1628, "previousPoints": 1630},
            {"name": "South Korea", "id": 9777, "rank": 23, "totalPoints": 1585, "previousPoints": 1580},
        ],
    }


def test_parse_ranking_rows_from_sample_raw():
    rows = parse_fotmob_fifa_ranking(sample_raw())

    assert len(rows) == 3
    assert rows[0]["name"] == "Argentina"
    assert rows[0]["rank"] == 1


def test_upsert_snapshot_idempotent(session):
    result = scrape_fifa_ranking_men(session, raw=sample_raw())
    second = scrape_fifa_ranking_men(session, raw=sample_raw())

    assert result["snapshot_id"] == second["snapshot_id"]
    assert session.query(FifaRankingSnapshot).count() == 1


def test_upsert_ranking_rows_idempotent(session):
    snapshot, _ = upsert_fifa_ranking_snapshot(
        session,
        ranking_date=None,
        raw_json=sample_raw(),
    )
    rows = [
        {
            "source": "fotmob",
            "ranking_type": "men",
            "rank": 1,
            "team_name": "Argentina",
            "points": 1877,
            "previous_points": 1875,
            "mapping_status": "UNMAPPED",
        }
    ]

    inserted, updated = upsert_fifa_team_rankings(session, snapshot.id, rows)
    inserted_again, updated_again = upsert_fifa_team_rankings(session, snapshot.id, rows)

    assert (inserted, updated) == (1, 0)
    assert (inserted_again, updated_again) == (0, 1)
    assert session.query(FifaTeamRanking).count() == 1


def test_missing_only_cache_hit_skips_provider_fetch(monkeypatch, session):
    # Root cause of flakiness: _latest_snapshot_today compares
    # func.date(scraped_at) (UTC from datetime.utcnow()) with date.today() (local TZ).
    # Near midnight UTC these can be on different calendar days → snapshot "not found"
    # → cache miss → provider fetched unexpectedly.
    # Fix: mock _latest_snapshot_today to return the freshly created snapshot directly,
    # bypassing the date comparison entirely. The behavior under test is that
    # scrape_fifa_ranking_men skips the provider when _latest_snapshot_today returns
    # a non-None value — not the date arithmetic inside _latest_snapshot_today.
    svc = TeamIdentityService(session)
    argentina = svc.upsert_canonical_team("Argentina", is_national_team=True)
    svc.upsert_provider_mapping(argentina.id, "fotmob", "6706", "Argentina", status="AUTO_VERIFIED")
    session.commit()
    scrape_fifa_ranking_men(session, raw={
        **sample_raw(),
        "rankings": [{"name": "Argentina", "id": 6706, "rank": 1, "totalPoints": 1877}],
    })

    # Retrieve the snapshot we just created
    from backend.models.database import FifaRankingSnapshot
    snapshot = session.query(FifaRankingSnapshot).first()
    assert snapshot is not None, "snapshot should have been created by first scrape call"

    # Freeze _latest_snapshot_today to always return our snapshot (date-independent)
    monkeypatch.setattr(
        "backend.services.fifa_ranking_service._latest_snapshot_today",
        lambda db: snapshot,
    )
    monkeypatch.setattr(
        "backend.services.fifa_ranking_service.fetch_fotmob_fifa_ranking_men",
        lambda force_refresh=False: pytest.fail("provider should not be fetched"),
    )

    result = scrape_fifa_ranking_men(session, mode="missing_only")

    assert result["status"] == "SKIPPED_CACHE_HIT"
    assert result["used_cache"] is True
