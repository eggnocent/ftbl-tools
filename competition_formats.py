"""Provider-neutral competition format registry.

The registry deliberately contains no ``backend.*`` imports. Provider adapters
may translate their identifiers into the canonical vocabulary below, while the
rules themselves remain independent from any scraper or prediction caller.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Final


UEFA_COMPETITION_CODES: Final[frozenset[str]] = frozenset({"UCL", "UEL", "UECL"})
SUPPORTED_UEFA_SEASONS: Final[tuple[str, ...]] = (
    "2024-2025",
    "2025-2026",
    "2026-2027",
)

STAGE_QUALIFYING = "QUALIFYING"
STAGE_LEAGUE_PHASE = "LEAGUE_PHASE"
STAGE_KNOCKOUT_PHASE = "KNOCKOUT_PHASE"

ROUND_FIRST_QUALIFYING = "FIRST_QUALIFYING_ROUND"
ROUND_SECOND_QUALIFYING = "SECOND_QUALIFYING_ROUND"
ROUND_THIRD_QUALIFYING = "THIRD_QUALIFYING_ROUND"
ROUND_QUALIFYING_PLAY_OFFS = "QUALIFYING_PLAY_OFFS"
ROUND_LEAGUE_PHASE = "LEAGUE_PHASE"
ROUND_KNOCKOUT_PLAY_OFFS = "KNOCKOUT_PHASE_PLAY_OFFS"
ROUND_OF_16 = "ROUND_OF_16"
ROUND_QUARTER_FINALS = "QUARTER_FINALS"
ROUND_SEMI_FINALS = "SEMI_FINALS"
ROUND_FINAL = "FINAL"

FORMAT_LEAGUE_SINGLE_MATCH = "LEAGUE_SINGLE_MATCH"
FORMAT_TWO_LEG = "TWO_LEG"
FORMAT_SINGLE_LEG_EXCEPTION = "SINGLE_LEG_EXCEPTION"
FORMAT_SINGLE_LEG_FINAL = "SINGLE_LEG_FINAL"
FORMAT_UNKNOWN = "UNKNOWN"

PATH_CHAMPIONS = "CHAMPIONS"
PATH_LEAGUE = "LEAGUE"
PATH_MAIN = "MAIN"


@dataclass(frozen=True)
class CompetitionFormatRule:
    competition_code: str
    season_key: str
    stage_code: str
    round_code: str
    match_format: str
    qualifying_paths: tuple[str, ...] = ()
    league_phase_matches_per_team: int | None = None
    away_goals_applies: bool = False
    neutral_site: bool = False
    nominal_home_only: bool = False
    extra_time_eligible: bool = False
    penalties_eligible: bool = False
    second_leg_host_policy: str | None = None
    single_leg_exception_allowed: bool = False


_CANONICAL_NAMES: Final[dict[str, str]] = {
    "UCL": "Champions League",
    "UEL": "Europa League",
    "UECL": "Conference League",
}

_GENERIC_COMPETITION_ALIASES: Final[dict[str, str]] = {
    "ucl": "UCL",
    "champions league": "UCL",
    "uefa champions league": "UCL",
    "uefa.champions": "UCL",
    "uel": "UEL",
    "europa league": "UEL",
    "uefa europa league": "UEL",
    "uefa.europa": "UEL",
    "uecl": "UECL",
    "conference league": "UECL",
    "europa conference league": "UECL",
    "uefa conference league": "UECL",
    "uefa europa conference league": "UECL",
    "uefa.europa.conf": "UECL",
}

_PROVIDER_COMPETITION_ALIASES: Final[dict[str, dict[str, str]]] = {
    "espn": {
        "uefa.champions": "UCL",
        "uefa.europa": "UEL",
        "uefa.europa.conf": "UECL",
    },
    "sofascore": {
        "7": "UCL",
        "679": "UEL",
        "17015": "UECL",
    },
    "whoscored": {
        "champions league": "UCL",
        "europa league": "UEL",
        "conference league": "UECL",
        "europa conference league": "UECL",
    },
}


def canonical_competition_name(competition_code: str) -> str | None:
    return _CANONICAL_NAMES.get(str(competition_code or "").upper())


def resolve_competition_code(value: object, *, provider: str | None = None) -> str | None:
    text = str(value or "").strip().casefold()
    if not text:
        return None
    provider_key = str(provider or "").strip().casefold()
    provider_aliases = _PROVIDER_COMPETITION_ALIASES.get(provider_key, {})
    return provider_aliases.get(text) or _GENERIC_COMPETITION_ALIASES.get(text)


def normalize_season_key(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.search(r"\b(20\d{2})\s*[-/]\s*(20\d{2}|\d{2})\b", text)
    if match:
        start = int(match.group(1))
        end_text = match.group(2)
        end = int(end_text) if len(end_text) == 4 else (start // 100) * 100 + int(end_text)
        if end == start + 1:
            return f"{start:04d}-{end:04d}"
        return None
    if re.fullmatch(r"20\d{2}", text):
        start = int(text)
        return f"{start:04d}-{start + 1:04d}"
    return None


_QUALIFYING_PATHS: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    "UCL": {
        ROUND_FIRST_QUALIFYING: (PATH_CHAMPIONS,),
        ROUND_SECOND_QUALIFYING: (PATH_CHAMPIONS, PATH_LEAGUE),
        ROUND_THIRD_QUALIFYING: (PATH_CHAMPIONS, PATH_LEAGUE),
        ROUND_QUALIFYING_PLAY_OFFS: (PATH_CHAMPIONS, PATH_LEAGUE),
    },
    "UEL": {
        ROUND_FIRST_QUALIFYING: (PATH_MAIN,),
        ROUND_SECOND_QUALIFYING: (PATH_MAIN,),
        ROUND_THIRD_QUALIFYING: (PATH_MAIN, PATH_CHAMPIONS),
        # UEFA no longer labels the play-off draw as Main/Champions paths.
        ROUND_QUALIFYING_PLAY_OFFS: (),
    },
    "UECL": {
        ROUND_FIRST_QUALIFYING: (PATH_MAIN,),
        ROUND_SECOND_QUALIFYING: (PATH_MAIN, PATH_CHAMPIONS),
        ROUND_THIRD_QUALIFYING: (PATH_MAIN, PATH_CHAMPIONS),
        ROUND_QUALIFYING_PLAY_OFFS: (PATH_MAIN, PATH_CHAMPIONS),
    },
}

_QUALIFYING_ROUNDS: Final[tuple[str, ...]] = (
    ROUND_FIRST_QUALIFYING,
    ROUND_SECOND_QUALIFYING,
    ROUND_THIRD_QUALIFYING,
    ROUND_QUALIFYING_PLAY_OFFS,
)
_TWO_LEG_KNOCKOUT_ROUNDS: Final[tuple[str, ...]] = (
    ROUND_KNOCKOUT_PLAY_OFFS,
    ROUND_OF_16,
    ROUND_QUARTER_FINALS,
    ROUND_SEMI_FINALS,
)


def _build_rules() -> dict[tuple[str, str, str, str], CompetitionFormatRule]:
    rules: dict[tuple[str, str, str, str], CompetitionFormatRule] = {}
    for season in SUPPORTED_UEFA_SEASONS:
        for competition in sorted(UEFA_COMPETITION_CODES):
            for round_code in _QUALIFYING_ROUNDS:
                paths = _QUALIFYING_PATHS[competition].get(round_code)
                if paths is None:
                    continue
                rule = CompetitionFormatRule(
                    competition_code=competition,
                    season_key=season,
                    stage_code=STAGE_QUALIFYING,
                    round_code=round_code,
                    match_format=FORMAT_TWO_LEG,
                    qualifying_paths=paths,
                    away_goals_applies=False,
                    extra_time_eligible=True,
                    penalties_eligible=True,
                    second_leg_host_policy="DRAW_DETERMINED",
                    single_leg_exception_allowed=True,
                )
                rules[(competition, season, rule.stage_code, round_code)] = rule

            league_rule = CompetitionFormatRule(
                competition_code=competition,
                season_key=season,
                stage_code=STAGE_LEAGUE_PHASE,
                round_code=ROUND_LEAGUE_PHASE,
                match_format=FORMAT_LEAGUE_SINGLE_MATCH,
                league_phase_matches_per_team=6 if competition == "UECL" else 8,
                away_goals_applies=False,
            )
            rules[(competition, season, league_rule.stage_code, league_rule.round_code)] = league_rule

            for round_code in _TWO_LEG_KNOCKOUT_ROUNDS:
                if round_code in {ROUND_KNOCKOUT_PLAY_OFFS, ROUND_OF_16}:
                    host_policy = "SEEDED_SECOND_LEG"
                elif season == "2024-2025":
                    host_policy = "DRAW_DETERMINED"
                else:
                    host_policy = "LEAGUE_RANK_INHERITED"
                rule = CompetitionFormatRule(
                    competition_code=competition,
                    season_key=season,
                    stage_code=STAGE_KNOCKOUT_PHASE,
                    round_code=round_code,
                    match_format=FORMAT_TWO_LEG,
                    away_goals_applies=False,
                    extra_time_eligible=True,
                    penalties_eligible=True,
                    second_leg_host_policy=host_policy,
                    single_leg_exception_allowed=True,
                )
                rules[(competition, season, rule.stage_code, round_code)] = rule

            final_rule = CompetitionFormatRule(
                competition_code=competition,
                season_key=season,
                stage_code=STAGE_KNOCKOUT_PHASE,
                round_code=ROUND_FINAL,
                match_format=FORMAT_SINGLE_LEG_FINAL,
                away_goals_applies=False,
                neutral_site=True,
                nominal_home_only=True,
                extra_time_eligible=True,
                penalties_eligible=True,
            )
            rules[(competition, season, final_rule.stage_code, final_rule.round_code)] = final_rule
    return rules


_RULES: Final[dict[tuple[str, str, str, str], CompetitionFormatRule]] = _build_rules()


def resolve_competition_rule(
    competition: object,
    season: object,
    stage_code: object,
    round_code: object,
) -> CompetitionFormatRule | None:
    competition_code = resolve_competition_code(competition) or str(competition or "").upper()
    season_key = normalize_season_key(season)
    stage = str(stage_code or "").strip().upper()
    round_key = str(round_code or "").strip().upper()
    if not season_key:
        return None
    return _RULES.get((competition_code, season_key, stage, round_key))


def valid_qualifying_path(rule: CompetitionFormatRule, path: object) -> bool:
    normalized = str(path or "").strip().upper()
    if not rule.qualifying_paths:
        return not normalized
    return normalized in rule.qualifying_paths


__all__ = (
    "CompetitionFormatRule",
    "FORMAT_LEAGUE_SINGLE_MATCH",
    "FORMAT_SINGLE_LEG_EXCEPTION",
    "FORMAT_SINGLE_LEG_FINAL",
    "FORMAT_TWO_LEG",
    "FORMAT_UNKNOWN",
    "PATH_CHAMPIONS",
    "PATH_LEAGUE",
    "PATH_MAIN",
    "ROUND_FINAL",
    "ROUND_FIRST_QUALIFYING",
    "ROUND_KNOCKOUT_PLAY_OFFS",
    "ROUND_LEAGUE_PHASE",
    "ROUND_OF_16",
    "ROUND_QUALIFYING_PLAY_OFFS",
    "ROUND_QUARTER_FINALS",
    "ROUND_SECOND_QUALIFYING",
    "ROUND_SEMI_FINALS",
    "ROUND_THIRD_QUALIFYING",
    "STAGE_KNOCKOUT_PHASE",
    "STAGE_LEAGUE_PHASE",
    "STAGE_QUALIFYING",
    "SUPPORTED_UEFA_SEASONS",
    "UEFA_COMPETITION_CODES",
    "canonical_competition_name",
    "normalize_season_key",
    "resolve_competition_code",
    "resolve_competition_rule",
    "valid_qualifying_path",
)
