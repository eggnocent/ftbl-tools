"""
Fallback: agregasi statistik tim dari match statistics Sofascore.

Ketika endpoint per-tim `/team/{id}/unique-tournament/{tid}/season/{sid}/statistics/overall`
terblokir (403 challenge), kita masih bisa mendapatkan statistik musim dengan:
  1. Fetch semua match season via tunjayoff/sofascore_scraper (ssc browser bridge)
  2. Baca statistics.json.gz tiap match
  3. Agregasi per tim (sum & average per match)

Ini memberikan data detail (possession, shots, xG, passes, duels, defending, dll.)
meskipun endpoint agregasi langsung tidak tersedia.
"""
import gzip
import json
import logging
import os
import subprocess
from collections import defaultdict
from pathlib import Path

from backend.scraper.sofascore_bridge import bridge_data_dir, bridge_dir, ssc_bin

logger = logging.getLogger(__name__)

_SSC = ssc_bin()
SSC_DATA = bridge_data_dir() / "v3" / "events"


def _parse_numeric(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    import re
    m = re.match(r"(\d+(?:\.\d+)?)\s*/\s*\d+(?:\.\d+)?", text)
    if m:
        return float(m.group(1))
    m = re.match(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1))
    try:
        return float(text)
    except ValueError:
        return None


def _run_ssc_sync(tournament_id: int) -> None:
    """Run ssc sync for a tournament to populate match data."""
    if not Path(_SSC).exists():
        raise RuntimeError(f"ssc binary not found at {_SSC}")
    logger.info(f"[SSC] Running ssc sync --tournament {tournament_id}")
    result = subprocess.run(
        [_SSC, "sync", "--tournament", str(tournament_id)],
        capture_output=True,
        text=True,
        cwd=str(bridge_dir()),
        timeout=3600,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ssc sync failed: {result.stderr[:500]}")


def load_match_statistics(event_id: int, data_dir: Path = SSC_DATA) -> dict | None:
    s = str(event_id)
    path = data_dir / s[:2] / s[2:5] / s / "statistics.json.gz"
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def load_event(event_id: int, data_dir: Path = SSC_DATA) -> dict | None:
    s = str(event_id)
    path = data_dir / s[:2] / s[2:5] / s / "event.json.gz"
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def iter_stored_event_ids(data_dir: Path = SSC_DATA):
    if not data_dir.exists():
        return
    for p in data_dir.rglob("statistics.json.gz"):
        yield int(p.parent.name)


def extract_period_stats(stats: dict, period: str = "ALL") -> dict:
    result = {}
    for p in stats.get("statistics", []):
        if p.get("period") != period:
            continue
        for group in p.get("groups", []):
            group_name = group.get("groupName", "").lower().replace(" ", "_")
            for item in group.get("statisticsItems", []):
                name = item.get("name", "").lower().replace(" ", "_")
                key = f"{group_name}_{name}"
                home = _parse_numeric(item.get("homeValue"))
                away = _parse_numeric(item.get("awayValue"))
                if home is None:
                    home = _parse_numeric(item.get("home"))
                if away is None:
                    away = _parse_numeric(item.get("away"))
                if home is not None or away is not None:
                    result[key] = {"home": home, "away": away}
    return result


def aggregate_team_stats_from_ssc(
    tournament_id: int,
    season_id: int,
    run_sync: bool = True,
    data_dir: Path = SSC_DATA,
) -> list[dict]:
    """
    Aggregate team season statistics from ssc-stored match statistics.

    Returns list of dicts compatible with `sofascore_team_stats._scrape` output.
    """
    # Decide whether to run ssc sync. If we already have match data for this
    # tournament/season, skip the expensive full sync.
    if run_sync:
        existing_ids = list(iter_stored_event_ids(data_dir=data_dir))
        existing_for_tournament = [
            e for e in existing_ids
            if (load_event(e, data_dir=data_dir) or {}).get("tournament", {}).get("id") == tournament_id
        ]
        if not existing_for_tournament:
            _run_ssc_sync(tournament_id)
        else:
            logger.info(f"[Fallback] Skipping ssc sync, {len(existing_for_tournament)} matches already stored for tournament {tournament_id}")

    event_ids = list(iter_stored_event_ids(data_dir=data_dir))
    logger.info(f"[Fallback] {len(event_ids)} matches stored in ssc data")

    # Filter to requested season
    season_event_ids = []
    for event_id in event_ids:
        ev = load_event(event_id)
        if ev and (ev.get("season") or {}).get("id") == season_id:
            season_event_ids.append(event_id)

    logger.info(f"[Fallback] Using {len(season_event_ids)} matches for season {season_id}")

    team_stats = defaultdict(lambda: defaultdict(list))
    team_info = {}
    matches_by_team = defaultdict(int)

    for event_id in season_event_ids:
        stats = load_match_statistics(event_id, data_dir=data_dir)
        ev = load_event(event_id, data_dir=data_dir)
        if not stats or not ev:
            continue

        home_team = ev.get("homeTeam", {})
        away_team = ev.get("awayTeam", {})
        if not home_team or not away_team:
            continue

        for t in (home_team, away_team):
            tid = t.get("id")
            if tid and tid not in team_info:
                team_info[tid] = {
                    "sofascore_team_id": tid,
                    "sofascore_team_name": t.get("name"),
                    "slug": t.get("slug"),
                }
            matches_by_team[tid] += 1

        period_stats = extract_period_stats(stats, period="ALL")
        for key, values in period_stats.items():
            home_val = values.get("home")
            away_val = values.get("away")
            if home_team.get("id") and home_val is not None:
                team_stats[home_team["id"]][key].append(home_val)
            if away_team.get("id") and away_val is not None:
                team_stats[away_team["id"]][key].append(away_val)

    results = []
    for team_id, stats in team_stats.items():
        entry = {
            "sofascore_team_id": team_id,
            "sofascore_team_name": team_info.get(team_id, {}).get("sofascore_team_name"),
            "provider_season_id": season_id,
            "matches_played": matches_by_team.get(team_id, 0),
            "source": "match_aggregation",
        }
        for key, values in stats.items():
            if not values:
                continue
            entry[key + "_sum"] = round(sum(values), 2)
            entry[key + "_avg"] = round(sum(values) / len(values), 2)
        results.append(entry)

    logger.info(f"[Fallback] Aggregated stats for {len(results)} teams")
    return results
