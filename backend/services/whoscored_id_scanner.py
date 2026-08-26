"""WhoScored ID-only discovery scanner.

The scanner discovers provider-native competition, season, stage, team, and match
IDs from WhoScored pages/network responses. It intentionally does not read stats
cache files and does not call Sofascore or WhoScored statistics scrapers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    WhoScoredCompetition,
    WhoScoredMatch,
    WhoScoredStage,
    WhoScoredTeam,
    WhoScoredTeamAlias,
)

logger = logging.getLogger(__name__)

_PROVIDER = "whoscored"
_BASE = "https://www.whoscored.com"
_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
_PROJECT_ROOT = Path(__file__).parents[2]

_EXPECTED_TEAMS = {
    "bundesliga": 18,
    "ger.1": 18,
    "epl": 20,
    "premier-league": 20,
    "premier_league": 20,
    "eng.1": 20,
    "la-liga": 20,
    "la_liga": 20,
    "esp.1": 20,
    "serie-a": 20,
    "serie_a": 20,
    "ita.1": 20,
    "ligue-1": 18,
    "ligue_1": 18,
    "fra.1": 18,
    "ned.1": 18,
    "por.1": 18,
    "eng.2": 24,
    "esp.2": 22,
    "ita.2": 20,
    "ger.2": 18,
    "fra.2": 18,
    "jpn.1": 20,
    "tur.1": 18,
    "bra.1": 20,
    "sau.1": 18,
    "gre.1": 14,
    "rou.1": 16,
    "aus.1": 12,
    "chn.1": 16,
    "idn.1": 18,
    "col.1": 20,
    "uru.1": 16,
    "bra.2": 20,
    "ned.2": 20,
    "eng.3": 24,
    "eng.4": 24,
    "sco.2": 10,
    "tha.1": 16,
    "mys.1": 13,
    "410": 12,
    "825": 12,
    "170": 10,
    "172": 12,
    "971": 14,
}

_DYNAMIC_MATCH_COUNT_LEAGUES = {
    "uefa.champions",
    "uefa.europa",
    "uefa.europa.conf",
    "eng.fa",
    "eng.league_cup",
    "esp.copa_del_rey",
    "ita.coppa_italia",
    "ger.dfb_pokal",
    "fra.coupe_de_france",
    "ned.cup",
    "arg.copa",
    "usa.open",
    "concacaf.champions",
    "afc.champions",
    "conmebol.libertadores",
    "conmebol.sudamericana",
}

_INTERNATIONAL_COMPETITION_TYPES = {"international", "qualifier"}

_NATIONAL_TEAM_ALIASES = {
    "United States": ["USA", "USMNT"],
    "USA": ["United States", "USMNT"],
    "England": ["Three Lions"],
    "Netherlands": ["Holland"],
    "Czechia": ["Czech Republic"],
    "Czech Republic": ["Czechia"],
    "Republic of Ireland": ["Ireland"],
    "Ireland": ["Republic of Ireland"],
    "Bosnia and Herzegovina": ["Bosnia & Herzegovina", "Bosnia"],
    "Bosnia & Herzegovina": ["Bosnia and Herzegovina", "Bosnia"],
    "Ivory Coast": ["Cote d'Ivoire", "Côte d'Ivoire"],
    "Cote d'Ivoire": ["Ivory Coast", "Côte d'Ivoire"],
    "South Korea": ["Korea Republic", "Korea"],
    "Korea Republic": ["South Korea", "Korea"],
    "North Korea": ["Korea DPR"],
}

_TEAM_LINK_RE = re.compile(r"/teams/(\d+)/show/([^\"'?#\s<>]+)", re.IGNORECASE)
_MATCH_LINK_RE = re.compile(r"/matches/(\d+)/(?:live|matchreport|preview|show)/([^\"'?#\s<>]+)", re.IGNORECASE)
_COMP_URL_RE = re.compile(
    r"/Regions/(\d+)/Tournaments/(\d+)(?:/([^/?#]+))?",
    re.IGNORECASE,
)
_STAGE_URL_RE = re.compile(
    r"/Regions/(\d+)/Tournaments/(\d+)/Seasons/(\d+)/Stages/(\d+)(?:/(?:show/)?([^?#\"'<>\s]+))?",
    re.IGNORECASE,
)


@dataclass
class LeagueScanSeed:
    league_key_internal: str
    country: str | None = None
    competition_name: str | None = None
    season: str | None = None
    seed_url: str | None = None
    provider: str = _PROVIDER
    scan_matches: bool = True
    scan_teams: bool = True
    scan_stages: bool = True
    expected_teams: int | None = None
    expected_matches: int | None = None
    expected_matches_mode: str | None = None
    competition_type: str | None = None
    season_completeness: str | None = None
    is_national_team: bool = False
    confederation: str | None = None


@dataclass
class TeamCandidate:
    whoscored_team_id: int
    team_name: str
    team_slug: str | None = None
    team_url: str | None = None
    team_country: str | None = None
    country_name: str | None = None
    is_national_team: bool = False
    confederation: str | None = None
    discovery_source: str = "page_url"
    raw_payload: dict[str, Any] | None = None


@dataclass
class MatchCandidate:
    whoscored_match_id: int | None
    match_url: str | None = None
    home_team_id: int | None = None
    away_team_id: int | None = None
    home_team_name: str | None = None
    away_team_name: str | None = None
    kickoff_time: datetime | None = None
    status: str | None = None
    home_score: int | None = None
    away_score: int | None = None
    tournament_id: int | None = None
    neutral_venue: bool | None = None
    match_round: str | None = None
    match_group: str | None = None
    match_phase: str | None = None
    discovery_source: str = "page_url"
    raw_payload: dict[str, Any] | None = None
    scan_status: str = "OK"
    scan_error: str | None = None
    source_stage_id: str | None = None
    stage_verification_status: str | None = None


@dataclass
class StageCandidate:
    region_id: int | None = None
    tournament_id: int | None = None
    season_id: str | None = None
    season_name: str | None = None
    season_label: str | None = None
    stage_id: str | None = None
    stage_name: str | None = None
    stage_slug: str | None = None
    url: str | None = None
    discovery_source: str = "page_url"
    raw_payload: dict[str, Any] | None = None


@dataclass
class ScanPayload:
    url: str
    status: int | None = None
    source: str = "network"
    content_type: str | None = None
    data: Any | None = None
    text_excerpt: str | None = None


@dataclass
class LeagueScanResult:
    league_key_internal: str
    season: str | None
    region_id: int | None = None
    tournament_id: int | None = None
    season_id: str | None = None
    stage_id: str | None = None
    teams_found: int = 0
    matches_found: int = 0
    duplicate_match_ids: int = 0
    source_duplicate_match_ids: int = 0
    missing_match_ids: int = 0
    skipped_stage_matches: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    audit: dict[str, Any] | None = None


# ----------------------------- parsers -------------------------------------

def parse_competition_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    match = _COMP_URL_RE.search(url)
    if not match:
        return {}
    region_id, tournament_id, slug = match.groups()
    result = {
        "region_id": int(region_id),
        "tournament_id": int(tournament_id),
    }
    if slug:
        result["tournament_slug"] = slug
    return result


def parse_stage_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    match = _STAGE_URL_RE.search(url)
    if not match:
        return {}
    region_id, tournament_id, season_id, stage_id, slug = match.groups()
    return {
        "region_id": int(region_id),
        "tournament_id": int(tournament_id),
        "season_id": season_id,
        "stage_id": stage_id,
        "stage_slug": slug,
    }


def parse_team_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    match = _TEAM_LINK_RE.search(url)
    if not match:
        return {}
    team_id, slug = match.groups()
    return {
        "whoscored_team_id": int(team_id),
        "team_slug": slug,
        "team_url": _absolute_url(match.group(0)),
    }


def parse_match_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    match = _MATCH_LINK_RE.search(url)
    if not match:
        return {}
    match_id, slug = match.groups()
    return {
        "whoscored_match_id": int(match_id),
        "match_slug": slug,
        "match_url": _absolute_url(match.group(0)),
    }


def extract_stage_id_from_network_payload(payload: Any) -> str | None:
    for item in _walk_json(payload):
        if not isinstance(item, dict):
            continue
        for key in ("stageId", "stage_id", "stageID"):
            value = item.get(key)
            if value not in (None, ""):
                return str(value)
        url = item.get("url") or item.get("href")
        parsed = parse_stage_url(url) if isinstance(url, str) else {}
        if parsed.get("stage_id"):
            return str(parsed["stage_id"])
    return None


def expected_team_count(league_key: str | None, configured: int | None = None) -> int | None:
    if configured:
        return configured
    if not league_key:
        return None
    key = league_key.lower().replace(" ", "-")
    return _EXPECTED_TEAMS.get(key) or _EXPECTED_TEAMS.get(key.replace("-", "_"))


def expected_match_count(seed_or_key: LeagueScanSeed | str | None, expected_teams: int | None = None) -> int | None:
    if isinstance(seed_or_key, LeagueScanSeed):
        if seed_or_key.expected_matches is not None:
            return seed_or_key.expected_matches
        if seed_or_key.competition_type in _INTERNATIONAL_COMPETITION_TYPES:
            return None
        if seed_or_key.expected_matches_mode in {"dynamic", "unknown"}:
            return None
        league_key = seed_or_key.league_key_internal
        expected_teams = expected_team_count(league_key, seed_or_key.expected_teams)
    else:
        league_key = seed_or_key
    key = (league_key or "").lower().replace(" ", "-")
    if key in _DYNAMIC_MATCH_COUNT_LEAGUES:
        return None
    return expected_teams * (expected_teams - 1) if expected_teams else None


def canonical_season_key(season: str | None) -> str | None:
    if season is None:
        return None
    text = str(season).strip()
    if not text:
        return None
    match = re.search(r"(20\d{2})\s*[/\-]\s*(20\d{2}|\d{2})", text)
    if match:
        end = match.group(2)
        if len(end) == 2:
            end = f"20{end}"
        return f"{match.group(1)}-{end}"
    match = re.search(r"\b(20\d{2})\b", text)
    if match:
        return match.group(1)
    return text.replace("/", "-")


def expected_matches_mode_for(league_key: str | None, expected_matches: int | None) -> str:
    key = (league_key or "").lower().replace(" ", "-")
    if key in _DYNAMIC_MATCH_COUNT_LEAGUES:
        return "dynamic"
    if expected_matches is not None:
        return "fixed"
    return "unknown"


def is_international_seed(seed: LeagueScanSeed) -> bool:
    return seed.competition_type in _INTERNATIONAL_COMPETITION_TYPES or bool(seed.is_national_team)


def normalize_international_seed(seed: LeagueScanSeed) -> LeagueScanSeed:
    seed.expected_matches = None
    seed.expected_matches_mode = "dynamic"
    seed.season_completeness = seed.season_completeness or "UNKNOWN_OR_DYNAMIC"
    seed.is_national_team = True
    return seed


def fixture_count_status_for(
    *,
    expected_matches_mode: str,
    expected_matches: int | None,
    found_matches: int,
    missing_match_ids: int,
    missing_team_id: int,
    missing_kickoff_time: int,
    duplicate_match_ids: int,
) -> str:
    id_clean = (
        missing_match_ids == 0
        and missing_team_id == 0
        and missing_kickoff_time == 0
        and duplicate_match_ids == 0
    )
    if expected_matches_mode == "fixed":
        if id_clean and expected_matches is not None and found_matches == expected_matches:
            return "OK_FULL"
        return "WARN_PARTIAL"
    if expected_matches_mode == "dynamic":
        if id_clean and found_matches > 0:
            return "OK_ID_INTEGRITY"
        return "WARN_PARTIAL"
    if id_clean and found_matches > 0:
        return "OK_ID_INTEGRITY"
    return "WARN_PARTIAL"


def generate_team_aliases(name: str) -> list[str]:
    aliases = [name]
    compact = name
    for token in (" FC", " AFC", " CF", " SC", " 05"):
        if compact.endswith(token):
            compact = compact[: -len(token)].strip()
            aliases.append(compact)
    replacements = {
        "FC Koln": ["FC Cologne", "Koln", "Köln", "1. FC Köln"],
        "Bayern Munich": ["Bayern", "FC Bayern", "Bayern München"],
        "Hamburger SV": ["Hamburg SV", "Hamburg"],
        "Hoffenheim": ["TSG Hoffenheim", "1899 Hoffenheim"],
        "Borussia M.Gladbach": ["Borussia Monchengladbach", "Borussia Mönchengladbach", "Gladbach"],
    }
    aliases.extend(replacements.get(name, []))
    aliases.extend(_NATIONAL_TEAM_ALIASES.get(name, []))
    seen = set()
    result = []
    for alias in aliases:
        key = alias.casefold()
        if alias and key not in seen:
            result.append(alias)
            seen.add(key)
    return result


# ----------------------------- scanner -------------------------------------

class WhoscoredIdScanner:
    def __init__(self, headless: bool = True, page_wait_s: float = 4.0, max_network_items: int = 250) -> None:
        self.headless = headless
        self.page_wait_s = page_wait_s
        self.max_network_items = max_network_items

    def scan_league(self, db: Session, seed: LeagueScanSeed) -> LeagueScanResult:
        if is_international_seed(seed):
            normalize_international_seed(seed)
        result = asyncio.run(self._scan_league_async(seed))
        self._persist_scan(db, seed, result)
        audit_season = result["stage"].season_id if result.get("stage") and result["stage"].season_id else seed.season
        audit = audit_id_scan(db, seed.league_key_internal, audit_season)
        return LeagueScanResult(
            league_key_internal=seed.league_key_internal,
            season=seed.season,
            region_id=result["competition"].get("region_id"),
            tournament_id=result["competition"].get("tournament_id"),
            season_id=result["stage"].season_id if result.get("stage") else None,
            stage_id=result["stage"].stage_id if result.get("stage") else None,
            teams_found=len(result.get("teams", [])),
            matches_found=len([m for m in result.get("matches", []) if m.whoscored_match_id]),
            duplicate_match_ids=result.get("duplicate_match_ids", 0),
            source_duplicate_match_ids=result.get("source_duplicate_match_ids", 0),
            missing_match_ids=len([m for m in result.get("matches", []) if not m.whoscored_match_id]),
            skipped_stage_matches=result.get("skipped_stage_matches", []),
            warnings=result.get("warnings", []),
            audit=audit,
        )

    def discover_stages(self, seed: LeagueScanSeed) -> list[StageCandidate]:
        """Discover all provider-emitted stages without persisting a selection."""
        return asyncio.run(self._discover_stages_async(seed))

    async def _discover_stages_async(self, seed: LeagueScanSeed) -> list[StageCandidate]:
        if not seed.seed_url:
            raise ValueError("seed_url is required for WhoScored stage discovery")

        from playwright.async_api import async_playwright

        captured: list[ScanPayload] = []
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=self.headless)
            context = await browser.new_context(
                user_agent=_UA,
                viewport={"width": 1366, "height": 768},
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            await _load_saved_cookies(context)
            page = await context.new_page()

            async def on_response(response):
                if len(captured) >= self.max_network_items:
                    return
                url = response.url
                if "whoscored.com" not in url.lower():
                    return
                content_type = response.headers.get("content-type", "")
                if not _interesting_network_url(url, content_type):
                    return
                try:
                    response_text = await response.text()
                except Exception:
                    return
                data: Any | None = None
                if "json" in content_type or _looks_like_json(response_text):
                    try:
                        data = json.loads(response_text)
                    except Exception:
                        data = None
                captured.append(ScanPayload(
                    url=url,
                    status=response.status,
                    source="network",
                    content_type=content_type,
                    data=data,
                    text_excerpt=response_text[:200_000],
                ))

            page.on("response", on_response)
            try:
                await page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(1.5)
                await _dismiss_overlays(page)
                await page.goto(seed.seed_url, wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(self.page_wait_s)
                await _dismiss_overlays(page)
                snapshots = [await _snapshot_page(page, "seed_page")]
                return _discover_stages(seed, snapshots, captured)
            finally:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass
                await context.close()
                await browser.close()

    async def _scan_league_async(self, seed: LeagueScanSeed) -> dict[str, Any]:
        if not seed.seed_url:
            raise ValueError("seed_url is required for WhoScored ID scan")

        from playwright.async_api import async_playwright

        captured: list[ScanPayload] = []
        warnings: list[str] = []

        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=self.headless)
            context = await browser.new_context(
                user_agent=_UA,
                viewport={"width": 1366, "height": 768},
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            await _load_saved_cookies(context)
            page = await context.new_page()

            async def on_response(response):
                if len(captured) >= self.max_network_items:
                    return
                url = response.url
                if "whoscored.com" not in url.lower():
                    return
                content_type = response.headers.get("content-type", "")
                if not _interesting_network_url(url, content_type):
                    return
                try:
                    text = await response.text()
                except Exception:
                    return
                data: Any | None = None
                if "json" in content_type or _looks_like_json(text):
                    try:
                        data = json.loads(text)
                    except Exception:
                        data = None
                captured.append(ScanPayload(
                    url=url,
                    status=response.status,
                    source="network",
                    content_type=content_type,
                    data=data,
                    text_excerpt=text[:200_000],
                ))

            page.on("response", on_response)
            try:
                await page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(1.5)
                await _dismiss_overlays(page)
                await page.goto(seed.seed_url, wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(self.page_wait_s)
                await _dismiss_overlays(page)

                snapshots = [await _snapshot_page(page, "seed_page")]
                stage = _select_stage(seed, snapshots, captured)
                if seed.scan_stages and stage and stage.url and stage.url != page.url:
                    try:
                        await page.goto(stage.url, wait_until="domcontentloaded", timeout=60_000)
                        await asyncio.sleep(self.page_wait_s)
                        await _dismiss_overlays(page)
                        snapshots.append(await _snapshot_page(page, "stage_page"))
                    except Exception as exc:
                        warnings.append(f"stage_page_navigation_failed: {exc}")

                if seed.scan_matches:
                    await self._scan_fixture_months(page, seed, stage, snapshots, warnings)

                competition = parse_competition_url(seed.seed_url)
                if stage:
                    competition["region_id"] = stage.region_id or competition.get("region_id")
                    competition["tournament_id"] = stage.tournament_id or competition.get("tournament_id")
                teams = _extract_teams(seed, snapshots, captured, stage)
                matches = _extract_matches(seed, snapshots, captured, stage, teams)
                matches, skipped_stage_matches = _filter_matches_by_requested_stage(seed, stage, matches)
                expected = expected_team_count(seed.league_key_internal, seed.expected_teams)
                expected_matches = expected_match_count(seed)
                found_match_ids = len({m.whoscored_match_id for m in matches if m.whoscored_match_id})
                if seed.scan_matches and teams and expected_matches and found_match_ids < expected_matches:
                    await self._scan_team_pages_for_matches(page, teams, snapshots, warnings)
                    matches = _extract_matches(seed, snapshots, captured, stage, teams)
                    matches, skipped_stage_matches = _filter_matches_by_requested_stage(seed, stage, matches)
                matches, source_duplicate_match_ids = _dedupe_matches(matches)
                duplicate_match_ids = 0

                if seed.scan_teams and not teams:
                    warnings.append("no_team_ids_found")
                if seed.scan_matches and not matches:
                    warnings.append("no_match_ids_found")
                if expected and teams and len(teams) != expected:
                    warnings.append(f"team_count_mismatch: found={len(teams)} expected={expected}")
                if expected_matches and matches and len([m for m in matches if m.whoscored_match_id]) != expected_matches:
                    found = len([m for m in matches if m.whoscored_match_id])
                    warnings.append(f"match_count_mismatch: found={found} expected={expected_matches}")

                return {
                    "competition": competition,
                    "stage": stage,
                    "teams": teams,
                    "matches": matches,
                    "duplicate_match_ids": duplicate_match_ids,
                    "source_duplicate_match_ids": source_duplicate_match_ids,
                    "skipped_stage_matches": skipped_stage_matches,
                    "warnings": warnings,
                    "network_payloads": captured[:20],
                }
            finally:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass
                await context.close()
                await browser.close()

    async def _scan_fixture_months(
        self,
        page,
        seed: LeagueScanSeed,
        stage: StageCandidate | None,
        snapshots: list[dict],
        warnings: list[str],
    ) -> None:
        fixtures_url = _fixture_url(seed, stage)
        if fixtures_url:
            try:
                await page.goto(fixtures_url, wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(self.page_wait_s)
                await _dismiss_overlays(page)
                snapshots.append(await _snapshot_page(page, "fixtures:current"))
            except Exception as exc:
                warnings.append(f"fixtures_page_navigation_failed: {exc}")
                return
        else:
            for label in ("Fixtures", "Results", "Matches", "Scores & Fixtures", "Fixtures / Results"):
                clicked = await _click_by_text(page, label)
                if clicked:
                    await asyncio.sleep(self.page_wait_s)
                    snapshots.append(await _snapshot_page(page, f"tab:{label}"))
                    break

        bounds = _season_month_bounds(seed.season)
        visited = set()
        max_steps = 14
        for idx in range(max_steps):
            month_key = await _current_fixture_month(page)
            if month_key:
                if month_key in visited:
                    break
                visited.add(month_key)
                if idx > 0:
                    snapshots.append(await _snapshot_page(page, f"fixtures:{month_key[0]:04d}-{month_key[1]:02d}"))
                if bounds and month_key <= bounds[0]:
                    break
            changed = await _click_previous_fixture_month(page, month_key)
            if not changed:
                break

    async def _scan_team_pages_for_matches(
        self,
        page,
        teams: list[TeamCandidate],
        snapshots: list[dict],
        warnings: list[str],
    ) -> None:
        """Collect match links from team pages as an ID-only fallback."""
        for team in teams:
            if not team.team_url:
                continue
            try:
                await page.goto(team.team_url, wait_until="domcontentloaded", timeout=45_000)
                await asyncio.sleep(max(1.5, min(self.page_wait_s, 3.0)))
                await _dismiss_overlays(page)
                snapshots.append(await _snapshot_page(page, f"team:{team.whoscored_team_id}"))
                for label in ("Fixtures", "Results", "Matches"):
                    clicked = await _click_by_text(page, label)
                    if clicked:
                        await asyncio.sleep(max(1.0, min(self.page_wait_s, 2.5)))
                        snapshots.append(await _snapshot_page(page, f"team:{team.whoscored_team_id}:{label}"))
            except Exception as exc:
                warnings.append(f"team_page_scan_failed:{team.whoscored_team_id}:{exc}")

    def _persist_scan(self, db: Session, seed: LeagueScanSeed, result: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        comp = result.get("competition") or {}
        stage: StageCandidate | None = result.get("stage")
        scan_status = "WARN" if result.get("warnings") else "OK"
        if seed.scan_stages and (not stage or not stage.stage_id):
            logger.warning(
                "[WS-ID] Skipping persistence for %s: stage_id missing",
                seed.league_key_internal,
            )
            return
        raw_excerpt = _json_excerpt({
            "warnings": result.get("warnings", []),
            "skipped_stage_matches": result.get("skipped_stage_matches", []),
            "source_duplicate_match_ids": result.get("source_duplicate_match_ids", 0),
            "seed_url": seed.seed_url,
            "network_urls": [p.url for p in result.get("network_payloads", [])],
        })

        season_id = stage.season_id if stage else seed.season
        season_label_raw = (stage.season_label if stage else None) or (stage.season_name if stage else None) or seed.season
        season_key_canonical = canonical_season_key(season_label_raw or season_id)
        expected_teams = expected_team_count(seed.league_key_internal, seed.expected_teams)
        expected_matches = expected_match_count(seed)
        found_match_ids = len({m.whoscored_match_id for m in result.get("matches", []) if m.whoscored_match_id})
        missing_match_ids = len([m for m in result.get("matches", []) if not m.whoscored_match_id])
        missing_team_id = len([
            m for m in result.get("matches", [])
            if m.whoscored_match_id and (m.home_team_id is None or m.away_team_id is None)
        ])
        missing_kickoff = len([m for m in result.get("matches", []) if m.whoscored_match_id and m.kickoff_time is None])
        duplicate_match_ids = int(result.get("duplicate_match_ids") or 0)
        expected_matches_mode = seed.expected_matches_mode or expected_matches_mode_for(seed.league_key_internal, expected_matches)
        fixture_count_status = fixture_count_status_for(
            expected_matches_mode=expected_matches_mode,
            expected_matches=expected_matches,
            found_matches=found_match_ids,
            missing_match_ids=missing_match_ids,
            missing_team_id=missing_team_id,
            missing_kickoff_time=missing_kickoff,
            duplicate_match_ids=duplicate_match_ids,
        )
        _upsert(db, WhoScoredCompetition, {
            "provider": _PROVIDER,
            "league_key_internal": seed.league_key_internal,
            "season_id": str(season_id) if season_id is not None else None,
        }, {
            "country": seed.country,
            "region_id": comp.get("region_id"),
            "region_name": seed.country,
            "tournament_id": comp.get("tournament_id"),
            "tournament_name": seed.competition_name,
            "tournament_slug": comp.get("tournament_slug"),
            "season_name": stage.season_name if stage else seed.season,
            "season_label": stage.season_label if stage else seed.season,
            "season_label_raw": season_label_raw,
            "season_key_canonical": season_key_canonical,
            "competition_type": seed.competition_type,
            "season_completeness": seed.season_completeness,
            "raw_url": seed.seed_url,
            "raw_request_params": _json({"seed": seed.__dict__}),
            "raw_payload_excerpt": raw_excerpt,
            "discovery_source": "page_url+network",
            "expected_matches_mode": expected_matches_mode,
            "fixture_count_status": fixture_count_status,
            "scan_status": scan_status,
            "scan_error": "; ".join(result.get("warnings", [])) or None,
            "status": scan_status,
            "updated_at": now,
        })

        if stage:
            _upsert(db, WhoScoredStage, {
                "provider": _PROVIDER,
                "league_key_internal": seed.league_key_internal,
                "season_id": str(stage.season_id) if stage.season_id is not None else None,
                "stage_id": str(stage.stage_id) if stage.stage_id is not None else None,
            }, {
                "stage_name": stage.stage_name,
                "stage_slug": stage.stage_slug,
                "region_id": stage.region_id or comp.get("region_id"),
                "tournament_id": stage.tournament_id or comp.get("tournament_id"),
                "competition_type": seed.competition_type,
                "season_completeness": seed.season_completeness,
                "raw_url": stage.url or seed.seed_url,
                "raw_request_params": _json({"seed_url": seed.seed_url}),
                "raw_payload_excerpt": _json_excerpt(stage.raw_payload),
                "discovery_source": stage.discovery_source,
                "expected_matches_mode": expected_matches_mode,
                "fixture_count_status": fixture_count_status,
                "scan_status": "OK" if stage.stage_id else "MISSING_ID",
                "scan_error": None if stage.stage_id else "stage_id_missing",
                "status": "OK" if stage.stage_id else "MISSING_ID",
                "updated_at": now,
            })

        stage_id = str(stage.stage_id) if stage and stage.stage_id is not None else None
        current_season_id = str(season_id) if season_id is not None else None
        if scan_status == "OK" and stage_id and current_season_id:
            for model in (WhoScoredStage, WhoScoredTeam, WhoScoredMatch):
                db.query(model).filter(
                    model.provider == _PROVIDER,
                    model.league_key_internal == seed.league_key_internal,
                    model.stage_id == stage_id,
                    model.season_id != current_season_id,
                ).update({
                    "scan_status": "STALE",
                    "scan_error": "superseded_by_provider_season_id",
                    "updated_at": now,
                }, synchronize_session=False)

        for team in result.get("teams", []):
            aliases = generate_team_aliases(team.team_name)
            _upsert(db, WhoScoredTeam, {
                "provider": _PROVIDER,
                "whoscored_team_id": team.whoscored_team_id,
                "season_id": str(season_id) if season_id is not None else None,
                "stage_id": stage_id,
            }, {
                "team_name": team.team_name,
                "team_slug": team.team_slug,
                "team_country": team.team_country or seed.country,
                "country_name": team.country_name or team.team_country or (team.team_name if seed.is_national_team else seed.country),
                "is_national_team": bool(team.is_national_team or seed.is_national_team),
                "confederation": team.confederation or seed.confederation,
                "league_key_internal": seed.league_key_internal,
                "canonical_team_name": team.team_name,
                "aliases": _json(aliases),
                "team_url": team.team_url,
                "raw_url": team.team_url,
                "raw_payload": _json(team.raw_payload),
                "raw_request_params": _json({"seed_url": seed.seed_url}),
                "raw_payload_excerpt": _json_excerpt(team.raw_payload),
                "discovery_source": team.discovery_source,
                "scan_status": "OK",
                "scan_error": None,
                "status": "OK",
                "updated_at": now,
            })
            for alias in aliases:
                _upsert(db, WhoScoredTeamAlias, {
                    "provider": _PROVIDER,
                    "whoscored_team_id": team.whoscored_team_id,
                    "alias": alias,
                }, {
                    "canonical_team_name": team.team_name,
                    "league_key_internal": seed.league_key_internal,
                    "season_id": str(season_id) if season_id is not None else None,
                    "stage_id": stage_id,
                    "source": "id_scan",
                })

        current_match_ids = {m.whoscored_match_id for m in result.get("matches", []) if m.whoscored_match_id is not None}
        if scan_status == "OK" and current_match_ids:
            db.query(WhoScoredMatch).filter(
                WhoScoredMatch.provider == _PROVIDER,
                WhoScoredMatch.league_key_internal == seed.league_key_internal,
                WhoScoredMatch.season_id == (str(season_id) if season_id is not None else seed.season),
                WhoScoredMatch.stage_id == stage_id,
                WhoScoredMatch.whoscored_match_id.isnot(None),
                ~WhoScoredMatch.whoscored_match_id.in_(current_match_ids),
            ).update({
                "scan_status": "STALE",
                "scan_error": "not_observed_in_latest_id_scan",
                "updated_at": now,
            }, synchronize_session=False)

        for match in result.get("matches", []):
            identity = {
                "provider": _PROVIDER,
                "whoscored_match_id": match.whoscored_match_id,
            }
            if match.whoscored_match_id is None:
                # SQLite unique constraints permit many NULLs. Use raw_url lookup for missing-ID rows.
                row = db.query(WhoScoredMatch).filter(
                    WhoScoredMatch.provider == _PROVIDER,
                    WhoScoredMatch.raw_url == match.match_url,
                    WhoScoredMatch.league_key_internal == seed.league_key_internal,
                ).first()
                if row is None:
                    row = WhoScoredMatch(**identity)
                    db.add(row)
            else:
                row = _get_or_create(db, WhoScoredMatch, identity)
            for key, value in {
                "league_key_internal": seed.league_key_internal,
                "season_id": str(season_id) if season_id is not None else seed.season,
                "stage_id": stage_id,
                "home_team_id": match.home_team_id,
                "away_team_id": match.away_team_id,
                "home_team_name": match.home_team_name,
                "away_team_name": match.away_team_name,
                "kickoff_time": match.kickoff_time,
                "status": match.status,
                "home_score": match.home_score,
                "away_score": match.away_score,
                "tournament_id": match.tournament_id or comp.get("tournament_id"),
                "neutral_venue": match.neutral_venue,
                "match_round": match.match_round,
                "match_group": match.match_group,
                "match_phase": match.match_phase,
                "actual_1x2": _actual_1x2(match.home_score, match.away_score),
                "actual_over_2_5": _actual_over25(match.home_score, match.away_score),
                "actual_btts": _actual_btts(match.home_score, match.away_score),
                "match_url": match.match_url,
                "raw_url": match.match_url,
                "raw_payload": _json(match.raw_payload),
                "raw_request_params": _json({"seed_url": seed.seed_url}),
                "raw_payload_excerpt": _json_excerpt(match.raw_payload),
                "discovery_source": match.discovery_source,
                "scan_status": match.scan_status if match.whoscored_match_id else "MISSING_ID",
                "scan_error": match.scan_error,
                "updated_at": now,
            }.items():
                setattr(row, key, value)
            # Capture provider state only when this provider match has already
            # been verified against a local match. Unmapped scan rows remain
            # discovery data and can never manufacture local identity.
            from backend.services.competition_state_ingestion import (
                capture_mapped_whoscored_match,
            )
            capture_mapped_whoscored_match(db, row, observed_at=now)
        db.commit()


class WhoscoredInternationalIdScanner(WhoscoredIdScanner):
    """ID-only scanner mode for international and national-team competitions."""

    def scan_competition(self, db: Session, seed: LeagueScanSeed) -> LeagueScanResult:
        return self.scan_league(db, normalize_international_seed(seed))

    def discover_competition_stages(self, seed: LeagueScanSeed) -> list[StageCandidate]:
        return asyncio.run(self._discover_competition_stages_async(normalize_international_seed(seed)))

    async def _discover_competition_stages_async(self, seed: LeagueScanSeed) -> list[StageCandidate]:
        if not seed.seed_url:
            raise ValueError("seed_url is required for WhoScored stage discovery")

        from playwright.async_api import async_playwright

        captured: list[ScanPayload] = []
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=self.headless)
            context = await browser.new_context(
                user_agent=_UA,
                viewport={"width": 1366, "height": 768},
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            await _load_saved_cookies(context)
            page = await context.new_page()

            async def on_response(response):
                if len(captured) >= self.max_network_items:
                    return
                url = response.url
                if "whoscored.com" not in url.lower():
                    return
                content_type = response.headers.get("content-type", "")
                if not _interesting_network_url(url, content_type):
                    return
                try:
                    text = await response.text()
                except Exception:
                    return
                data: Any | None = None
                if "json" in content_type or _looks_like_json(text):
                    try:
                        data = json.loads(text)
                    except Exception:
                        data = None
                captured.append(ScanPayload(
                    url=url,
                    status=response.status,
                    source="network",
                    content_type=content_type,
                    data=data,
                    text_excerpt=text[:200_000],
                ))

            page.on("response", on_response)
            try:
                await page.goto(_BASE + "/", wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(1.5)
                await _dismiss_overlays(page)
                await page.goto(seed.seed_url, wait_until="domcontentloaded", timeout=60_000)
                await asyncio.sleep(self.page_wait_s)
                await _dismiss_overlays(page)
                snapshots = [await _snapshot_page(page, "seed_page")]
                return _discover_stages(seed, snapshots, captured)
            finally:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass
                await context.close()
                await browser.close()


# ----------------------------- extraction ----------------------------------

def _select_stage(seed: LeagueScanSeed, snapshots: list[dict], payloads: list[ScanPayload]) -> StageCandidate | None:
    candidates = _stage_candidates(seed, snapshots, payloads)
    if not candidates:
        comp = parse_competition_url(seed.seed_url)
        return StageCandidate(
            region_id=comp.get("region_id"),
            tournament_id=comp.get("tournament_id"),
            season_id=seed.season,
            season_label=seed.season,
            stage_name=seed.competition_name,
            url=seed.seed_url,
            discovery_source="manual_seed",
            raw_payload={"seed_url": seed.seed_url},
        )

    preferred = None
    season_tokens = _season_tokens(seed.season)
    for cand in candidates.values():
        haystack = " ".join(str(x or "") for x in [cand.url, cand.stage_name, cand.stage_slug, cand.season_label, cand.season_name]).lower()
        if season_tokens and any(tok in haystack for tok in season_tokens):
            preferred = cand
            break
    if preferred is None:
        # Prefer a candidate with a stage ID and URL; otherwise first discovered.
        preferred = sorted(candidates.values(), key=lambda c: (c.stage_id is None, c.url is None))[0]
    comp = parse_competition_url(seed.seed_url)
    preferred.region_id = preferred.region_id or comp.get("region_id")
    preferred.tournament_id = preferred.tournament_id or comp.get("tournament_id")
    preferred.season_label = preferred.season_label or seed.season
    preferred.season_name = preferred.season_name or seed.season
    if not preferred.stage_name or preferred.stage_name.strip().lower() in {"summary", "fixtures", "results", "matches"}:
        preferred.stage_name = f"{seed.competition_name or seed.league_key_internal} {preferred.season_label or seed.season or ''}".strip()
    return preferred


def _discover_stages(seed: LeagueScanSeed, snapshots: list[dict], payloads: list[ScanPayload]) -> list[StageCandidate]:
    candidates = list(_stage_candidates(seed, snapshots, payloads).values())
    seed_stage = parse_stage_url(seed.seed_url)
    comp = parse_competition_url(seed.seed_url)
    target_region = seed_stage.get("region_id") or comp.get("region_id")
    target_tournament = seed_stage.get("tournament_id") or comp.get("tournament_id")
    target_season = seed_stage.get("season_id")
    if target_season is None:
        selected = _select_stage(seed, snapshots, payloads)
        target_season = selected.season_id if selected else None

    filtered: list[StageCandidate] = []
    for cand in candidates:
        cand.region_id = cand.region_id or target_region
        cand.tournament_id = cand.tournament_id or target_tournament
        cand.season_label = cand.season_label or seed.season
        cand.season_name = cand.season_name or seed.season
        if target_region and cand.region_id and cand.region_id != target_region:
            continue
        if target_tournament and cand.tournament_id and cand.tournament_id != target_tournament:
            continue
        if target_season and cand.season_id and str(cand.season_id) != str(target_season):
            continue
        if not cand.stage_id:
            continue
        if not cand.url and cand.region_id and cand.tournament_id and cand.season_id:
            slug = cand.stage_slug or _stage_slug_from_seed(seed)
            if slug:
                cand.url = (
                    f"{_BASE}/regions/{cand.region_id}/tournaments/{cand.tournament_id}"
                    f"/seasons/{cand.season_id}/stages/{cand.stage_id}/show/{slug}"
                )
        if cand.url:
            filtered.append(cand)

    seen = set()
    unique = []
    for cand in sorted(filtered, key=lambda c: (str(c.season_id or ""), _stage_sort_key(c.stage_id), str(c.stage_name or ""))):
        key = (str(cand.season_id), str(cand.stage_id))
        if key in seen:
            continue
        seen.add(key)
        unique.append(cand)
    return unique


def _stage_candidates(seed: LeagueScanSeed, snapshots: list[dict], payloads: list[ScanPayload]) -> dict[tuple[str | None, str | None], StageCandidate]:
    candidates: dict[tuple[str | None, str | None], StageCandidate] = {}
    for url, source, text in _all_urls_with_text(snapshots, payloads):
        parsed = parse_stage_url(url)
        if not parsed:
            continue
        key = (str(parsed.get("season_id")), str(parsed.get("stage_id")))
        current = candidates.get(key)
        if current is None:
            current = StageCandidate(
                region_id=parsed.get("region_id"),
                tournament_id=parsed.get("tournament_id"),
                season_id=str(parsed.get("season_id")),
                season_label=_season_label_from_text(text or url),
                stage_id=str(parsed.get("stage_id")),
                stage_name=_clean_text(text) or seed.competition_name,
                stage_slug=parsed.get("stage_slug"),
                url=_absolute_url(url),
                discovery_source=source,
                raw_payload={"url": url, "text": text},
            )
            candidates[key] = current
    for snap in snapshots:
        for select in snap.get("selects") or []:
            for option in select.get("options") or []:
                value = str(option.get("value") or "")
                text = option.get("text")
                parsed = parse_stage_url(value)
                if not parsed and re.fullmatch(r"\d+", value):
                    seed_stage = parse_stage_url(seed.seed_url)
                    if seed_stage:
                        parsed = {
                            "region_id": seed_stage.get("region_id"),
                            "tournament_id": seed_stage.get("tournament_id"),
                            "season_id": seed_stage.get("season_id"),
                            "stage_id": value,
                            "stage_slug": seed_stage.get("stage_slug"),
                        }
                if not parsed:
                    continue
                key = (str(parsed.get("season_id")), str(parsed.get("stage_id")))
                if key not in candidates:
                    candidates[key] = StageCandidate(
                        region_id=parsed.get("region_id"),
                        tournament_id=parsed.get("tournament_id"),
                        season_id=str(parsed.get("season_id")),
                        season_label=_season_label_from_text(text or value),
                        stage_id=str(parsed.get("stage_id")),
                        stage_name=_clean_text(text) or seed.competition_name,
                        stage_slug=parsed.get("stage_slug"),
                        url=_absolute_url(value) if "/stages/" in value.lower() else None,
                        discovery_source=snap.get("source") or "select",
                        raw_payload={"select": select.get("id") or select.get("name"), "value": value, "text": text},
                    )
    for payload in payloads:
        for item in _walk_json(payload.data):
            if not isinstance(item, dict):
                continue
            stage_id = item.get("stageId") or item.get("stage_id") or item.get("stageID")
            season_id = item.get("seasonId") or item.get("season_id")
            if stage_id is None and season_id is None:
                continue
            key = (str(season_id) if season_id is not None else None, str(stage_id) if stage_id is not None else None)
            if key not in candidates:
                candidates[key] = StageCandidate(
                    region_id=_int_or_none(item.get("regionId") or item.get("region_id")),
                    tournament_id=_int_or_none(item.get("tournamentId") or item.get("tournament_id")),
                    season_id=str(season_id) if season_id is not None else None,
                    season_name=item.get("seasonName") or item.get("season_name"),
                    season_label=item.get("seasonName") or item.get("season_name"),
                    stage_id=str(stage_id) if stage_id is not None else None,
                    stage_name=item.get("stageName") or item.get("name"),
                    discovery_source="network",
                    raw_payload=item,
                )
    return candidates


def _extract_teams(seed: LeagueScanSeed, snapshots: list[dict], payloads: list[ScanPayload], stage: StageCandidate | None) -> list[TeamCandidate]:
    teams: dict[int, TeamCandidate] = {}
    for url, source, text in _all_urls_with_text(snapshots, payloads):
        parsed = parse_team_url(url)
        if not parsed:
            continue
        team_id = parsed["whoscored_team_id"]
        name = _clean_text(text) or _name_from_slug(parsed.get("team_slug")) or str(team_id)
        teams.setdefault(team_id, TeamCandidate(
            whoscored_team_id=team_id,
            team_name=name,
            team_slug=parsed.get("team_slug"),
            team_url=parsed.get("team_url"),
            team_country=seed.country,
            discovery_source=source,
            raw_payload={"url": url, "text": text},
        ))
    for payload in payloads:
        for item in _walk_json(payload.data):
            if not isinstance(item, dict):
                continue
            team_id = item.get("teamId") or item.get("team_id") or item.get("id") if _looks_team_dict(item) else None
            team_id = _int_or_none(team_id)
            if team_id is None:
                continue
            name = item.get("teamName") or item.get("name") or item.get("title") or str(team_id)
            slug = item.get("teamSlug") or item.get("slug")
            url = item.get("url") or item.get("href")
            parsed_url = parse_team_url(url) if isinstance(url, str) else {}
            teams.setdefault(team_id, TeamCandidate(
                whoscored_team_id=team_id,
                team_name=name,
                team_slug=slug or parsed_url.get("team_slug"),
                team_url=_absolute_url(url) if isinstance(url, str) else parsed_url.get("team_url"),
                team_country=item.get("teamRegionName") or seed.country,
                discovery_source="network",
                raw_payload=item,
            ))
    return sorted(teams.values(), key=lambda t: t.team_name.lower())


def _extract_matches(
    seed: LeagueScanSeed,
    snapshots: list[dict],
    payloads: list[ScanPayload],
    stage: StageCandidate | None,
    teams: list[TeamCandidate],
) -> list[MatchCandidate]:
    matches: list[MatchCandidate] = []
    team_by_name = {_norm_name(t.team_name): t for t in teams}
    team_by_slug = {
        _team_slug_suffix(t.team_slug): t
        for t in teams
        if _team_slug_suffix(t.team_slug)
    }
    for snap in snapshots:
        source = snap.get("source") or "page_dom"
        snap_stage_id = _stage_id_from_url(snap.get("url"))
        for row in snap.get("matches") or []:
            candidate = _match_from_snapshot_row(row, team_by_name, source)
            if candidate:
                candidate.source_stage_id = snap_stage_id
                candidate.stage_verification_status = "VERIFIED_STAGE" if snap_stage_id else None
                matches.append(candidate)
    for url, source, text in _all_urls_with_text(snapshots, payloads):
        parsed = parse_match_url(url)
        if not parsed:
            continue
        home_name, away_name = _teams_from_match_text_or_slug(text, parsed.get("match_slug"), seed, team_by_slug)
        home_id = team_by_name.get(_norm_name(home_name or ""), None).whoscored_team_id if home_name and _norm_name(home_name) in team_by_name else None
        away_id = team_by_name.get(_norm_name(away_name or ""), None).whoscored_team_id if away_name and _norm_name(away_name) in team_by_name else None
        matches.append(MatchCandidate(
            whoscored_match_id=parsed.get("whoscored_match_id"),
            match_url=parsed.get("match_url"),
            home_team_id=home_id,
            away_team_id=away_id,
            home_team_name=home_name,
            away_team_name=away_name,
            discovery_source=source,
            raw_payload={"url": url, "text": text},
            source_stage_id=_stage_id_from_url(url),
            stage_verification_status="VERIFIED_STAGE" if _stage_id_from_url(url) else None,
            scan_status="OK" if parsed.get("whoscored_match_id") else "MISSING_ID",
        ))
    for payload in payloads:
        for item in _walk_json(payload.data):
            candidate = _match_from_payload_item(item, team_by_name)
            if candidate:
                candidate.source_stage_id = candidate.source_stage_id or _stage_id_from_url(payload.url)
                if candidate.source_stage_id and not candidate.stage_verification_status:
                    candidate.stage_verification_status = "VERIFIED_STAGE"
                matches.append(candidate)
    return matches


def _match_from_snapshot_row(row: dict[str, Any], team_by_name: dict[str, TeamCandidate], source: str) -> MatchCandidate | None:
    match_id = _int_or_none(row.get("match_id"))
    match_url = row.get("match_url")
    parsed_url = parse_match_url(match_url) if match_url else {}
    match_id = match_id or parsed_url.get("whoscored_match_id")
    if match_id is None and not match_url:
        return None
    home_name = _clean_text(row.get("home_team_name"))
    away_name = _clean_text(row.get("away_team_name"))
    home_id = _int_or_none(row.get("home_team_id"))
    away_id = _int_or_none(row.get("away_team_id"))
    if home_id is None and home_name:
        team = team_by_name.get(_norm_name(home_name))
        home_id = team.whoscored_team_id if team else None
    if away_id is None and away_name:
        team = team_by_name.get(_norm_name(away_name))
        away_id = team.whoscored_team_id if team else None
    home_score = _int_or_none(row.get("home_score"))
    away_score = _int_or_none(row.get("away_score"))
    kickoff_time = _parse_fixture_date(row.get("date_label"), row.get("time_label"))
    status = _status_from_fixture_row(row.get("status"), kickoff_time)
    return MatchCandidate(
        whoscored_match_id=match_id,
        match_url=parsed_url.get("match_url") or _absolute_url(match_url),
        home_team_id=home_id,
        away_team_id=away_id,
        home_team_name=home_name,
        away_team_name=away_name,
        kickoff_time=kickoff_time,
        status=status,
        home_score=home_score,
        away_score=away_score,
        discovery_source=source,
        raw_payload=row,
        scan_status="OK" if match_id else "MISSING_ID",
    )


def _match_from_payload_item(item: Any, team_by_name: dict[str, TeamCandidate]) -> MatchCandidate | None:
    if not isinstance(item, dict):
        return None
    url = item.get("url") or item.get("href") or item.get("matchUrl")
    parsed_url = parse_match_url(url) if isinstance(url, str) else {}
    match_id = (
        item.get("matchId") or item.get("match_id") or item.get("eventId") or
        item.get("id") if _looks_match_dict(item) else None
    )
    match_id = _int_or_none(match_id) or parsed_url.get("whoscored_match_id")
    if match_id is None and not parsed_url:
        return None
    home = item.get("homeTeam") or item.get("home") or {}
    away = item.get("awayTeam") or item.get("away") or {}
    home_name = _team_name_from_any(home) or item.get("homeTeamName") or item.get("home_team_name")
    away_name = _team_name_from_any(away) or item.get("awayTeamName") or item.get("away_team_name")
    home_id = _int_or_none(_team_id_from_any(home) or item.get("homeTeamId") or item.get("home_team_id"))
    away_id = _int_or_none(_team_id_from_any(away) or item.get("awayTeamId") or item.get("away_team_id"))
    if home_id is None and home_name:
        team = team_by_name.get(_norm_name(home_name))
        home_id = team.whoscored_team_id if team else None
    if away_id is None and away_name:
        team = team_by_name.get(_norm_name(away_name))
        away_id = team.whoscored_team_id if team else None
    home_score, away_score = _scores_from_payload(item)
    source_stage_id = _stage_id_from_payload_item(item) or _stage_id_from_url(url if isinstance(url, str) else None)
    round_value = item.get("round") or item.get("roundName") or item.get("matchRound")
    group_value = item.get("group") or item.get("groupName")
    phase_value = item.get("phase") or item.get("phaseName") or item.get("stageName")
    return MatchCandidate(
        whoscored_match_id=match_id,
        match_url=parsed_url.get("match_url") or (_absolute_url(url) if isinstance(url, str) else None),
        home_team_id=home_id,
        away_team_id=away_id,
        home_team_name=home_name,
        away_team_name=away_name,
        kickoff_time=_parse_datetime(item.get("kickoff") or item.get("startTime") or item.get("startDate") or item.get("date")),
        status=_status_from_payload(item),
        home_score=home_score,
        away_score=away_score,
        tournament_id=_int_or_none(item.get("tournamentId") or item.get("tournament_id")),
        neutral_venue=_bool_or_none(item.get("neutralVenue") or item.get("neutral_venue") or item.get("isNeutral")),
        match_round=str(round_value) if round_value not in (None, "") else None,
        match_group=str(group_value) if group_value not in (None, "") else None,
        match_phase=str(phase_value) if phase_value not in (None, "") else None,
        discovery_source="network",
        raw_payload=item,
        source_stage_id=source_stage_id,
        stage_verification_status="VERIFIED_STAGE" if source_stage_id else None,
        scan_status="OK" if match_id else "MISSING_ID",
    )


def _filter_matches_by_requested_stage(
    seed: LeagueScanSeed,
    stage: StageCandidate | None,
    matches: list[MatchCandidate],
) -> tuple[list[MatchCandidate], list[dict[str, Any]]]:
    requested_stage_id = _requested_stage_id(seed, stage)
    if not requested_stage_id:
        return matches, []

    kept: list[MatchCandidate] = []
    skipped: list[dict[str, Any]] = []
    for match in matches:
        source_stage_id = str(match.source_stage_id) if match.source_stage_id not in (None, "") else None
        if source_stage_id == requested_stage_id:
            match.stage_verification_status = "VERIFIED_STAGE"
            kept.append(match)
            continue
        if source_stage_id:
            reason = "SKIPPED_WRONG_STAGE"
        else:
            reason = "SKIPPED_UNVERIFIED_STAGE"
        match.scan_status = reason
        match.scan_error = f"requested_stage_id={requested_stage_id}; source_stage_id={source_stage_id or 'unknown'}"
        match.stage_verification_status = reason
        skipped.append({
            "match_id": match.whoscored_match_id,
            "match_url": match.match_url,
            "home_team": match.home_team_name,
            "away_team": match.away_team_name,
            "kickoff_time": match.kickoff_time.isoformat() if match.kickoff_time else None,
            "status": match.status,
            "source_stage_id": source_stage_id,
            "requested_stage_id": requested_stage_id,
            "reason": reason,
            "discovery_source": match.discovery_source,
        })
    return kept, skipped[:20]


def _requested_stage_id(seed: LeagueScanSeed, stage: StageCandidate | None) -> str | None:
    parsed = parse_stage_url(seed.seed_url)
    if parsed.get("stage_id"):
        return str(parsed["stage_id"])
    if stage and stage.stage_id:
        return str(stage.stage_id)
    return None


def _stage_id_from_url(url: str | None) -> str | None:
    parsed = parse_stage_url(url)
    return str(parsed["stage_id"]) if parsed.get("stage_id") else None


def _stage_id_from_payload_item(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    for key in ("stageId", "stage_id", "stageID"):
        value = item.get(key)
        if value not in (None, ""):
            return str(value)
    for key in ("stage", "tournamentStage"):
        nested = item.get(key)
        if isinstance(nested, dict):
            found = _stage_id_from_payload_item(nested)
            if found:
                return found
    for key in ("url", "href", "matchUrl"):
        value = item.get(key)
        if isinstance(value, str):
            found = _stage_id_from_url(value)
            if found:
                return found
    return None


# ----------------------------- audit ---------------------------------------

def audit_id_scan(db: Session, league_key_internal: str | None = None, season: str | None = None) -> dict[str, Any]:
    q = db.query(WhoScoredStage).filter(
        (WhoScoredStage.scan_status.is_(None)) | (WhoScoredStage.scan_status != "STALE")
    )
    if league_key_internal:
        q = q.filter(WhoScoredStage.league_key_internal == league_key_internal)
    stages_all = q.order_by(WhoScoredStage.league_key_internal, WhoScoredStage.season_id).all()

    rows = []
    details = []
    active_stages = []
    for stage in stages_all:
        comp = db.query(WhoScoredCompetition).filter(
            WhoScoredCompetition.league_key_internal == stage.league_key_internal,
            WhoScoredCompetition.season_id == stage.season_id,
        ).first()
        season_label_raw = (
            (comp.season_label_raw if comp and hasattr(comp, "season_label_raw") else None)
            or (comp.season_label if comp else None)
            or (comp.season_name if comp else None)
            or stage.season_id
        )
        season_key_canonical = (
            (comp.season_key_canonical if comp and hasattr(comp, "season_key_canonical") else None)
            or canonical_season_key(season_label_raw)
        )
        if season and season not in {stage.season_id, season_label_raw, season_key_canonical}:
            continue
        team_q = db.query(WhoScoredTeam).filter(
            WhoScoredTeam.league_key_internal == stage.league_key_internal,
            WhoScoredTeam.season_id == stage.season_id,
            WhoScoredTeam.stage_id == stage.stage_id,
        )
        found_teams = team_q.count()
        expected_teams = expected_team_count(stage.league_key_internal)
        expected_mode = stage.expected_matches_mode or expected_matches_mode_for(
            stage.league_key_internal,
            expected_match_count(stage.league_key_internal, expected_teams),
        )
        expected_matches = (
            None
            if expected_mode in {"dynamic", "unknown"}
            else expected_match_count(stage.league_key_internal, expected_teams)
        )
        match_q = db.query(WhoScoredMatch).filter(
            WhoScoredMatch.league_key_internal == stage.league_key_internal,
            WhoScoredMatch.season_id == stage.season_id,
            WhoScoredMatch.stage_id == stage.stage_id,
            WhoScoredMatch.scan_status != "STALE",
        )
        found_matches = match_q.filter(WhoScoredMatch.whoscored_match_id.isnot(None)).count()
        finished = match_q.filter(WhoScoredMatch.status.in_(["FINISHED", "FT", "RESULT", "finished"])).count()
        scheduled = found_matches - finished
        missing_match_ids = match_q.filter(WhoScoredMatch.whoscored_match_id.is_(None)).count()
        missing_kickoff = match_q.filter(
            WhoScoredMatch.whoscored_match_id.isnot(None),
            WhoScoredMatch.kickoff_time.is_(None),
        ).count()
        missing_team_id = match_q.filter(
            WhoScoredMatch.whoscored_match_id.isnot(None),
            ((WhoScoredMatch.home_team_id.is_(None)) | (WhoScoredMatch.away_team_id.is_(None))),
        ).count()
        dupes = db.query(WhoScoredMatch.whoscored_match_id, func.count(WhoScoredMatch.id)).filter(
            WhoScoredMatch.whoscored_match_id.isnot(None),
            WhoScoredMatch.league_key_internal == stage.league_key_internal,
            WhoScoredMatch.season_id == stage.season_id,
            WhoScoredMatch.stage_id == stage.stage_id,
            WhoScoredMatch.scan_status != "STALE",
        ).group_by(WhoScoredMatch.whoscored_match_id).having(func.count(WhoScoredMatch.id) > 1).count()
        missing_matches = max((expected_matches or 0) - found_matches, 0) if expected_matches is not None else None
        fixture_count_status = fixture_count_status_for(
            expected_matches_mode=expected_mode,
            expected_matches=expected_matches,
            found_matches=found_matches,
            missing_match_ids=missing_match_ids,
            missing_team_id=missing_team_id,
            missing_kickoff_time=missing_kickoff,
            duplicate_match_ids=dupes,
        )
        status = "OK" if fixture_count_status in {"OK_FULL", "OK_ID_INTEGRITY"} and stage.stage_id else "WARN"
        rows.append({
            "League": stage.league_key_internal,
            "Season": season_key_canonical,
            "Region ID": stage.region_id,
            "Tournament ID": stage.tournament_id,
            "Season ID": stage.season_id,
            "Stage ID": stage.stage_id,
            "Teams": f"{found_teams}/{expected_teams}" if expected_teams is not None else found_teams,
            "Matches": f"{found_matches}/{expected_matches}" if expected_matches is not None else found_matches,
            "Status": status,
            "Expected Matches Mode": expected_mode,
            "Fixture Count Status": fixture_count_status,
        })
        active_stages.append({
            "league_key_internal": stage.league_key_internal,
            "competition_name": (comp.tournament_name if comp else None) or stage.stage_name,
            "season_label_raw": season_label_raw,
            "season_key_canonical": season_key_canonical,
            "season": season_key_canonical,
            "stage_id": stage.stage_id,
            "scan_status": stage.scan_status,
            "is_stale": stage.scan_status == "STALE",
            "teams_count": found_teams,
            "matches_count": found_matches,
            "expected_matches_mode": expected_mode,
            "fixture_count_status": fixture_count_status,
        })
        details.append({
            "league_key_internal": stage.league_key_internal,
            "season_id": stage.season_id,
            "stage_id": stage.stage_id,
            "season_label_raw": season_label_raw,
            "season_key_canonical": season_key_canonical,
            "expected_matches_mode": expected_mode,
            "fixture_count_status": fixture_count_status,
            "teams": {
                "expected": expected_teams,
                "found": found_teams,
                "duplicate": _duplicate_team_count(db, stage),
                "missing_expected_count": max(expected_teams - found_teams, 0) if expected_teams is not None else 0,
                "aliases_generated": db.query(WhoScoredTeamAlias).filter(
                    WhoScoredTeamAlias.league_key_internal == stage.league_key_internal,
                    WhoScoredTeamAlias.season_id == stage.season_id,
                    WhoScoredTeamAlias.stage_id == stage.stage_id,
                ).count(),
            },
            "matches": {
                "expected_matches": expected_matches,
                "found_matches": found_matches,
                "missing_matches": missing_matches,
                "finished_matches": finished,
                "scheduled_matches": scheduled,
                "duplicate_match_ids": dupes,
                "missing_match_ids": missing_match_ids,
                "missing_kickoff_time": missing_kickoff,
                "missing_team_id": missing_team_id,
            },
            "stages": {
                "found_season_id": stage.season_id,
                "current_stage_id": stage.stage_id,
                "stage_name": stage.stage_name,
                "scan_status": stage.scan_status,
                "scan_error": stage.scan_error,
            },
            "status": status,
        })
    return {"summary": rows, "details": details, "active_stages": active_stages}


# ----------------------------- helpers -------------------------------------

def _snapshot_page(page, source: str):
    return page.evaluate(
        r"""
        (source) => {
            const clean = (value) => (value || '').trim().replace(/\s+/g, ' ');
            const parseTeam = (a) => {
                if (!a) return null;
                const href = a.getAttribute('href') || '';
                const match = href.match(/\/teams\/(\d+)\/show\/([^?#]+)/i);
                if (!match) return null;
                return {
                    team_id: Number(match[1]),
                    team_name: clean(a.textContent),
                    team_url: new URL(href, location.origin).href,
                    team_slug: match[2]
                };
            };
            const rowDate = (matchEl) => {
                const accordion = matchEl.closest('[class*="Accordion-module_accordion"]');
                const header = accordion ? accordion.querySelector('[class*="Accordion-module_header"]') : null;
                return clean(header ? header.textContent : '');
            };
            const rows = Array.from(document.querySelectorAll('div[class*="Match-module_match"]')).map(matchEl => {
                const matchLink = matchEl.querySelector('a[href*="/matches/"]');
                const showBtn = matchEl.querySelector('button[id^="showDetailsBtn-"], a[id^="scoresBtn-"], a[id^="statsBtn-"]');
                const href = matchLink ? matchLink.getAttribute('href') : null;
                const idText = (showBtn && showBtn.id ? showBtn.id : '') || (matchLink && matchLink.id ? matchLink.id : '');
                const idMatch = (idText + ' ' + (href || '')).match(/(?:Btn-|matches\/)(\d+)/i);
                const teams = Array.from(matchEl.querySelectorAll('a[href*="/teams/"]')).map(parseTeam).filter(Boolean);
                const scoreSpans = Array.from(matchEl.querySelectorAll('a[id^="scoresBtn-"] span')).map(e => clean(e.textContent));
                const statusNode = matchEl.querySelector('[class*="Match-module_FT"], [class*="Match-module_time"], [class*="Match-module_status"]');
                return {
                    match_id: idMatch ? Number(idMatch[1]) : null,
                    match_url: href ? new URL(href, location.origin).href : null,
                    home_team_id: teams[0] ? teams[0].team_id : null,
                    away_team_id: teams[1] ? teams[1].team_id : null,
                    home_team_name: teams[0] ? teams[0].team_name : null,
                    away_team_name: teams[1] ? teams[1].team_name : null,
                    home_score: scoreSpans[0] || null,
                    away_score: scoreSpans[1] || null,
                    status: clean(statusNode ? statusNode.textContent : ''),
                    date_label: rowDate(matchEl),
                    text: clean(matchEl.textContent),
                };
            });
            return {
                source,
                url: location.href,
                title: document.title,
                links: Array.from(document.querySelectorAll('a[href]')).map(a => ({
                    href: a.href,
                    text: clean(a.textContent)
                })),
                selects: Array.from(document.querySelectorAll('select')).map(s => ({
                    id: s.id || '',
                    name: s.name || '',
                    options: Array.from(s.options).map(o => ({value: o.value, text: clean(o.text)}))
                })),
                matches: rows,
                html: document.documentElement.innerHTML.slice(0, 500000)
            };
        }
        """,
        source,
    )


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _fixture_url(seed: LeagueScanSeed, stage: StageCandidate | None) -> str | None:
    if not stage or not stage.region_id or not stage.tournament_id or not stage.season_id or not stage.stage_id:
        return None
    slug = stage.stage_slug or _stage_slug_from_seed(seed)
    if not slug:
        return None
    return (
        f"{_BASE}/regions/{stage.region_id}/tournaments/{stage.tournament_id}"
        f"/seasons/{stage.season_id}/stages/{stage.stage_id}/fixtures/{slug}"
    )


def _stage_slug_from_seed(seed: LeagueScanSeed) -> str | None:
    parsed = parse_stage_url(seed.seed_url)
    if parsed.get("stage_slug"):
        return parsed["stage_slug"]
    parsed_comp = parse_competition_url(seed.seed_url)
    slug = parsed_comp.get("tournament_slug")
    if not slug:
        base = "-".join(x for x in [seed.country, seed.competition_name, seed.season] if x)
        slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    season = (seed.season or "").replace("/", "-").lower()
    if season and season not in slug.lower():
        slug = f"{slug}-{season}"
    return slug.lower() if slug else None


def _stage_sort_key(stage_id: str | None) -> int:
    try:
        return int(stage_id or 0)
    except (TypeError, ValueError):
        return 0


def _season_month_bounds(season: str | None) -> tuple[tuple[int, int], tuple[int, int]] | None:
    if not season:
        return None
    years = [int(y) for y in re.findall(r"20\d{2}", season)]
    if len(years) >= 2:
        return (years[0], 7), (years[1], 6)
    if len(years) == 1:
        return (years[0], 1), (years[0], 12)
    return None


async def _current_fixture_month(page) -> tuple[int, int] | None:
    try:
        text = await page.locator("#toggleCalendar").first.inner_text(timeout=2_000)
    except Exception:
        return None
    text = _clean_text(text) or ""
    match = re.search(r"([A-Za-z]+)\s+(20\d{2})", text)
    if not match:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if not month:
        return None
    return int(match.group(2)), month


async def _click_previous_fixture_month(page, current: tuple[int, int] | None) -> bool:
    try:
        await page.locator("#dayChangeBtn-prev").click(force=True, timeout=5_000)
    except Exception:
        try:
            await page.locator("button.Calendar-module_dayChangeBtn__sEvC8").first.click(force=True, timeout=5_000)
        except Exception:
            return False
    for _ in range(20):
        await asyncio.sleep(0.25)
        month = await _current_fixture_month(page)
        if current is None or (month and month != current):
            await asyncio.sleep(0.75)
            return True
    return False


def _parse_fixture_date(date_label: str | None, time_label: str | None = None) -> datetime | None:
    label = _clean_text(date_label)
    if not label:
        return None
    # Examples: "Saturday, May 02 2026" or "Sunday, Apr 26 2026".
    match = re.search(r"([A-Za-z]+)\s+(\d{1,2})\s+(20\d{2})", label)
    if not match:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if not month:
        return None
    hour = minute = 0
    if time_label:
        time_match = re.search(r"(\d{1,2}):(\d{2})", time_label)
        if time_match:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2))
    try:
        return datetime(int(match.group(3)), month, int(match.group(2)), hour, minute, tzinfo=timezone.utc)
    except ValueError:
        return None


def _status_from_fixture_row(status: str | None, kickoff_time: datetime | None) -> str | None:
    text = (status or "").strip().upper()
    if text in {"FT", "AET", "PEN"}:
        return "FINISHED"
    if text in {"HT", "LIVE"}:
        return "LIVE"
    if text:
        return text
    if kickoff_time and kickoff_time > datetime.now(timezone.utc):
        return "SCHEDULED"
    return None


async def _load_saved_cookies(context) -> None:
    cookie_file = _PROJECT_ROOT / "whoscored_cookies.json"
    if not cookie_file.exists():
        return
    try:
        raw = json.loads(cookie_file.read_text(encoding="utf-8"))
        cookies = raw.get("cookies", raw if isinstance(raw, list) else [])
        prepared = []
        for c in cookies:
            if not c.get("name") or not c.get("value"):
                continue
            entry = {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ".whoscored.com"),
                "path": c.get("path", "/"),
            }
            if c.get("expires") and float(c["expires"]) > time.time():
                entry["expires"] = float(c["expires"])
            if c.get("httpOnly"):
                entry["httpOnly"] = True
            if c.get("secure"):
                entry["secure"] = True
            prepared.append(entry)
        if prepared:
            await context.add_cookies(prepared)
    except Exception as exc:
        logger.warning("[WS-ID] Failed to load cookies: %s", exc)


async def _dismiss_overlays(page) -> None:
    for sel in ["button:has-text('Accept')", "button:has-text('Accept All')", "#onetrust-accept-btn-handler"]:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=2_000)
                return
        except Exception:
            pass


async def _click_by_text(page, text: str) -> bool:
    try:
        result = await page.evaluate(
            """
            (text) => {
                const el = Array.from(document.querySelectorAll('a,button,li'))
                    .find(e => (e.textContent || '').trim().toLowerCase() === text.toLowerCase());
                if (!el) return false;
                el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                return true;
            }
            """,
            text,
        )
        return bool(result)
    except Exception:
        return False


def _interesting_network_url(url: str, content_type: str) -> bool:
    low = url.lower()
    if any(x in low for x in ("/statisticsfeed/", ".css", ".png", ".jpg", ".gif", ".svg", ".woff")):
        return False
    return "json" in content_type or any(x in low for x in ("fixtures", "matches", "tournaments", "seasons", "stages", "regions"))


def _looks_like_json(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith("{") or stripped.startswith("[")


def _all_urls_with_text(snapshots: list[dict], payloads: list[ScanPayload]) -> Iterable[tuple[str, str, str | None]]:
    for snap in snapshots:
        for link in snap.get("links") or []:
            href = link.get("href")
            if href:
                yield href, snap.get("source") or "page_url", link.get("text")
        html = snap.get("html") or ""
        for match in re.finditer(r"https?://www\.whoscored\.com/[^\"'<>\s]+|/(?:Regions|teams|matches)/[^\"'<>\s]+", html, re.IGNORECASE):
            yield _absolute_url(match.group(0)), snap.get("source") or "embedded_json", None
    for payload in payloads:
        yield payload.url, "network", None
        if payload.text_excerpt:
            for match in re.finditer(r"https?://www\.whoscored\.com/[^\"'<>\s]+|/(?:Regions|teams|matches)/[^\"'<>\s]+", payload.text_excerpt, re.IGNORECASE):
                yield _absolute_url(match.group(0)), "network", None
        for item in _walk_json(payload.data):
            if isinstance(item, dict):
                for key in ("url", "href", "matchUrl", "teamUrl"):
                    value = item.get(key)
                    if isinstance(value, str):
                        yield _absolute_url(value), "network", item.get("name") or item.get("title")


def _dedupe_matches(matches: list[MatchCandidate]) -> tuple[list[MatchCandidate], int]:
    seen = set()
    result = []
    by_id: dict[int, MatchCandidate] = {}
    duplicates = 0
    for match in matches:
        if match.whoscored_match_id is None:
            result.append(match)
            continue
        existing = by_id.get(match.whoscored_match_id)
        if existing:
            duplicates += 1
            _merge_match_candidate(existing, match)
            continue
        seen.add(match.whoscored_match_id)
        by_id[match.whoscored_match_id] = match
        result.append(match)
    return result, duplicates


def _merge_match_candidate(target: MatchCandidate, source: MatchCandidate) -> None:
    for field in (
        "match_url",
        "home_team_id",
        "away_team_id",
        "home_team_name",
        "away_team_name",
        "kickoff_time",
        "status",
        "home_score",
        "away_score",
        "tournament_id",
        "neutral_venue",
        "match_round",
        "match_group",
        "match_phase",
        "scan_status",
        "scan_error",
        "source_stage_id",
        "stage_verification_status",
    ):
        if getattr(target, field) is None and getattr(source, field) is not None:
            setattr(target, field, getattr(source, field))
    if target.raw_payload is None and source.raw_payload is not None:
        target.raw_payload = source.raw_payload


def _walk_json(value: Any) -> Iterable[Any]:
    if value is None:
        return
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _looks_team_dict(item: dict[str, Any]) -> bool:
    keys = set(item)
    return bool({"teamId", "teamName", "team_id", "teamRegionName"} & keys)


def _looks_match_dict(item: dict[str, Any]) -> bool:
    keys = set(item)
    return bool({"matchId", "homeTeam", "awayTeam", "homeTeamName", "awayTeamName", "eventId"} & keys)


def _absolute_url(url: str | None) -> str | None:
    if not url:
        return None
    return urljoin(_BASE, url)


def _clean_text(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned or None


def _name_from_slug(slug: str | None) -> str | None:
    if not slug:
        return None
    parts = slug.split("-", 1)
    name = parts[1] if len(parts) == 2 else slug
    return " ".join(p.capitalize() for p in name.split("-") if p)


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _season_tokens(season: str | None) -> list[str]:
    if not season:
        return []
    season = season.strip().lower()
    tokens = {season, season.replace("/", "-"), season.replace("-", "/")}
    if re.match(r"^\d{4}-\d{4}$", season):
        tokens.add(f"{season[:4]}-{season[-4:]}")
        tokens.add(f"{season[:4]}/{season[-4:]}")
    return [t for t in tokens if t]


def _season_label_from_text(text: str | None) -> str | None:
    if not text:
        return None
    m = re.search(r"(20\d{2})\s*[/\-]\s*(20\d{2}|\d{2})", text)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return None


def _team_slug_suffix(slug: str | None) -> str | None:
    if not slug:
        return None
    parts = [p for p in slug.lower().split("-") if p]
    if len(parts) > 1:
        return "-".join(parts[1:])
    return "-".join(parts) or None


def _teams_from_match_text_or_slug(
    text: str | None,
    slug: str | None,
    seed: LeagueScanSeed,
    team_by_slug: dict[str, TeamCandidate] | None = None,
) -> tuple[str | None, str | None]:
    cleaned = _clean_text(text)
    if cleaned:
        for sep in (" vs ", " v ", " - ", "–"):
            if sep in cleaned:
                left, right = cleaned.split(sep, 1)
                return _clean_text(left), _clean_text(right)
    if not slug:
        return None, None
    if team_by_slug:
        stripped = _strip_match_slug_prefix(slug, seed)
        for home_slug, home in team_by_slug.items():
            prefix = f"{home_slug}-"
            if not stripped.startswith(prefix):
                continue
            away_slug = stripped[len(prefix):]
            away = team_by_slug.get(away_slug)
            if away:
                return home.team_name, away.team_name
    slug = re.sub(r"^(?:[a-z-]+-)?(?:premier-league|bundesliga|serie-a|la-liga|ligue-1)-", "", slug)
    if seed.season:
        slug = slug.replace(seed.season, "").strip("-")
    parts = [p for p in slug.split("-") if p]
    if len(parts) < 2:
        return None, None
    mid = len(parts) // 2
    return _name_from_slug("x-" + "-".join(parts[:mid])), _name_from_slug("x-" + "-".join(parts[mid:]))


def _strip_match_slug_prefix(slug: str, seed: LeagueScanSeed) -> str:
    stripped = slug.lower().strip("-")
    tokens: list[str] = []
    if seed.country:
        tokens.append(seed.country)
    if seed.competition_name:
        tokens.append(seed.competition_name)
    if seed.season:
        tokens.append(seed.season)
    prefix = re.sub(r"[^a-z0-9]+", "-", " ".join(tokens).lower()).strip("-")
    if prefix and stripped.startswith(f"{prefix}-"):
        return stripped[len(prefix) + 1:]
    if seed.season:
        stripped = stripped.replace(seed.season.lower(), "").strip("-")
    return stripped


def _team_name_from_any(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("name") or value.get("teamName") or value.get("title")
    return None


def _team_id_from_any(value: Any) -> int | None:
    if isinstance(value, dict):
        return _int_or_none(value.get("teamId") or value.get("id") or value.get("team_id"))
    return None


def _scores_from_payload(item: dict[str, Any]) -> tuple[int | None, int | None]:
    home = _int_or_none(item.get("homeScore") or item.get("home_score"))
    away = _int_or_none(item.get("awayScore") or item.get("away_score"))
    score = item.get("score")
    if (home is None or away is None) and isinstance(score, dict):
        home = _int_or_none(score.get("home") or score.get("homeScore"))
        away = _int_or_none(score.get("away") or score.get("awayScore"))
    return home, away


def _status_from_payload(item: dict[str, Any]) -> str | None:
    status = item.get("status") or item.get("state") or item.get("matchStatus")
    if isinstance(status, dict):
        status = status.get("type") or status.get("name")
    return str(status).upper() if status is not None else None


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(tzinfo=None)
        except Exception:
            return None
    if isinstance(value, str):
        text = value.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).replace(tzinfo=None)
        except Exception:
            return None
    return None


def _actual_1x2(home: int | None, away: int | None) -> str | None:
    if home is None or away is None:
        return None
    if home > away:
        return "Home"
    if home < away:
        return "Away"
    return "Draw"


def _actual_over25(home: int | None, away: int | None) -> bool | None:
    if home is None or away is None:
        return None
    return (home + away) > 2.5


def _actual_btts(home: int | None, away: int | None) -> bool | None:
    if home is None or away is None:
        return None
    return home > 0 and away > 0


def _int_or_none(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y"}:
        return True
    if text in {"false", "0", "no", "n"}:
        return False
    return None


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_excerpt(value: Any, limit: int = 4000) -> str | None:
    if value is None:
        return None
    return _json(value)[:limit]


def _get_or_create(db: Session, model, identity: dict[str, Any]):
    row = db.query(model).filter_by(**identity).first()
    if row is None:
        row = model(**identity)
        db.add(row)
    return row


def _upsert(db: Session, model, identity: dict[str, Any], values: dict[str, Any]):
    row = _get_or_create(db, model, identity)
    for key, value in values.items():
        if hasattr(row, key):
            setattr(row, key, value)
    return row


def _duplicate_team_count(db: Session, stage: WhoScoredStage) -> int:
    return db.query(WhoScoredTeam.whoscored_team_id, func.count(WhoScoredTeam.id)).filter(
        WhoScoredTeam.league_key_internal == stage.league_key_internal,
        WhoScoredTeam.season_id == stage.season_id,
        WhoScoredTeam.stage_id == stage.stage_id,
    ).group_by(WhoScoredTeam.whoscored_team_id).having(func.count(WhoScoredTeam.id) > 1).count()
