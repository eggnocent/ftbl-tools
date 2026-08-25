from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, TeamCanonical, TeamProviderId, TeamStats
from backend.tools import fix_tier_a_identity_aliases as fixes


def test_apply_repairs_wrong_stats_id_and_merges_verified_duplicate(monkeypatch) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    db.add_all([
        TeamCanonical(id=1, canonical_name="Barcelona", country="Spain", status="ACTIVE"),
        TeamCanonical(id=2, canonical_name="Barcelona SC", country="Ecuador", status="ACTIVE"),
        TeamCanonical(id=3, canonical_name="Royal Charleroi SC", country="Belgium", status="ACTIVE"),
        TeamCanonical(id=4, canonical_name="RC Sporting Charleroi", country="Belgium", status="ACTIVE"),
    ])
    db.add(TeamProviderId(
        canonical_team_id=4,
        provider="sofascore",
        provider_team_id="2898",
        provider_team_name="RC Sporting Charleroi",
        status="AUTO_VERIFIED",
    ))
    barcelona = TeamStats(
        team_name="Barcelona",
        league="La Liga",
        season="2025-2026",
        canonical_team_id=2,
    )
    unlinked_barcelona = TeamStats(
        team_name="Barcelona",
        league="La Liga",
        season="2026-2027",
        canonical_team_id=None,
    )
    charleroi = TeamStats(
        team_name="RC Sporting Charleroi",
        league="Pro League",
        season="2025-2026",
        canonical_team_id=4,
    )
    db.add_all([barcelona, unlinked_barcelona, charleroi])
    db.commit()
    barcelona_id = int(barcelona.id)
    unlinked_barcelona_id = int(unlinked_barcelona.id)
    charleroi_id = int(charleroi.id)

    monkeypatch.setattr(fixes, "SessionLocal", lambda: db)
    monkeypatch.setattr(fixes, "init_db", lambda: None)
    monkeypatch.setattr(fixes, "PROMOTE_PROVIDER_ROWS", ())
    monkeypatch.setattr(fixes, "UPSERT_PROVIDER_ROWS", ())
    monkeypatch.setattr(fixes, "FORCE_REASSIGN_PROVIDER_ROWS", ())
    monkeypatch.setattr(fixes, "MERGE_PAIRS", (
        (3, 4, "Royal Charleroi SC <- RC Sporting Charleroi duplicate"),
    ))
    monkeypatch.setattr(fixes, "TEAM_STATS_CANONICAL_FIXES", (
        ("La Liga", "Barcelona", 1, "FC Barcelona, not Barcelona SC"),
    ))

    result = fixes.run(apply=True)

    assert db.get(TeamStats, barcelona_id).canonical_team_id == 1
    assert db.get(TeamStats, unlinked_barcelona_id).canonical_team_id == 1
    assert db.get(TeamStats, charleroi_id).canonical_team_id == 3
    assert db.get(TeamCanonical, 4).status == "MERGED"
    assert db.query(TeamProviderId).one().canonical_team_id == 3
    assert result["stats"]["team_stats_fixed"] == 2

    db.close()
    engine.dispose()
