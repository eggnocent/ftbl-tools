"""Fetch/cache Sofa UEFA history and fit the frozen phase-policy artifact.

Dry-run is the default.  ``--write-artifact`` is explicit and only succeeds
when the fixed chronological holdout gates grant production authority.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from backend.core.prediction.uefa_phase_fit import (
    HOLDOUT_SEASON,
    TRAINING_SEASON,
    fit_uefa_phase_artifact,
    reconstruct_sofascore_rows,
)
from backend.core.prediction.uefa_phase_policy import DEFAULT_ARTIFACT_PATH
from backend.scraper.sofascore_http import api_get, make_session


_TOURNAMENTS = {"UCL": 7, "UEL": 679, "UECL": 17015}


def _season_id(session, tournament_id: int, season_key: str) -> int:
    payload = api_get(session, f"/unique-tournament/{tournament_id}/seasons") or {}
    target = season_key.replace("-20", "/")
    for season in payload.get("seasons") or ():
        name = str(season.get("name") or season.get("year") or "")
        if season_key in name or target in name or target[-5:] in name:
            return int(season["id"])
    raise RuntimeError(f"SOFASCORE_SEASON_NOT_FOUND:{tournament_id}:{season_key}")


def fetch_collections(
    *, seasons: tuple[str, ...] = (TRAINING_SEASON, HOLDOUT_SEASON),
) -> list[dict[str, Any]]:
    session = make_session()
    collections: list[dict[str, Any]] = []
    for competition, tournament_id in _TOURNAMENTS.items():
        for season_key in seasons:
            season_id = _season_id(session, tournament_id, season_key)
            events: list[dict[str, Any]] = []
            page = 0
            while True:
                payload = api_get(
                    session,
                    f"/unique-tournament/{tournament_id}/season/{season_id}/events/last/{page}",
                )
                if payload is None:
                    raise RuntimeError(
                        f"SOFASCORE_EVENTS_UNAVAILABLE:{competition}:{season_key}:{page}"
                    )
                events.extend(payload.get("events") or ())
                if not payload.get("hasNextPage"):
                    break
                page += 1
            collections.append({
                "competition_code": competition,
                "season_key": season_key,
                "provider_tournament_id": tournament_id,
                "provider_season_id": season_id,
                "events": events,
            })
    return collections


def _read_cache(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    collections = payload.get("collections") if isinstance(payload, dict) else payload
    if not isinstance(collections, list):
        raise ValueError("UEFA_PHASE_CACHE_COLLECTIONS_REQUIRED")
    return collections


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default=".cache/uefa_phase_sofascore_2024_2026.json")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--write-artifact", action="store_true")
    parser.add_argument("--artifact", default=str(DEFAULT_ARTIFACT_PATH))
    args = parser.parse_args(argv)
    cache = Path(args.cache).expanduser().resolve()
    if args.refresh or not cache.exists():
        collections = fetch_collections()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({
            "provider": "sofascore",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "research_only": True,
            "collections": collections,
        }, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    else:
        collections = _read_cache(cache)
    rows = reconstruct_sofascore_rows(collections)
    artifact = fit_uefa_phase_artifact(rows)
    summary = {
        "cache": str(cache),
        "normalized_rows": len(rows),
        "status": artifact["status"],
        "production_allowed": artifact["production_allowed"],
        "dataset": artifact["dataset"],
        "holdout": artifact["holdout"],
        "failed_gates": [
            key for key, passed in artifact["validation_gates"].items() if not passed
        ],
        "artifact_checksum": artifact["artifact_checksum"],
        "would_write": bool(args.write_artifact),
    }
    if args.write_artifact:
        if not artifact["production_allowed"]:
            raise RuntimeError(f"UEFA_PHASE_ARTIFACT_GATES_FAILED:{summary['failed_gates']}")
        destination = Path(args.artifact).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_text(
            json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )
        temporary.replace(destination)
        summary["artifact"] = str(destination)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
