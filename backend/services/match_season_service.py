"""Resolve historical fixture display labels without broadening season scope."""
import re

from backend.core.league_seasons import canonical_season_from_name, season_mode
from backend.models.database import Match


def normalized_match_season(league: str, label: str | None) -> str | None:
    value = str(label or "").strip()
    if not value:
        return None
    # A calendar competition's split-year label is a different/ambiguous
    # season, not evidence for its first or last calendar year.
    if season_mode(league) == "calendar" and re.search(r"\d{2,4}\s*[-/]\s*\d{2,4}", value):
        return None
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", value))
    if season_mode(league) == "calendar" and len(years) != 1:
        return None
    return canonical_season_from_name(league, value)


def matching_season_labels(db, league: str, season: str) -> list[str]:
    labels = db.query(Match.season).filter(Match.league == league).distinct().all()
    return sorted({season, *(label for (label,) in labels
                             if label and normalized_match_season(league, label) == season)})
