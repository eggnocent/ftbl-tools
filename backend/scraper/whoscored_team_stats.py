"""
WhoScoredTeamStatsAdapter — Phase 1 (shadow capture)

Mengambil team statistics dari WhoScored (semua tab + scope) dan
memetakannya ke format terstandarisasi dengan metadata source.

Phase 1 constraints:
- Tidak menulis ke production TeamStats table
- source = "whoscored" wajib di setiap record
- N/A fields tidak di-average atau diisi 0 → None
- Output: list of per-team dicts, ready untuk di-diff dengan Sofascore stats

Field naming conventions:
- Semua field per-match: suffix _pm  (e.g. goals_pm, xg_pm)
- Semua field total (season):  suffix _total (e.g. xg_total, shots_for_total)
- WS xGDiff sign: goals − xG (positif = over-perform, negatif = under-perform)

Usage:
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    adapter = WhoScoredTeamStatsAdapter(
        stage_id=22076, region_id=252, tournament_id=2, season_id=9618,
        competition="Premier League", season="2024-2025",
    )
    records = adapter.fetch()
    for r in records:
        print(r["team_name"], r["scope"], r["goals_pm"], r["xg_pm"])
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ─── Field constants ──────────────────────────────────────────────────────────

_SUMMARY_FIELDS = [
    "rating", "apps", "goal", "yellowCard", "redCard",
    "shotsPerGame", "aerialWonPerGame", "possession", "passSuccess",
]

_DEFENSIVE_FIELDS = [
    "rating", "apps",
    "tacklePerGame", "interceptionPerGame", "foulsPerGame",
    "offsideGivenPerGame", "shotsConcededPerGame",
]

_OFFENSIVE_FIELDS = [
    "rating", "apps",
    "shotsPerGame", "shotOnTargetPerGame", "dribbleWonPerGame", "foulGivenPerGame",
]

# xG For tab (category=xg-teamstats, against=false)
_XG_FIELDS = ["rating", "apps", "xG", "goalExcOwn", "totalShots", "xGDiff", "xGPerShot"]

# xGA tab (category=xg-teamstats, against=true) — same column names, opponent perspective
_XGA_FIELDS = _XG_FIELDS

_META_FIELDS = frozenset([
    "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName", "ranking",
])


def _safe(row: dict, key: str) -> float | None:
    """Return float or None; treat 0.0 as legitimate value (not N/A)."""
    v = row.get(key)
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rate(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


class WhoScoredTeamStatsAdapter:
    """
    Fetch + transform WhoScored team stats ke format terstandarisasi.

    Default scopes: Overall, Home, Away (semua).
    Home/Away replay via JS-fetch reusing Angular session headers — sudah ada di whoscored_http.
    """

    def __init__(
        self,
        stage_id: int,
        region_id: int,
        tournament_id: int,
        season_id: int,
        competition: str,
        season: str,
        scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    ) -> None:
        self.stage_id      = stage_id
        self.region_id     = region_id
        self.tournament_id = tournament_id
        self.season_id     = season_id
        self.competition   = competition
        self.season        = season
        self.scopes        = scopes

    def fetch(self, close_after: bool = False, include_xg_venue: bool = True) -> list[dict]:
        """
        Scrape WhoScored stats + return list of per-team records (one per team × scope).

        Satu navigate + tab-click untuk Overall, lalu JS-fetch replay untuk Home/Away.
        ~40–60 detik untuk 3 scope × 5 tab.
        """
        from backend.scraper.whoscored_http import get_team_stats_full, close_session

        t0 = time.time()
        logger.info(
            f"[WS-STATS] Fetch stage_id={self.stage_id} competition='{self.competition}' "
            f"season='{self.season}' scopes={self.scopes}"
        )

        try:
            raw = get_team_stats_full(
                stage_id=self.stage_id,
                region_id=self.region_id,
                tournament_id=self.tournament_id,
                season_id=self.season_id,
                scopes=self.scopes,
            )
            logger.info(f"[WS-STATS] League stats done in {time.time()-t0:.1f}s")
        finally:
            if close_after:
                close_session()

        records = self._transform(raw)
        logger.info(f"[WS-STATS] Transformed {len(records)} records in {time.time()-t0:.1f}s total")
        return records

    # ─── Private helpers ───────────────────────────────────────────────────────

    def _transform(self, raw: dict[str, dict[str, list]]) -> list[dict]:
        """
        Transform raw tab data → list of flat per-team records.
        raw: {scope: {tab_label: [team_row, ...]}}
        """
        records = []
        scraped_at = datetime.now(tz=timezone.utc).isoformat()

        for scope in self.scopes:
            scope_data = raw.get(scope, {})
            if not scope_data:
                logger.warning(f"[WS-STATS] Scope '{scope}' kosong — dilewati")
                continue

            summary_idx   = _index_by_team(scope_data.get("summary",   []))
            defensive_idx = _index_by_team(scope_data.get("defensive", []))
            offensive_idx = _index_by_team(scope_data.get("offensive", []))
            xg_idx        = _index_by_team(scope_data.get("xg",        []))
            xga_idx       = _index_by_team(scope_data.get("xga",       []))

            all_team_ids = (
                set(summary_idx) | set(defensive_idx)
                | set(offensive_idx) | set(xg_idx) | set(xga_idx)
            )

            for tid in all_team_ids:
                s  = summary_idx.get(tid, {})
                d  = defensive_idx.get(tid, {})
                o  = offensive_idx.get(tid, {})
                xg = xg_idx.get(tid, {})
                xa = xga_idx.get(tid, {})

                team_name = (
                    s.get("teamName") or d.get("teamName")
                    or o.get("teamName") or str(tid)
                )
                record = self._build_record(
                    scope=scope,
                    scraped_at=scraped_at,
                    team_id=tid,
                    team_name=team_name,
                    s=s, d=d, o=o, xg=xg, xa=xa,
                )
                records.append(record)

        return records

    def _build_record(
        self,
        scope: str,
        scraped_at: str,
        team_id: int,
        team_name: str,
        s: dict, d: dict, o: dict, xg: dict, xa: dict,
    ) -> dict:
        # apps: prefer Summary, fallback xG, floor 1 (safe denominator)
        apps     = _safe(s or xg, "apps") or 1
        xa_apps  = _safe(xa, "apps") or apps

        # ── Summary tab ───────────────────────────────────────────────────────
        rating        = _safe(s, "rating")
        goals_total   = _safe(s, "goal")          # total goals (incl. OG)
        goals_pm      = _rate(goals_total, apps)
        yellow_total  = _safe(s, "yellowCard")
        red_total     = _safe(s, "redCard")
        shots_pm      = _safe(s, "shotsPerGame") or _safe(o, "shotsPerGame")
        aerial_won_pm = _safe(s, "aerialWonPerGame")
        possession    = _safe(s, "possession")    # fraction 0–1
        pass_pct      = _safe(s, "passSuccess")   # fraction 0–1

        # ── Defensive tab ─────────────────────────────────────────────────────
        tackle_pm         = _safe(d, "tacklePerGame")
        interception_pm   = _safe(d, "interceptionPerGame")
        fouls_pm          = _safe(d, "foulsPerGame")
        offside_given_pm  = _safe(d, "offsideGivenPerGame")
        shots_conceded_pm = _safe(d, "shotsConcededPerGame")

        # ── Offensive tab ─────────────────────────────────────────────────────
        shots_on_target_pm = _safe(o, "shotOnTargetPerGame")
        dribble_won_pm     = _safe(o, "dribbleWonPerGame")
        foul_given_pm      = _safe(o, "foulGivenPerGame")

        # ── xG For tab (against=false) ────────────────────────────────────────
        xg_total           = _safe(xg, "xG")
        xg_pm              = _rate(xg_total, apps)
        xg_per_shot_for    = _safe(xg, "xGPerShot")
        shots_for_total    = _safe(xg, "totalShots")
        goals_excl_own_total = _safe(xg, "goalExcOwn")  # goals scored, excl. own-goals
        # WS xGDiff = goalExcOwn − xG (positive = team scored more than expected)
        xg_diff_for        = _safe(xg, "xGDiff")

        # ── xGA tab (against=true) ────────────────────────────────────────────
        xga_total             = _safe(xa, "xG")
        xga_pm                = _rate(xga_total, xa_apps)
        xga_per_shot_against  = _safe(xa, "xGPerShot")
        shots_against_total   = _safe(xa, "totalShots")
        goals_conceded_total  = _safe(xa, "goalExcOwn")  # goals conceded, excl. own-goals
        # WS xGDiff (against) = goalsConceded − xGA (positive = team conceded more than expected)
        xg_diff_against       = _safe(xa, "xGDiff")

        # ── Derived fields ────────────────────────────────────────────────────
        shot_on_target_rate = _rate(shots_on_target_pm, shots_pm)

        # goals_for_minus_xg: WS sign convention = goals − xG (same as xg_diff_for)
        # Computed from totals for precision, then divided by apps
        goals_for_minus_xg_total = (
            goals_excl_own_total - xg_total
            if goals_excl_own_total is not None and xg_total is not None
            else None
        )
        goals_for_minus_xg_pm = _rate(goals_for_minus_xg_total, apps)

        goals_against_minus_xga_total = (
            goals_conceded_total - xga_total
            if goals_conceded_total is not None and xga_total is not None
            else None
        )
        goals_against_minus_xga_pm = _rate(goals_against_minus_xga_total, xa_apps)

        # ── valid_apps_per_metric ─────────────────────────────────────────────
        # For each metric: how many matches contributed to it.
        # All per-match fields from the same tab share the same apps count.
        # None means the metric itself was missing (N/A or tab unavailable).
        valid_apps_per_metric = {
            # Summary
            "goals_pm":          apps if goals_total is not None else None,
            "yellow_pm":         apps if yellow_total is not None else None,
            "red_pm":            apps if red_total is not None else None,
            "shots_pm":          apps if shots_pm is not None else None,
            "aerial_won_pm":     apps if aerial_won_pm is not None else None,
            "possession":        apps if possession is not None else None,
            "pass_pct":          apps if pass_pct is not None else None,
            "rating":            apps if rating is not None else None,
            # Defensive
            "shots_conceded_pm": apps if shots_conceded_pm is not None else None,
            "tackle_pm":         apps if tackle_pm is not None else None,
            "interception_pm":   apps if interception_pm is not None else None,
            "fouls_pm":          apps if fouls_pm is not None else None,
            "offside_given_pm":  apps if offside_given_pm is not None else None,
            # Offensive
            "shots_on_target_pm": apps if shots_on_target_pm is not None else None,
            "dribble_won_pm":     apps if dribble_won_pm is not None else None,
            "foul_given_pm":      apps if foul_given_pm is not None else None,
            "shot_on_target_rate": apps if shot_on_target_rate is not None else None,
            # xG For
            "xg_pm":                   apps if xg_total is not None else None,
            "xg_total":                apps if xg_total is not None else None,
            "xg_per_shot_for":         apps if xg_per_shot_for is not None else None,
            "shots_for_total":         apps if shots_for_total is not None else None,
            "goals_excl_own_total":    apps if goals_excl_own_total is not None else None,
            "xg_diff_for":             apps if xg_diff_for is not None else None,
            "goals_for_minus_xg_pm":   apps if goals_for_minus_xg_pm is not None else None,
            # xGA
            "xga_pm":                       xa_apps if xga_total is not None else None,
            "xga_total":                    xa_apps if xga_total is not None else None,
            "xga_per_shot_against":         xa_apps if xga_per_shot_against is not None else None,
            "shots_against_total":          xa_apps if shots_against_total is not None else None,
            "goals_conceded_total":         xa_apps if goals_conceded_total is not None else None,
            "xg_diff_against":              xa_apps if xg_diff_against is not None else None,
            "goals_against_minus_xga_pm":   xa_apps if goals_against_minus_xga_pm is not None else None,
        }

        # ── tab_availability + completeness ───────────────────────────────────
        tab_availability = {
            "summary":   bool(s),
            "defensive": bool(d),
            "offensive": bool(o),
            "xg":        bool(xg),
            "xga":       bool(xa),
        }
        n_tabs = sum(tab_availability.values())
        field_completeness = round(n_tabs / len(tab_availability), 2)

        return {
            # ── Identity / metadata ───────────────────────────────────────────
            "source":      "whoscored",
            "scraped_at":  scraped_at,
            "competition": self.competition,
            "season":      self.season,
            "scope":       scope,
            "team_id":     team_id,
            "team_name":   team_name,
            "apps":        apps,

            # ── Summary tab ───────────────────────────────────────────────────
            "rating":          rating,
            "goals_pm":        goals_pm,
            "yellow_pm":       _rate(yellow_total, apps),
            "red_pm":          _rate(red_total, apps),
            "shots_pm":        shots_pm,
            "aerial_won_pm":   aerial_won_pm,
            "possession":      possession,   # fraction 0–1
            "pass_pct":        pass_pct,     # fraction 0–1

            # ── Defensive tab ─────────────────────────────────────────────────
            "shots_conceded_pm":  shots_conceded_pm,
            "tackle_pm":          tackle_pm,
            "interception_pm":    interception_pm,
            "fouls_pm":           fouls_pm,
            "offside_given_pm":   offside_given_pm,

            # ── Offensive tab ─────────────────────────────────────────────────
            "shots_on_target_pm":  shots_on_target_pm,
            "dribble_won_pm":      dribble_won_pm,
            "foul_given_pm":       foul_given_pm,

            # ── xG For (xG tab, against=false) ───────────────────────────────
            "xg_total":              xg_total,
            "xg_pm":                 xg_pm,
            "xg_per_shot_for":       xg_per_shot_for,
            "shots_for_total":       shots_for_total,
            "goals_excl_own_total":  goals_excl_own_total,
            "xg_diff_for":           xg_diff_for,              # goals − xG (WS xGDiff)

            # ── xGA (xGA tab, against=true) ───────────────────────────────────
            "xga_total":                   xga_total,
            "xga_pm":                      xga_pm,
            "xga_per_shot_against":        xga_per_shot_against,
            "shots_against_total":         shots_against_total,
            "goals_conceded_total":        goals_conceded_total,
            "xg_diff_against":             xg_diff_against,    # goalsConceded − xGA (WS xGDiff)

            # ── Derived ───────────────────────────────────────────────────────
            "shot_on_target_rate":         shot_on_target_rate,
            "goals_for_minus_xg_total":    goals_for_minus_xg_total,
            "goals_for_minus_xg_pm":       goals_for_minus_xg_pm,
            "goals_against_minus_xga_total": goals_against_minus_xga_total,
            "goals_against_minus_xga_pm":    goals_against_minus_xga_pm,

            # ── Meta ──────────────────────────────────────────────────────────
            "tab_availability":       tab_availability,
            "field_completeness":     field_completeness,
            "valid_apps_per_metric":  valid_apps_per_metric,
        }


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _index_by_team(teams: list[dict]) -> dict[int, dict]:
    """Build {team_id: row_dict} from teamTableStats list."""
    idx: dict[int, dict] = {}
    for row in teams:
        tid = row.get("teamId")
        if tid is not None:
            idx[int(tid)] = row
    return idx
