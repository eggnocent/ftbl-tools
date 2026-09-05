"""Read-only preflight by default; --apply creates a consistent SQLite backup first."""
from __future__ import annotations

import argparse
from contextlib import closing
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from backend.core.ou_evidence import entry_status, close_status, TIME_POLICY_VERSION
from backend.core.timeframes import utc_naive, wib_naive_to_utc_naive

VERSION = "20260905_ou_time_v2"


def _debug(raw):
    try:
        return json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}


def audit(conn):
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT e.*, m.match_date FROM ou_forward_evaluations e JOIN matches m ON m.id=e.match_id ORDER BY e.id").fetchall()
    changes = []
    for row in rows:
        item = dict(row)
        kickoff = datetime.fromisoformat(row["match_date"]) if row["match_date"] else None
        entry_debug, closing_debug = _debug(row["entry_debug_json"]), _debug(row["closing_debug_json"])
        # Stored per-contract timestamp is retained as evidence; never synthesise one.
        # Captured-at must be explicit. created_at cannot repair missing quote provenance.
        er = entry_status(kickoff, row["entry_snapshot_at"], entry_debug.get("captured_at"), entry_debug.get("market_state", "UNKNOWN"))
        cr = close_status(kickoff, row["closing_snapshot_at"], closing_debug.get("captured_at"), closing_debug.get("market_state", "UNKNOWN"))
        old = {k: row[k] for k in ("entry_status", "closing_status", "evidence_status")}
        new = dict(old)
        if old["entry_status"] == "VALID" and er != "VALID":
            new["entry_status"] = er
            if old["evidence_status"] == "ELIGIBLE":
                new["evidence_status"] = "INELIGIBLE"
        if old["closing_status"] == "VALID" and cr != "VALID":
            new["closing_status"] = cr
        changes.append({"id": row["id"], "match_id": row["match_id"], "old": old, "new": new,
                        "entry_reason": er, "closing_reason": cr, "changed": old != new,
                        "kickoff_wib": row["match_date"], "kickoff_utc": wib_naive_to_utc_naive(kickoff).isoformat() if kickoff else None,
                        "raw_entry_timestamp": row["entry_snapshot_at"], "raw_closing_timestamp": row["closing_snapshot_at"],
                        "entry_captured_at": entry_debug.get("captured_at"), "closing_captured_at": closing_debug.get("captured_at"),
                        "raw_entry_debug": item.get("entry_debug_json"), "raw_closing_debug": item.get("closing_debug_json"),
                        "time_policy_version": TIME_POLICY_VERSION})
    return changes


COLUMNS = {
    "predictions": {"model_probability": "REAL", "probability_policy_version": "TEXT"},
    "ou_forward_evaluations": {"probability_policy_version": "TEXT", "time_policy_version": "TEXT",
        "settlement_probabilities": "JSON", "replay_snapshot_id": "INTEGER REFERENCES ou_replay_snapshots(id)"},
}


def apply_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS ou_replay_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE RESTRICT,
        captured_at DATETIME NOT NULL, input_hash TEXT NOT NULL, code_hash TEXT NOT NULL,
        probability_policy_version TEXT NOT NULL, payload JSON NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_ou_replay_snapshots_match_id ON ou_replay_snapshots(match_id)")
    for table, columns in COLUMNS.items():
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, typedef in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typedef}")
    for operation in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS ou_replay_no_{operation.lower()} BEFORE {operation} ON ou_replay_snapshots
                         BEGIN SELECT RAISE(ABORT, 'immutable O/U replay snapshot'); END""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ou_time_evidence_audit (
        migration_version TEXT NOT NULL, evidence_id INTEGER NOT NULL, payload JSON NOT NULL,
        PRIMARY KEY (migration_version, evidence_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS ou_integrity_migrations (
        version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, backup_path TEXT NOT NULL)""")


def consistent_backup(database, backup, *, pages=2048, progress=None):
    # Keep one WAL read snapshot for the whole copy. Without BEGIN, concurrent
    # dev-server/cron writes can restart sqlite3_backup repeatedly on large DBs.
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        source.execute("SELECT count(*) FROM sqlite_master").fetchone()
        with closing(sqlite3.connect(backup)) as target:
            source.backup(target, pages=pages, progress=progress or (lambda *_: None))


def run(database: Path, *, apply=False, backup_dir: Path | None = None):
    database = database.resolve()
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as reader:
        reader.execute("BEGIN")
        changes = audit(reader)
    result = {"version": VERSION, "mode": "apply" if apply else "preflight", "rows_audited": len(changes),
              "rows_changed": sum(r["changed"] for r in changes),
              "invalidated_closes": sum(r["old"]["closing_status"] == "VALID" and r["new"]["closing_status"] != "VALID" for r in changes),
              "invalidated_entries": sum(r["old"]["entry_status"] == "VALID" and r["new"]["entry_status"] != "VALID" for r in changes),
              "audit": changes}
    if not apply:
        return result
    with sqlite3.connect(database, timeout=60) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='ou_integrity_migrations'").fetchone()
        if exists and conn.execute("SELECT 1 FROM ou_integrity_migrations WHERE version=?", (VERSION,)).fetchone():
            result["already_applied"] = True
            return result
        backups = (backup_dir or database.parent / "backups")
        backups.mkdir(parents=True, exist_ok=True)
        backup = backups / f"football_before_{VERSION}_{datetime.utcnow():%Y%m%dT%H%M%S%f}.db"
        consistent_backup(database, backup)
        conn.execute("BEGIN IMMEDIATE")
        # Re-audit under the write lock; don't apply a stale preflight against a live DB.
        changes = audit(conn)
        apply_schema(conn)
        for row in changes:
            conn.execute("INSERT INTO ou_time_evidence_audit VALUES (?,?,?)", (VERSION, row["id"], json.dumps(row)))
            new = row["new"]
            conn.execute("UPDATE ou_forward_evaluations SET entry_status=?, closing_status=?, evidence_status=?, time_policy_version=? WHERE id=?",
                         (new["entry_status"], new["closing_status"], new["evidence_status"], TIME_POLICY_VERSION, row["id"]))
        conn.execute("INSERT INTO ou_integrity_migrations VALUES (?,?,?)", (VERSION, datetime.utcnow().isoformat(), str(backup)))
        conn.commit()
        result.update(backup=str(backup), audit=changes, rows_audited=len(changes), rows_changed=sum(r["changed"] for r in changes),
                      invalidated_closes=sum(r["old"]["closing_status"] == "VALID" and r["new"]["closing_status"] != "VALID" for r in changes),
                      invalidated_entries=sum(r["old"]["entry_status"] == "VALID" and r["new"]["entry_status"] != "VALID" for r in changes))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("football.db"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run(args.database, apply=args.apply, backup_dir=args.backup_dir)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "audit"}, indent=2))


if __name__ == "__main__":
    main()
