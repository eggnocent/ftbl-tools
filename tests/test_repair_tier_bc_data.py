from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    TeamCanonical,
    TeamProviderId,
    TeamStats,
    TeamXgEstimate,
)
from backend.services.team_stat_ingestion_service import persist_sofascore_snapshots
from backend.tools.repair_tier_a_identity import RepairSafetyError
from backend.tools.repair_tier_bc_data import run_repair


def _contaminated_database(path) -> None:
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(TeamCanonical(id=44, canonical_name="Persija Jakarta"))
    db.add(TeamProviderId(
        canonical_team_id=44,
        provider="sofascore",
        provider_team_id="4044",
        provider_team_name="Persija Jakarta",
        league_key="idn.1",
        season_key="2025-2026",
        status="AUTO_VERIFIED",
        source="test",
    ))
    first = TeamStats(
        team_name="Persija",
        canonical_team_id=None,
        sofascore_team_id=4044,
        league="Liga 1",
        season="2026",
        matches_played=20,
        avg_goals_for=1.5,
        avg_goals_against=1.0,
        avg_possession=55.0,
        sc_big_chances_pm=1.8,
    )
    second = TeamStats(
        team_name="Persija Jakarta",
        canonical_team_id=44,
        sofascore_team_id=4044,
        league="Liga 1",
        season="2026",
        matches_played=20,
        avg_goals_for=1.5,
        avg_goals_against=1.0,
        avg_possession=55.0,
        sc_big_chances_pm=1.8,
    )
    db.add_all([first, second])
    db.flush()
    db.add(TeamXgEstimate(
        team_stats_id=first.id,
        league="Liga 1",
        season="2026",
        team_name="Persija",
        sofascore_team_id=4044,
        xg_per_match=1.4,
        xga_per_match=1.1,
        source="test",
        confidence_haircut=0.1,
        model_version="repair-test-v1",
        training_cutoff_season="2024",
        training_rows=100,
        provenance_json={"test": True},
    ))
    persist_sofascore_snapshots(
        db,
        [{
            "sofascore_team_id": 4044,
            "sofascore_team_name": "Persija Jakarta",
            "season_name": "25/26",
            "matches_played": 20,
            "avg_goals_for": 1.5,
            "avg_goals_against": 1.0,
            "avg_possession": 55.0,
            "sc_big_chances_pm": 1.8,
            "_expected_team_count": 1,
            "_verified_nonparticipant_count": 0,
            "_unresolved_absent_count": 0,
            "_unavailable_team_count": 0,
        }],
        league="Liga 1",
        season="2025-2026",
        ingestion_run_id="sofascore:liga1:repair-test",
        available_at=datetime(2026, 6, 1, 12, 0),
    )
    db.commit()
    db.close()
    engine.dispose()


def test_dry_run_plans_evidence_backed_season_identity_and_duplicate_repairs(tmp_path) -> None:
    database = tmp_path / "football.db"
    _contaminated_database(database)

    result = run_repair(database_path=database)

    planned = result["planned"]
    assert result["mode"] == "dry-run"
    assert len(planned["season_changes"]) == 2
    assert {item["to"] for item in planned["season_changes"]} == {"2025-2026"}
    assert len(planned["identity_changes"]) == 1
    assert planned["identity_changes"][0]["to"] == 44
    assert len(planned["duplicate_merges"]) == 1
    assert planned["blockers"] == []
    assert planned["warnings"] == []

    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    assert db.query(TeamStats).count() == 2
    assert {row.season for row in db.query(TeamStats).all()} == {"2026"}
    db.close()
    engine.dispose()


def test_apply_requires_explicit_stopped_backend_acknowledgement(tmp_path) -> None:
    database = tmp_path / "football.db"
    _contaminated_database(database)

    with pytest.raises(RepairSafetyError, match="stopped confirmation"):
        run_repair(
            database_path=database,
            apply=True,
            backup_path=tmp_path / "backup.db",
            report_path=tmp_path / "report.json",
            backend_probe=lambda: False,
        )


def test_apply_creates_backup_report_and_repairs_atomically(tmp_path) -> None:
    database = tmp_path / "football.db"
    backup = tmp_path / "backup.db"
    report = tmp_path / "report.json"
    _contaminated_database(database)

    result = run_repair(
        database_path=database,
        apply=True,
        backup_path=backup,
        report_path=report,
        confirm_backend_stopped=True,
        backend_probe=lambda: False,
    )

    assert result["mode"] == "apply"
    assert result["integrity"] == "ok"
    assert backup.is_file()
    assert report.is_file()
    assert result["after"]["season_changes"] == []
    assert result["after"]["identity_changes"] == []
    assert result["after"]["duplicate_merges"] == []

    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    rows = db.query(TeamStats).all()
    assert len(rows) == 1
    assert rows[0].season == "2025-2026"
    assert rows[0].canonical_team_id == 44
    assert rows[0].avg_possession == 55.0
    assert rows[0].sc_big_chances_pm == 1.8
    estimate = db.query(TeamXgEstimate).one()
    assert estimate.team_stats_id == rows[0].id
    assert estimate.season == "2025-2026"
    db.close()
    engine.dispose()
