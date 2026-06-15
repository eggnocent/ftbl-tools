"""
WhoScoredDetailedAdapter — Phase 1 (shadow capture)

Scrapes WhoScored Detailed team stats (Defensive/Offensive/Passing)
across all categories, subfilters, rate modes, and scopes.

Output: long-format (raw normalized) per-metric records + summary dict.
Phase 1 constraints: NOT writing to production TeamStats.

Field naming conventions:
- metrics_normalized keys: snake_case descriptive names
- metrics_raw keys: original WhoScored camelCase keys (stored always for re-mapping)
- N/A fields stay None (never coerced to 0)
- "every_x_minute" records stored raw without conversion

Usage:
    from backend.scraper.whoscored_detailed import WhoScoredDetailedAdapter

    adapter = WhoScoredDetailedAdapter(
        stage_id=22076,
        region_id=252, tournament_id=2, season_id=10743,
        competition="Premier League", season="2025-2026",
    )
    result = adapter.fetch(close_after=True)
    print(result["audit"])

New production-grade scraper with resume/cache support:

    from backend.scraper.whoscored_detailed import WhoScoredDetailedScraper

    scraper = WhoScoredDetailedScraper(
        stage_id=24533,
        competition_id="eng.1",
        season="2025-2026",
    )
    result = scraper.scrape(mode="scrape_missing_only")
"""

from __future__ import annotations

import json
import logging
import os
import random
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ─── Field name mapping: WhoScored raw key → normalized name ─────────────────
# Keys that are not listed fall through to raw_key (stored as-is in metrics_normalized).
# Store metrics_raw always to allow re-mapping after discovering actual keys.

# Field names verified from live AJAX intercept 2026-06-15 (probe_ws_field_names.py).
# Raw server names (left) → normalized snake_case names (right).
# Keys not listed here fall through to raw camelCase in _normalize_team_metrics.
_FIELD_MAP: dict[str, dict[str, str]] = {
    # Defensive
    "tackles": {
        "tackleWonTotal":        "tackles_total",
        "challengeLost":         "dribbled_past",          # opponents dribbled past
        "tackleTotalAttempted":  "total_attempted_tackles",
        "rating":                "rating",
    },
    "interception": {
        "interceptionAll": "interceptions_total",
        "rating":          "rating",
    },
    "fouls": {
        "foulGiven":     "fouled",            # fouls won (team was attacked)
        "foulCommitted": "fouls_committed",
        "rating":        "rating",
    },
    "cards": {
        "yellowCard": "yellow_cards",
        "redCard":    "red_cards",
        "rating":     "rating",
    },
    "offsides": {
        "offsideGiven": "caught_offside",
        "rating":       "rating",
    },
    "clearances": {
        "clearanceTotal": "clearances_total",
        "rating":         "rating",
    },
    "blocks": {
        "outfielderBlock":             "shots_blocked",
        "passCrossBlockedDefensive":   "crosses_blocked",
        "outfielderBlockedPass":       "passes_blocked",
        "rating":                      "rating",
    },
    "saves": {
        "saveTotal":       "saves_total",
        "saveSixYardBox":  "saves_six_yard_box",
        "savePenaltyArea": "saves_penalty_area",
        "saveObox":        "saves_out_box",
        "rating":          "rating",
    },
    # Offensive > Shots (zones subfilter)
    "shots_zones": {
        "shotsTotal":      "shots_total",
        "shotSixYardBox":  "shots_six_yard_box",
        "shotPenaltyArea": "shots_penalty_area",
        "shotOboxTotal":   "shots_out_box",
        "rating":          "rating",
    },
    # Shots (other subfilters — same primary keys; fmap_key falls through to "shots")
    "shots": {
        "shotsTotal":      "shots_total",
        "shotSixYardBox":  "shots_six_yard_box",
        "shotPenaltyArea": "shots_penalty_area",
        "shotOboxTotal":   "shots_out_box",
        "rating":          "rating",
    },
    "goals": {
        "goalTotal":       "goals_total",
        "goalSixYardBox":  "goals_six_yard_box",
        "goalPenaltyArea": "goals_penalty_area",
        "goalObox":        "goals_out_box",
        "rating":          "rating",
    },
    "dribbles": {
        "dribbleWon":   "dribbles_successful",
        "dribbleLost":  "dribbles_unsuccessful",
        "dribbleTotal": "dribbles_total",
        "rating":       "rating",
    },
    "possession-loss": {
        "turnover":     "unsuccessful_touches",   # WhoScored renamed from unsuccessfulTouch
        "dispossessed": "dispossessed",
        "rating":       "rating",
    },
    "aerial": {
        "duelAerialTotal": "aerial_total",
        "duelAerialWon":   "aerial_won",
        "duelAerialLost":  "aerial_lost",
        "rating":          "rating",
    },
    # Passing
    "passes": {
        "passTotal":             "passes_total",
        "passLongBallAccurate":  "accurate_long_balls",
        "passLongBallInaccurate":"inaccurate_long_balls",
        "shortPassAccurate":     "accurate_short_passes",
        "shortPassInaccurate":   "inaccurate_short_passes",
        "rating":                "rating",
    },
    "key-passes": {
        "keyPassesTotal": "key_passes_total",
        "keyPassLong":    "key_passes_long",
        "keyPassShort":   "key_passes_short",
        "rating":         "rating",
    },
    "assists": {
        "assistCross":       "assists_cross",
        "assistCorner":      "assists_corner",
        "assistThroughball": "assists_throughball",
        "assistFreekick":    "assists_freekick",
        "assistThrowin":     "assists_throwin",
        "assistOther":       "assists_other",
        "assist":            "assists_total",
        "rating":            "rating",
    },
}

# ─── Meta keys excluded from metrics_raw ─────────────────────────────────────
_META_KEYS = frozenset({
    "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName", "ranking",
    "apps", "minsPlayed", "rating",
})

# ─── Derived calculations per fmap_key ───────────────────────────────────────
# Each value is a dict: {derived_field_name: (numerator_key, denominator_key)}
# For additions: denominator_key is a tuple of keys to SUM before dividing.
# Special form: {"type": "sum", "keys": [...]} for simple additions.

_DERIVED: dict[str, dict[str, Any]] = {
    "tackles": {
        "tackle_success_proxy":  ("tackles_total", "total_attempted_tackles"),
        "dribbled_past_rate":    ("dribbled_past", "total_attempted_tackles"),
    },
    "shots_zones": {
        "outside_box_shot_rate": ("shots_out_box",     "shots_total"),
        "six_yard_shot_rate":    ("shots_six_yard_box", "shots_total"),
        "box_shot_rate":         ("shots_penalty_area",  "shots_total"),
    },
    "shots": {
        "outside_box_shot_rate": ("shots_out_box",     "shots_total"),
        "six_yard_shot_rate":    ("shots_six_yard_box", "shots_total"),
        "box_shot_rate":         ("shots_penalty_area",  "shots_total"),
    },
    "goals": {
        "box_goal_rate":     ("goals_penalty_area", "goals_total"),
        "six_yard_goal_rate": ("goals_six_yard_box", "goals_total"),
        "out_box_goal_rate": ("goals_out_box",       "goals_total"),
    },
    "dribbles": {
        "dribble_success_rate": ("dribbles_successful", "dribbles_total"),
    },
    "possession-loss": {
        # sum: (unsuccessful_touches + dispossessed) — stored as single value
        "possession_loss_total": {"type": "sum", "keys": ["unsuccessful_touches", "dispossessed"]},
    },
    "aerial": {
        "aerial_win_rate": ("aerial_won", "aerial_total"),
    },
    "passes": {
        "long_balls_total":    {"type": "sum", "keys": ["accurate_long_balls", "inaccurate_long_balls"]},
        "short_passes_total":  {"type": "sum", "keys": ["accurate_short_passes", "inaccurate_short_passes"]},
        "long_ball_accuracy":  {
            "type": "ratio_sum",
            "numerator": "accurate_long_balls",
            "denominator_keys": ["accurate_long_balls", "inaccurate_long_balls"],
        },
        "short_pass_accuracy": {
            "type": "ratio_sum",
            "numerator": "accurate_short_passes",
            "denominator_keys": ["accurate_short_passes", "inaccurate_short_passes"],
        },
    },
    "key-passes": {
        "long_key_pass_share":  ("key_passes_long",  "key_passes_total"),
        "short_key_pass_share": ("key_passes_short", "key_passes_total"),
    },
    "assists": {
        "cross_assist_share": ("assists_cross", "assists_total"),
        "set_piece_assist_share": {
            "type": "ratio_sum",
            "numerator_keys": ["assists_corner", "assists_freekick", "assists_throwin"],
            "denominator": "assists_total",
        },
        "throughball_assist_share": ("assists_throughball", "assists_total"),
    },
}


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _safe_float(v: Any) -> float | None:
    """Return float or None; None input stays None (not coerced to 0)."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _safe_div(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0.0:
        return None
    return num / den


def _safe_sum(keys: list[str], metrics: dict) -> float | None:
    """Sum a list of metric keys. Returns None if ALL are None."""
    values = [_safe_float(metrics.get(k)) for k in keys]
    non_null = [v for v in values if v is not None]
    if not non_null:
        return None
    return sum(non_null)


def _fmap_key(category: str, subfilter: str) -> str:
    """Compute the _FIELD_MAP lookup key for this (category, subfilter) combo."""
    compound = f"{category}_{subfilter}"
    if compound in _FIELD_MAP:
        return compound
    if category in _FIELD_MAP:
        return category
    return ""


def _normalize_team_metrics(fmap_key_str: str, raw: dict) -> dict:
    """
    Map raw WhoScored field names → normalized names.
    Keys not in field_map fall through to raw_key unchanged.
    None values stay None.
    """
    field_map = _FIELD_MAP.get(fmap_key_str, {})
    result: dict = {}
    for raw_key, value in raw.items():
        norm_key = field_map.get(raw_key, raw_key)
        result[norm_key] = _safe_float(value) if value is not None else None
    return result


def _compute_derived(fmap_key_str: str, metrics_norm: dict) -> dict:
    """
    Compute derived metrics from normalized fields.
    Division by zero → None. Missing keys → None.
    Safely evaluates all formulas.
    """
    derived: dict[str, float | None] = {}
    spec = _DERIVED.get(fmap_key_str, {})

    for field_name, formula in spec.items():
        try:
            if isinstance(formula, tuple):
                num_key, den_key = formula
                num = _safe_float(metrics_norm.get(num_key))
                den = _safe_float(metrics_norm.get(den_key))
                derived[field_name] = _safe_div(num, den)

            elif isinstance(formula, dict):
                t = formula.get("type")
                if t == "sum":
                    derived[field_name] = _safe_sum(formula["keys"], metrics_norm)

                elif t == "ratio_sum":
                    # numerator / sum(denominator_keys)   OR   sum(numerator_keys) / denominator
                    if "numerator_keys" in formula:
                        num = _safe_sum(formula["numerator_keys"], metrics_norm)
                    else:
                        num = _safe_float(metrics_norm.get(formula.get("numerator")))

                    if "denominator_keys" in formula:
                        den = _safe_sum(formula["denominator_keys"], metrics_norm)
                    else:
                        den = _safe_float(metrics_norm.get(formula.get("denominator")))

                    derived[field_name] = _safe_div(num, den)

                else:
                    derived[field_name] = None

            else:
                derived[field_name] = None

        except Exception as exc:
            logger.debug(f"[WS-DETAIL] derived '{field_name}': {exc}")
            derived[field_name] = None

    return derived


# ─── Adapter ──────────────────────────────────────────────────────────────────

class WhoScoredDetailedAdapter:
    """
    Fetch + normalize WhoScored Detailed team stats.

    Phase 1: shadow capture only — does NOT write to production TeamStats.
    Returns long-format records ready for diff/analysis.

    Args:
        stage_id:      WhoScored stageId (e.g. 22076 / 24533 for PL 25/26)
        region_id:     WhoScored region (252 = England)
        tournament_id: WhoScored tournament (2 = Premier League)
        season_id:     WhoScored season (10743 = 2025/26)
        competition:   Human-readable competition name
        season:        Canonical season string (e.g. "2025-2026")
        scopes:        Venue scope tuple
    """

    def __init__(
        self,
        stage_id: int,
        region_id: int = 252,
        tournament_id: int = 2,
        season_id: int = 10743,
        competition: str = "Premier League",
        season: str = "2025-2026",
        scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    ) -> None:
        self.stage_id      = stage_id
        self.region_id     = region_id
        self.tournament_id = tournament_id
        self.season_id     = season_id
        self.competition   = competition
        self.season        = season
        self.scopes        = scopes

    def fetch(self, close_after: bool = False) -> dict:
        """
        Scrape Detailed tab and normalize into long-format records.

        Returns:
            {
                "meta": {stage_id, competition, season, scraped_at, categories, ...},
                "raw_records": [long-format per (team × scope × cat × subcat × mode)],
                "audit": {summary table, coverage stats},
            }
        """
        from backend.scraper.whoscored_http import (
            get_detailed_stats_full,
            close_session,
        )

        try:
            raw = get_detailed_stats_full(
                stage_id=self.stage_id,
                region_id=self.region_id,
                tournament_id=self.tournament_id,
                season_id=self.season_id,
                scopes=self.scopes,
            )
        finally:
            if close_after:
                close_session()

        raw_records = self._normalize(raw)
        audit       = self._audit(raw_records, raw.get("categories", []))

        return {
            "meta": {
                "stage_id":    self.stage_id,
                "competition": self.competition,
                "season":      self.season,
                "scraped_at":  datetime.now(tz=timezone.utc).isoformat(),
                "source":      "whoscored",
                "categories":  raw.get("categories", []),
                "formation":   "All",
                "minutes":     "0-90",
                "scopes":      list(self.scopes),
            },
            "raw_records": raw_records,
            "audit":       audit,
        }

    # ─── Private helpers ───────────────────────────────────────────────────────

    def _normalize(self, raw: dict) -> list[dict]:
        """Convert teamTableStats per-combo into long-format records."""
        records: list[dict] = []
        scraped_at = datetime.now(tz=timezone.utc).isoformat()

        for rec in raw.get("records", []):
            scope        = rec["scope"]
            cat          = rec["category"]
            cat_group    = rec["category_group"]
            subfilter    = rec["subfilter"]
            rate_mode    = rec["rate_mode"]
            parse_status = rec["parse_status"]
            req_url      = rec.get("request_url", "")

            if parse_status != "OK" or not rec.get("teams"):
                records.append({
                    "source":             "whoscored",
                    "scraped_at":         scraped_at,
                    "scope":              scope,
                    "category_group":     cat_group,
                    "category":           cat,
                    "subfilter":          subfilter,
                    "rate_mode":          rate_mode,
                    "formation":          "All",
                    "minutes":            "0-90",
                    "team_id":            None,
                    "team_name":          None,
                    "apps":               None,
                    "metrics_raw":        {},
                    "metrics_normalized": {},
                    "derived":            {},
                    "rating":             None,
                    "parse_status":       parse_status,
                    "error_message":      rec.get("error_message"),
                    "request_url":        req_url,
                })
                continue

            fk = _fmap_key(cat, subfilter)

            for team in rec["teams"]:
                team_id   = team.get("teamId")
                team_name = team.get("teamName") or team.get("name") or str(team_id)
                apps      = _safe_float(team.get("apps"))
                rating    = _safe_float(team.get("rating"))

                # Build metrics_raw (all non-meta fields)
                metrics_raw = {
                    k: v
                    for k, v in team.items()
                    if k not in _META_KEYS and v is not None
                }

                # Normalize field names
                metrics_norm = _normalize_team_metrics(fk, metrics_raw)

                # Remove None-valued entries from normalized (keep only present values)
                # but preserve explicitly None values that came from the API
                # (means the field was present but null — e.g. N/A stat)
                # We re-include them with None to be explicit.
                metrics_norm_full = {}
                for raw_key, value in metrics_raw.items():
                    field_map = _FIELD_MAP.get(fk, {})
                    norm_key  = field_map.get(raw_key, raw_key)
                    metrics_norm_full[norm_key] = _safe_float(value) if value is not None else None

                # Compute derived
                derived = _compute_derived(fk, metrics_norm_full)

                records.append({
                    "source":             "whoscored",
                    "scraped_at":         scraped_at,
                    "scope":              scope,
                    "category_group":     cat_group,
                    "category":           cat,
                    "subfilter":          subfilter,
                    "rate_mode":          rate_mode,
                    "formation":          "All",
                    "minutes":            "0-90",
                    "team_id":            team_id,
                    "team_name":          team_name,
                    "apps":               apps,
                    "metrics_raw":        metrics_raw,
                    "metrics_normalized": metrics_norm_full,
                    "derived":            derived,
                    "rating":             rating,
                    "parse_status":       "OK",
                    "error_message":      None,
                    "request_url":        req_url,
                    "valid_apps_per_metric": {
                        k: apps if v is not None else None
                        for k, v in metrics_norm_full.items()
                    },
                })

        return records

    def _audit(self, records: list[dict], categories: list[dict]) -> dict:
        """Build audit summary: combination coverage table + summary stats."""
        total         = len(records)
        ok            = sum(1 for r in records if r["parse_status"] == "OK")
        empty         = sum(1 for r in records if r["parse_status"] == "EMPTY")
        failed        = sum(1 for r in records if r["parse_status"] == "FAILED")
        ok_team_rows  = sum(1 for r in records if r["parse_status"] == "OK" and r["team_id"])

        # Coverage table: {scope → {category → {subfilter → {rate_mode → parse_status}}}}
        coverage: dict = {}
        for r in records:
            s   = r["scope"]
            cat = r["category"]
            sub = r["subfilter"]
            rm  = r["rate_mode"]
            coverage.setdefault(s, {}).setdefault(cat, {}).setdefault(sub, {})[rm] = r["parse_status"]

        # Teams seen per category (per scope=Overall)
        teams_per_cat: dict[str, int] = {}
        for r in records:
            if r["scope"] == "Overall" and r["parse_status"] == "OK" and r["team_id"]:
                teams_per_cat[r["category"]] = teams_per_cat.get(r["category"], 0) + 1

        # Errors summary
        errors = [
            {"scope": r["scope"], "category": r["category"], "subfilter": r["subfilter"],
             "rate_mode": r["rate_mode"], "status": r["parse_status"],
             "error": r.get("error_message")}
            for r in records
            if r["parse_status"] in ("FAILED", "EMPTY") and r.get("error_message")
        ]

        return {
            "summary": {
                "total_combinations": total,
                "ok":                 ok,
                "empty":              empty,
                "failed":             failed,
                "ok_rate":            round(ok / total, 3) if total else 0,
                "ok_team_rows":       ok_team_rows,
                "n_categories":       len(categories),
                "scopes":             list(self.scopes),
            },
            "coverage": coverage,
            "teams_per_category_overall": teams_per_cat,
            "errors": errors[:50],  # cap at 50 for readability
        }


# ─── Production scraper with per-combination cache ───────────────────────────

# Project root: backend/scraper/whoscored_detailed.py → parents[2] = project root
_PROJECT_ROOT = Path(__file__).parents[2]


class WhoScoredDetailedScraper:
    """
    Production scraper for WhoScored Detailed tab stats.

    Features:
    - Per-combination JSON cache (immediate write after each success/fail)
    - Multiple resume modes (scrape_missing_only, scrape_failed_only, full_scrape, etc.)
    - Atomic cache writes (write to .tmp, then rename)
    - Retry queue for FAILED combinations (up to max_retry times with backoff)
    - Jitter between combinations to reduce bot detection
    - Audit output with timing stats

    Note on concurrency:
        max_concurrency is always 1 within a single competition's scrape because
        WhoScored uses AngularJS DOM interaction via a single Playwright page —
        parallel AJAX triggers would corrupt state. Multi-competition parallelism
        (separate browser sessions) is future work; set WHO_SCORED_MAX_CONCURRENCY
        env var (currently advisory only).

    Cache format:
        ws_cache/{competition_id}_{season}.json
        {
            "{scope}_{category}_{subfilter}_{rate_mode}": {
                "status":         "OK"|"EMPTY"|"FAILED"|"SKIPPED",
                "scraped_at":     ISO8601,
                "teams":          [...],
                "request_url":    str,
                "error_message":  str|null,
                "scope":          str,
                "category":       str,
                "category_group": str,
                "subfilter":      str,
                "rate_mode":      str,
            },
            ...
        }

    Note on existing checkpoint migration:
        Old per-scope checkpoint files (whoscored_detailed_pl_2526_{scope}.json)
        are NOT auto-migrated because they store normalised long-format records,
        not raw team data per combination. To rebuild cache from scratch, run
        with --mode full_scrape. The checkpoint files remain untouched.
    """

    # Priority categories for critical_first mode
    CRITICAL_CATEGORIES = [
        "shots", "goals", "saves", "blocks",
        "tackles", "interception", "clearances",
        "passes", "key-passes", "assists",
        "dribbles", "aerial",
    ]
    # Rate modes included in critical_first (skip every_x_minute — bulky, low priority)
    CRITICAL_RATE_MODES = {"per_game", "per90", "total"}

    def __init__(
        self,
        stage_id: int,
        region_id: int = 252,
        tournament_id: int = 2,
        season_id: int = 10743,
        competition: str = "Premier League",
        competition_id: str = "eng.1",
        season: str = "2025-2026",
        scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
        cache_dir: Path | str | None = None,
        max_concurrency: int = 1,
        max_retry: int = 2,
    ) -> None:
        self.stage_id       = stage_id
        self.region_id      = region_id
        self.tournament_id  = tournament_id
        self.season_id      = season_id
        self.competition    = competition
        self.competition_id = competition_id
        self.season         = season
        self.scopes         = scopes
        self.max_retry      = max_retry
        # max_concurrency is documented but always 1 (Playwright sequential)
        self.max_concurrency = max(
            1,
            int(os.environ.get("WHO_SCORED_MAX_CONCURRENCY", max_concurrency)),
        )

        if cache_dir is None:
            self._cache_dir = _PROJECT_ROOT / "ws_cache"
        else:
            self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)

    # ── Cache helpers ─────────────────────────────────────────────────────────

    @property
    def cache_file(self) -> Path:
        """Path: ws_cache/{competition_id}_{season}.json"""
        safe_season = self.season.replace("/", "-")
        return self._cache_dir / f"{self.competition_id}_{safe_season}.json"

    def load_cache(self) -> dict[str, dict]:
        """Load existing cache. Returns {} if file doesn't exist."""
        if not self.cache_file.exists():
            return {}
        try:
            return json.loads(self.cache_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"[WS-SCRAPER] Failed to load cache {self.cache_file}: {exc}")
            return {}

    def save_cache(self, cache: dict[str, dict]) -> None:
        """Atomic write: write to .tmp then rename."""
        tmp = self.cache_file.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(cache, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.cache_file)
        except Exception as exc:
            logger.error(f"[WS-SCRAPER] Failed to save cache {self.cache_file}: {exc}")

    def cache_key(self, scope: str, category: str, subfilter: str, rate_mode: str) -> str:
        """Canonical cache key for a combination."""
        return f"{scope}_{category}_{subfilter}_{rate_mode}"

    # ── Combination list builder ──────────────────────────────────────────────

    def build_combination_list(
        self,
        discovered_categories: list[dict],
        discovered_subcats: dict[str, list[dict]],
        mode: str = "full_detailed",
        cache: dict[str, dict] | None = None,
    ) -> list[tuple[str, str, str, str]]:
        """
        Build sorted combination list: [(scope, category, subfilter, rate_mode), ...]

        Modes:
        - full_detailed / full_scrape:   all scopes × all categories × all subfilters × all rate_modes
        - critical_first:                CRITICAL_CATEGORIES first (per_game/per90/total only), then rest
        - scrape_missing_only / refresh_missing:
                                         only combinations NOT in cache with status OK
        - scrape_failed_only / refresh_failed:
                                         only combinations with status FAILED or EMPTY in cache
        - scrape_home_away_only:         only Home/Away scopes (skip Overall)
        """
        from backend.scraper.whoscored_http import _RATE_MODE_MAP
        all_rate_modes = list(_RATE_MODE_MAP.values())  # ["per_game","per90","every_x_minute","total"]

        # Determine effective scopes
        if mode == "scrape_home_away_only":
            effective_scopes = [s for s in self.scopes if s != "Overall"]
        else:
            effective_scopes = list(self.scopes)

        combos: list[tuple[str, str, str, str]] = []
        for scope in effective_scopes:
            for cat in discovered_categories:
                cat_val = cat["value"]
                subcats = discovered_subcats.get(cat_val, [{"value": "default"}])
                for sub in subcats:
                    sub_val = sub["value"]
                    for rm in all_rate_modes:
                        combos.append((scope, cat_val, sub_val, rm))

        cache = cache or {}

        if mode in ("scrape_missing_only", "refresh_missing"):
            ok_keys = {k for k, v in cache.items() if v.get("status") == "OK"}
            combos = [c for c in combos if self.cache_key(*c) not in ok_keys]

        elif mode in ("scrape_failed_only", "refresh_failed"):
            failed_keys = {k for k, v in cache.items() if v.get("status") in ("FAILED", "EMPTY")}
            combos = [c for c in combos if self.cache_key(*c) in failed_keys]

        elif mode == "critical_first":
            critical = set(self.CRITICAL_CATEGORIES)
            priority: list[tuple[str, str, str, str]] = []
            rest:     list[tuple[str, str, str, str]] = []
            for scope, cat_val, sub_val, rm in combos:
                if cat_val in critical and rm in self.CRITICAL_RATE_MODES:
                    priority.append((scope, cat_val, sub_val, rm))
                else:
                    rest.append((scope, cat_val, sub_val, rm))
            combos = priority + rest

        # full_detailed / full_scrape / scrape_home_away_only → return all combos as-is

        return combos

    # ── Main scrape entry ─────────────────────────────────────────────────────

    def scrape(
        self,
        mode: str = "scrape_missing_only",
        force_refresh: bool = False,
        close_after: bool = True,
    ) -> dict:
        """
        Main entry point. Scrapes WhoScored Detailed tab with cache-aware resume.

        Steps:
        1. Load existing cache from disk
        2. Discover categories and subcategories (first we need to run get_detailed_stats_full
           with empty scopes to discover — actually we pass scopes and let the async function
           discover categories on first scope navigation, then re-use for all scopes)
        3. Build skip_keys: combinations already OK in cache (unless force_refresh)
        4. Wire on_result callback that writes each result immediately to cache
        5. Call get_detailed_stats_full with skip_keys + on_result
        6. Process retry queue: re-scrape FAILED combinations up to max_retry times
        7. Build and return audit

        Args:
            mode:          One of full_scrape, scrape_missing_only, scrape_failed_only,
                           scrape_home_away_only, critical_first, refresh_failed,
                           refresh_missing. Default: scrape_missing_only.
            force_refresh: If True, skip_keys is always empty (re-scrape everything).
            close_after:   Close browser session after scraping.

        Returns:
            {
                "meta": {...},
                "raw_records": [...],    # normalized long-format from cache
                "audit": {
                    "summary": {
                        "total_combinations_expected": N,
                        "skipped_by_cache":            N,
                        "scraped_success":             N,
                        "scraped_failed":              N,
                        "elapsed_seconds":             N,
                        "avg_request_seconds":         N,
                        "concurrency_used":            1,
                        "estimated_time_saved_seconds": N,
                    },
                    "coverage": {...},
                    ...
                },
            }
        """
        from backend.scraper.whoscored_http import get_detailed_stats_full, close_session

        t_start = time.monotonic()
        cache   = self.load_cache()

        logger.info(
            f"[WS-SCRAPER] Starting scrape: mode={mode} force_refresh={force_refresh} "
            f"competition={self.competition_id} season={self.season} "
            f"stage={self.stage_id} cache_entries={len(cache)}"
        )

        # Determine effective scopes
        if mode == "scrape_home_away_only":
            effective_scopes = tuple(s for s in self.scopes if s != "Overall")
        else:
            effective_scopes = self.scopes

        # Build skip_keys: everything already OK in cache (unless force_refresh or full_scrape)
        if force_refresh or mode in ("full_scrape", "full_detailed"):
            skip_keys: set[str] = set()
        elif mode in ("scrape_failed_only", "refresh_failed"):
            # Only scrape FAILED/EMPTY — skip everything else (OK and truly absent)
            all_ok = {k for k, v in cache.items() if v.get("status") == "OK"}
            # Absent keys are not skipped here — they'll be scraped
            # Keys present but not FAILED/EMPTY are also skipped
            skip_keys = {k for k, v in cache.items() if v.get("status") not in ("FAILED", "EMPTY")}
        else:
            # scrape_missing_only / critical_first / scrape_home_away_only / refresh_missing
            skip_keys = {k for k, v in cache.items() if v.get("status") == "OK"}

        n_skipped_before = len(skip_keys)

        # Track retry candidates: keys that come back FAILED from this run
        retry_queue: list[dict] = []
        retry_counts: dict[str, int] = {}

        # on_result callback: called per combination immediately after AJAX
        def _on_result(record: dict) -> None:
            if record["parse_status"] == "SKIPPED":
                return
            key = self.cache_key(
                record["scope"], record["category"],
                record["subfilter"], record["rate_mode"],
            )
            cache[key] = {
                "status":         record["parse_status"],
                "scraped_at":     datetime.now(tz=timezone.utc).isoformat(),
                "teams":          record.get("teams", []),
                "request_url":    record.get("request_url", ""),
                "error_message":  record.get("error_message"),
                "scope":          record["scope"],
                "category":       record["category"],
                "category_group": record.get("category_group", ""),
                "subfilter":      record["subfilter"],
                "rate_mode":      record["rate_mode"],
            }
            self.save_cache(cache)

            # Queue FAILED for retry (outside AJAX — retry handled post-main-loop)
            if record["parse_status"] == "FAILED":
                retry_queue.append(record)

        raw_result: dict = {}
        try:
            raw_result = get_detailed_stats_full(
                stage_id=self.stage_id,
                region_id=self.region_id,
                tournament_id=self.tournament_id,
                season_id=self.season_id,
                scopes=effective_scopes,
                skip_keys=skip_keys if skip_keys else None,
                on_result=_on_result,
            )
        finally:
            # Retry loop: re-scrape FAILED combinations up to max_retry times
            # We re-use a fresh get_detailed_stats_full call with targeted skip_keys
            if retry_queue and self.max_retry > 0:
                logger.info(
                    f"[WS-SCRAPER] Retry pass: {len(retry_queue)} FAILED combinations"
                )
                for attempt in range(1, self.max_retry + 1):
                    still_failed = [
                        r for r in retry_queue
                        if retry_counts.get(
                            self.cache_key(r["scope"], r["category"], r["subfilter"], r["rate_mode"]),
                            0,
                        ) < attempt
                    ]
                    if not still_failed:
                        break
                    logger.info(
                        f"[WS-SCRAPER] Retry attempt {attempt}/{self.max_retry}: "
                        f"{len(still_failed)} combos"
                    )
                    time.sleep(3)
                    # Build skip_keys = everything NOT in still_failed
                    retry_failed_keys = {
                        self.cache_key(r["scope"], r["category"], r["subfilter"], r["rate_mode"])
                        for r in still_failed
                    }
                    # Scope/category sets for retry (minimal navigation)
                    retry_scopes = tuple(dict.fromkeys(r["scope"] for r in still_failed))
                    retry_skip = {
                        k for k in (skip_keys | {
                            self.cache_key(r["scope"], r["category"], r["subfilter"], r["rate_mode"])
                            for r in retry_queue
                        })
                        if k not in retry_failed_keys
                    }
                    # Add OK cache keys so we skip them during retry
                    retry_skip |= {k for k, v in cache.items() if v.get("status") == "OK"}

                    try:
                        _retry_result = get_detailed_stats_full(
                            stage_id=self.stage_id,
                            region_id=self.region_id,
                            tournament_id=self.tournament_id,
                            season_id=self.season_id,
                            scopes=retry_scopes,
                            skip_keys=retry_skip,
                            on_result=_on_result,
                        )
                        for r in still_failed:
                            k = self.cache_key(
                                r["scope"], r["category"], r["subfilter"], r["rate_mode"]
                            )
                            retry_counts[k] = attempt
                    except Exception as retry_exc:
                        logger.error(f"[WS-SCRAPER] Retry attempt {attempt} failed: {retry_exc}")
                        break

            if close_after:
                try:
                    close_session()
                except Exception:
                    pass

        t_elapsed = time.monotonic() - t_start

        # Compute audit stats from final cache
        all_recs      = raw_result.get("records", [])
        categories    = raw_result.get("categories", [])
        n_scraped_ok  = sum(1 for r in all_recs if r["parse_status"] == "OK")
        n_scraped_fail= sum(1 for r in all_recs if r["parse_status"] == "FAILED")
        n_skipped     = sum(1 for r in all_recs if r["parse_status"] == "SKIPPED")
        n_scraped     = sum(1 for r in all_recs if r["parse_status"] not in ("SKIPPED",))
        avg_req       = (t_elapsed / n_scraped) if n_scraped > 0 else 0.0
        # Estimate time saved: each cached hit would have taken avg_req seconds
        est_saved     = n_skipped * avg_req if avg_req > 0 else n_skipped * 9.0

        # Build normalized records from cache (all OK entries)
        raw_records = self.export_from_cache(cache, categories)

        # Build adapter-style audit over exported records
        adapter = WhoScoredDetailedAdapter(
            stage_id=self.stage_id,
            region_id=self.region_id,
            tournament_id=self.tournament_id,
            season_id=self.season_id,
            competition=self.competition,
            season=self.season,
            scopes=self.scopes,
        )
        adapter_audit = adapter._audit(raw_records, categories)

        audit: dict = {
            "summary": {
                "total_combinations_expected": len(all_recs),
                "skipped_by_cache":            n_skipped,
                "scraped_success":             n_scraped_ok,
                "scraped_failed":              n_scraped_fail,
                "elapsed_seconds":             round(t_elapsed, 1),
                "avg_request_seconds":         round(avg_req, 2),
                "concurrency_used":            1,
                "estimated_time_saved_seconds": round(est_saved, 1),
            },
            "coverage":       adapter_audit.get("coverage", {}),
            "teams_per_category_overall": adapter_audit.get("teams_per_category_overall", {}),
            "errors":         adapter_audit.get("errors", []),
            "adapter_summary": adapter_audit.get("summary", {}),
        }

        return {
            "meta": {
                "stage_id":       self.stage_id,
                "competition":    self.competition,
                "competition_id": self.competition_id,
                "season":         self.season,
                "scraped_at":     datetime.now(tz=timezone.utc).isoformat(),
                "source":         "whoscored",
                "categories":     categories,
                "formation":      "All",
                "minutes":        "0-90",
                "scopes":         list(self.scopes),
                "cache_file":     str(self.cache_file),
                "mode":           mode,
                "force_refresh":  force_refresh,
            },
            "raw_records": raw_records,
            "audit":       audit,
        }

    # ── Cache export ──────────────────────────────────────────────────────────

    def export_from_cache(
        self,
        cache: dict[str, dict],
        categories: list[dict] | None = None,
    ) -> list[dict]:
        """
        Convert OK cache entries to long-format normalized records.

        Builds pseudo-records in the same structure that WhoScoredDetailedAdapter._normalize
        produces, by reconstructing from cached teams data.
        """
        scraped_at = datetime.now(tz=timezone.utc).isoformat()
        records: list[dict] = []

        for key, entry in cache.items():
            if entry.get("status") != "OK":
                continue
            scope        = entry.get("scope", "")
            cat          = entry.get("category", "")
            cat_group    = entry.get("category_group", "")
            subfilter    = entry.get("subfilter", "")
            rate_mode    = entry.get("rate_mode", "")
            teams        = entry.get("teams", [])
            req_url      = entry.get("request_url", "")

            if not teams:
                continue

            fk = _fmap_key(cat, subfilter)
            for team in teams:
                team_id   = team.get("teamId")
                team_name = team.get("teamName") or team.get("name") or str(team_id)
                apps      = _safe_float(team.get("apps"))
                rating    = _safe_float(team.get("rating"))

                metrics_raw = {
                    k: v
                    for k, v in team.items()
                    if k not in _META_KEYS and v is not None
                }

                # Normalize field names
                metrics_norm_full: dict = {}
                for raw_key, value in metrics_raw.items():
                    field_map = _FIELD_MAP.get(fk, {})
                    norm_key  = field_map.get(raw_key, raw_key)
                    metrics_norm_full[norm_key] = _safe_float(value) if value is not None else None

                derived = _compute_derived(fk, metrics_norm_full)

                records.append({
                    "source":             "whoscored",
                    "scraped_at":         scraped_at,
                    "scope":              scope,
                    "category_group":     cat_group,
                    "category":           cat,
                    "subfilter":          subfilter,
                    "rate_mode":          rate_mode,
                    "formation":          "All",
                    "minutes":            "0-90",
                    "team_id":            team_id,
                    "team_name":          team_name,
                    "apps":               apps,
                    "metrics_raw":        metrics_raw,
                    "metrics_normalized": metrics_norm_full,
                    "derived":            derived,
                    "rating":             rating,
                    "parse_status":       "OK",
                    "error_message":      None,
                    "request_url":        req_url,
                    "valid_apps_per_metric": {
                        k: apps if v is not None else None
                        for k, v in metrics_norm_full.items()
                    },
                })

        return records

    def _on_result_callback(self, cache: dict, record: dict) -> None:
        """
        Called per combination. Updates cache dict and saves immediately.

        This is the canonical callback implementation; it's used internally
        in scrape() but exposed here for external usage if needed.
        """
        if record["parse_status"] == "SKIPPED":
            return
        key = self.cache_key(
            record["scope"], record["category"],
            record["subfilter"], record["rate_mode"],
        )
        cache[key] = {
            "status":         record["parse_status"],
            "scraped_at":     datetime.now(tz=timezone.utc).isoformat(),
            "teams":          record.get("teams", []),
            "request_url":    record.get("request_url", ""),
            "error_message":  record.get("error_message"),
            "scope":          record["scope"],
            "category":       record["category"],
            "category_group": record.get("category_group", ""),
            "subfilter":      record["subfilter"],
            "rate_mode":      record["rate_mode"],
        }
        self.save_cache(cache)
