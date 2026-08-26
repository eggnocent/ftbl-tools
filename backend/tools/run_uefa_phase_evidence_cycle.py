"""Run one locked, idempotent UEFA Phase-5 evidence and safety cycle."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.services.uefa_phase_evidence_service import (
    run_uefa_phase_evidence_cycle,
)


class EvidenceCycleLocked(RuntimeError):
    pass


@contextmanager
def evidence_cycle_lock(path: str | Path) -> Iterator[None]:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = target.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise EvidenceCycleLocked(
                f"UEFA evidence cycle already running: {target}"
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="football.db")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--bootstrap-samples", type=int, default=2000)
    parser.add_argument("--lock-file", default=".locks/uefa-phase-evidence.lock")
    args = parser.parse_args(argv)
    engine = create_engine(f"sqlite:///{Path(args.db).expanduser().resolve()}")
    db = sessionmaker(bind=engine)()
    try:
        try:
            with evidence_cycle_lock(args.lock_file):
                result = run_uefa_phase_evidence_cycle(
                    db,
                    apply=args.apply,
                    bootstrap_samples=args.bootstrap_samples,
                )
        except EvidenceCycleLocked as exc:
            print(json.dumps({
                "status": "LOCKED", "error": str(exc), "retryable": True,
            }, indent=2, sort_keys=True))
            return 3
    finally:
        db.close()
        engine.dispose()
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0 if result.get("status") == "FULL_READY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
