"""
Aggregate team season statistics from Sofascore match statistics fetched by ssc.

RUN:
    cd /home/egnooc/Documents/footballTools
    venv/bin/python aggregate_team_stats_from_ssc.py

This script reads match statistics stored by the tunjayoff/sofascore_scraper
in /tmp/sofascore_scraper/data, aggregates per team for a given tournament/season,
and outputs JSON.
"""
import gzip
import json
import logging
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[logging.StreamHandler(sys.stdout)])
logger = logging.getLogger(__name__)

SSC_DATA = Path("/tmp/sofascore_scraper/data/v3/events")


def _parse_numeric(value):
    """Parse a Sofascore stat value into a number."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    # "6/10 (60%)" -> take the first number before slash
    m = re.match(r"(\d+(?:\.\d+)?)\s*/\s*\d+(?:\.\d+)?", text)
    if m:
        return float(m.group(1))
    # "60%" -> 60.0
    m = re.match(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1))
    # plain number
    try:
        return float(text)
    except ValueError:
        return None


def _percent_value(value):
    """Parse a percentage string like '44%' to 0.44."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) / 100.0 if value > 1 else float(value)
    text = str(value).strip()
    m = re.match(r"(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1)) / 100.0
    return None


def load_match_statistics(event_id: int) -> dict | None:
    """Load statistics.json.gz for an event from ssc data dir."""
    s = str(event_id)
    # path: .../events/16/348/16348603/statistics.json.gz
    if len(s) < 3:
        return None
    path = SSC_DATA / s[:2] / s[2:5] / s / "statistics.json.gz"
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def iter_ssc_event_ids():
    """Yield all event IDs stored in ssc data dir."""
    if not SSC_DATA.exists():
        return
    for p in SSC_DATA.rglob("statistics.json.gz"):
        parts = p.parts
        # path ends with .../aa/bbb/cccc.../statistics.json.gz
        # reconstruct event id from last 3 dir components before statistics.json.gz
        # Actually the event id is the directory name right before statistics.json.gz
        # e.g. /tmp/.../events/16/348/16348603/statistics.json.gz
        event_id = int(p.parent.name)
        yield event_id


def extract_period_stats(stats: dict, period: str = "ALL") -> dict:
    """Extract numeric stats for a given period (ALL, 1ST, 2ND)."""
    result = {}
    for p in stats.get("statistics", []):
        if p.get("period") != period:
            continue
        for group in p.get("groups", []):
            group_name = group.get("groupName", "").lower().replace(" ", "_")
            for item in group.get("statisticsItems", []):
                name = item.get("name", "").lower().replace(" ", "_")
                key = f"{group_name}_{name}"
                # Prefer numeric homeValue/awayValue if available
                home = _parse_numeric(item.get("homeValue"))
                away = _parse_numeric(item.get("awayValue"))
                if home is None:
                    home = _parse_numeric(item.get("home"))
                if away is None:
                    away = _parse_numeric(item.get("away"))
                if home is not None or away is not None:
                    result[key] = {"home": home, "away": away}
    return result


def aggregate_team_stats(event_ids: list[int]) -> dict:
    """Aggregate match stats per team."""
    team_stats = defaultdict(lambda: defaultdict(list))
    team_info = {}

    for event_id in event_ids:
        stats = load_match_statistics(event_id)
        if not stats:
            continue
        # Get event details from event.json.gz if available
        s = str(event_id)
        event_path = SSC_DATA / s[:2] / s[2:5] / s / "event.json.gz"
        home_team = away_team = None
        try:
            with gzip.open(event_path, "rt", encoding="utf-8") as f:
                event_data = json.load(f)
            # event.json.gz may be the event object itself or wrapped in "event"
            if "homeTeam" in event_data:
                home_team = event_data.get("homeTeam", {})
                away_team = event_data.get("awayTeam", {})
            else:
                event = event_data.get("event", {})
                home_team = event.get("homeTeam", {})
                away_team = event.get("awayTeam", {})
        except Exception:
            # Fallback: try reading from statistics teams field
            try:
                home_team = stats["statistics"][0]["groups"][0]["statisticsItems"][0].get("homeTeam")
                away_team = stats["statistics"][0]["groups"][0]["statisticsItems"][0].get("awayTeam")
            except Exception:
                continue

        if not home_team or not away_team:
            continue

        for t in (home_team, away_team):
            tid = t.get("id")
            if tid and tid not in team_info:
                team_info[tid] = {"id": tid, "name": t.get("name"), "slug": t.get("slug")}

        period_stats = extract_period_stats(stats, period="ALL")
        for key, values in period_stats.items():
            home_val = values.get("home")
            away_val = values.get("away")
            if home_team.get("id") and home_val is not None:
                team_stats[home_team["id"]][key].append(home_val)
            if away_team.get("id") and away_val is not None:
                team_stats[away_team["id"]][key].append(away_val)

    # Compute averages and totals
    result = {}
    for team_id, stats in team_stats.items():
        entry = {"team": team_info.get(team_id, {}), "matches": 0, "stats": {}}
        for key, values in stats.items():
            if not values:
                continue
            entry["matches"] = max(entry["matches"], len(values))
            entry["stats"][key + "_sum"] = round(sum(values), 2)
            entry["stats"][key + "_avg"] = round(sum(values) / len(values), 2)
        result[team_id] = entry

    return result


def load_event_season(event_id: int) -> int | None:
    """Return season id for an event from ssc data."""
    s = str(event_id)
    path = SSC_DATA / s[:2] / s[2:5] / s / "event.json.gz"
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        return (data.get("season") or {}).get("id")
    except Exception:
        return None


def main():
    # For J1 League tournament 196, season 96370, collect stored match stats.
    event_ids = sorted(iter_ssc_event_ids())
    logger.info(f"Found {len(event_ids)} stored matches in ssc data")

    # Filter to current season (96370)
    target_season = 96370
    season_event_ids = [e for e in event_ids if load_event_season(e) == target_season]
    logger.info(f"Using {len(season_event_ids)} matches from season {target_season}")

    aggregated = aggregate_team_stats(season_event_ids)

    out_path = "/tmp/team_stats_aggregated.json"
    with open(out_path, "w") as f:
        json.dump(aggregated, f, indent=2)

    logger.info(f"Aggregated stats for {len(aggregated)} teams saved to {out_path}")
    for tid, entry in list(aggregated.items())[:3]:
        logger.info(f"  - {entry['team'].get('name', tid)}: {entry['matches']} matches, "
                    f"avg shots: {entry['stats'].get('match_overview_total_shots_avg')}")


if __name__ == "__main__":
    main()
