from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import (
    Base,
    ScrapeJob,
    TeamCanonical,
    TeamProviderId,
    TeamStats,
)
from backend.tools import repair_tier_a_identity as repair


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "football-test.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    teams = {
        899: "Le Havre legacy",
        1586: "Le Havre",
        400: "Auxerre legacy",
        1587: "Auxerre",
        2362: "Pari NN legacy",
        1031: "Pari Nizhny Novgorod",
        2343: "Charleroi legacy A",
        1258: "Charleroi legacy B",
        1627: "Royal Charleroi SC",
        1186: "Royal Antwerp legacy A",
        2342: "Royal Antwerp legacy B",
        1632: "Royal Antwerp FC",
    }
    for team_id, name in teams.items():
        db.add(TeamCanonical(
            id=team_id,
            canonical_name=name,
            status="MERGED" if team_id in {899, 400, 2362, 2343, 1258} else "ACTIVE",
        ))
    db.flush()
    db.add_all([
        TeamProviderId(
            canonical_team_id=1627,
            provider="sofascore",
            provider_team_id="2889",
            provider_team_name="Royal Charleroi SC",
            status="AUTO_VERIFIED",
        ),
        TeamProviderId(
            canonical_team_id=1627,
            provider="sofascore",
            provider_team_id="2898",
            provider_team_name="RC Sporting Charleroi",
            status="AUTO_VERIFIED",
        ),
        TeamProviderId(
            canonical_team_id=1632,
            provider="whoscored",
            provider_team_id="752",
            provider_team_name="Antwerp",
            status="AUTO_VERIFIED",
        ),
        TeamProviderId(
            canonical_team_id=1627,
            provider="whoscored",
            provider_team_id="260",
            provider_team_name="Charleroi",
            status="AUTO_VERIFIED",
        ),
    ])
    db.add_all([
        TeamStats(
            id=1,
            team_name="Royal Charleroi SC",
            canonical_team_id=1627,
            sofascore_team_id=2889,
            league="Pro League",
            season="2026-2027",
            xg_per_match=9.9,
            sc_xg_per_match=1.82,
            ws_xg_per_match=1.30,
            ws_xga_per_match=1.40,
        ),
        TeamStats(
            id=2,
            team_name="Royal Antwerp FC",
            canonical_team_id=1632,
            league="Pro League",
            season="2026-2027",
            xg_per_match=1.50,
            ws_xg_per_match=1.10,
            ws_xga_per_match=1.20,
        ),
        TeamStats(
            id=3,
            team_name="RC Sporting Charleroi",
            canonical_team_id=1627,
            sofascore_team_id=2898,
            league="Pro League",
            season="2026-2027",
            xg_per_match=1.20,
            sc_xg_per_match=2.16,
            ws_xg_per_match=1.30,
            ws_xga_per_match=1.40,
        ),
    ])
    db.commit()
    db.close()
    engine.dispose()
    return path


def _run_apply(database, tmp_path, suffix="one"):
    return repair.run_repair(
        database_path=database,
        apply=True,
        backup_path=tmp_path / f"backup-{suffix}.db",
        report_path=tmp_path / f"report-{suffix}.json",
        confirm_backend_stopped=True,
        backend_probe=lambda: False,
    )


def test_dry_run_is_default_and_writes_nothing(database):
    result = repair.run_repair(database_path=database)

    assert result["mode"] == "dry-run"
    assert result["planned"]["provider_reassignments"] == 1
    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    try:
        mapping = db.query(TeamProviderId).filter_by(
            provider="sofascore",
            provider_team_id="2889",
        ).one()
        assert mapping.canonical_team_id == 1627
        assert db.get(TeamCanonical, 899).merged_into_canonical_id is None
        assert db.query(TeamStats).count() == 3
    finally:
        db.close()
        engine.dispose()


def test_apply_requires_stopped_confirmation_backup_and_report(database, tmp_path):
    with pytest.raises(repair.RepairSafetyError, match="backend stopped"):
        repair.run_repair(
            database_path=database,
            apply=True,
            backup_path=tmp_path / "backup.db",
            report_path=tmp_path / "report.json",
            backend_probe=lambda: False,
        )


def test_apply_backs_up_repairs_sources_and_writes_before_after_report(database, tmp_path):
    backup = tmp_path / "backup.db"
    report = tmp_path / "report.json"
    result = repair.run_repair(
        database_path=database,
        apply=True,
        backup_path=backup,
        report_path=report,
        confirm_backend_stopped=True,
        backend_probe=lambda: False,
    )

    assert backup.exists()
    assert len(result["backup"]["sha256"]) == 64
    payload = json.loads(report.read_text())
    assert payload["before"]["integrity"] == "ok"
    assert payload["after"]["integrity"] == "ok"
    assert any(row["id"] == 1 for row in payload["before"]["target_team_stats"])

    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    try:
        for loser, survivor in repair.REVIEWED_REDIRECTS:
            row = db.get(TeamCanonical, loser)
            assert row.status == "MERGED"
            assert row.merged_into_canonical_id == survivor
        ownership = {
            (row.provider, row.provider_team_id): row.canonical_team_id
            for row in db.query(TeamProviderId).all()
        }
        assert ownership[("sofascore", "2889")] == 1632
        assert ownership[("sofascore", "2898")] == 1627
        assert ownership[("whoscored", "752")] == 1632
        assert ownership[("whoscored", "260")] == 1627

        rows = db.query(TeamStats).order_by(TeamStats.canonical_team_id).all()
        assert len(rows) == 2
        by_team = {row.canonical_team_id: row for row in rows}
        assert by_team[1632].sc_xg_per_match == pytest.approx(1.82)
        assert by_team[1632].ws_xg_per_match == pytest.approx(1.10)
        assert by_team[1632].xg_per_match == pytest.approx(1.50)
        assert by_team[1627].sc_xg_per_match == pytest.approx(2.16)
        assert by_team[1627].ws_xg_per_match == pytest.approx(1.30)
    finally:
        db.close()
        engine.dispose()


def test_apply_is_idempotent(database, tmp_path):
    _run_apply(database, tmp_path, "first")
    second = _run_apply(database, tmp_path, "second")

    assert second["changes"]["provider_reassignments"] == 0
    assert second["changes"]["redirects"] == 0
    assert second["changes"]["deleted_team_stats"] == 0


def test_active_tier_a_job_blocks_apply_before_backup(database, tmp_path):
    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    db.add(ScrapeJob(
        job_type="TIER_A_TEAM_STATS",
        scope_type="all",
        scope_key="whoscored-tier-a",
        status="RUNNING",
    ))
    db.commit()
    db.close()
    engine.dispose()
    backup = tmp_path / "blocked.db"

    with pytest.raises(repair.RepairSafetyError, match="active Tier A"):
        repair.run_repair(
            database_path=database,
            apply=True,
            backup_path=backup,
            report_path=tmp_path / "blocked.json",
            confirm_backend_stopped=True,
            backend_probe=lambda: False,
        )
    assert not backup.exists()


def test_backup_failure_leaves_database_unchanged(database, tmp_path, monkeypatch):
    def fail_backup(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(repair, "_create_backup", fail_backup)
    with pytest.raises(repair.RepairSafetyError, match="backup failed"):
        _run_apply(database, tmp_path, "failed")

    engine = create_engine(f"sqlite:///{database}")
    db = sessionmaker(bind=engine)()
    try:
        assert db.get(TeamCanonical, 899).merged_into_canonical_id is None
        assert db.query(TeamProviderId).filter_by(
            provider="sofascore",
            provider_team_id="2889",
        ).one().canonical_team_id == 1627
    finally:
        db.close()
        engine.dispose()
