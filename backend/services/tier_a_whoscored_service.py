"""Season-safe WhoScored stage resolution for the Tier A catalog.

The public boundary deliberately accepts the provider-neutral league key and a
canonical target season.  Callers never choose WhoScored season/stage IDs for a
catalog league: those volatile IDs come from an exact-target cache or live
provider discovery.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from typing import Protocol

from sqlalchemy.orm import Session

from backend.core.tier_a_catalog import TierALeague, get_tier_a_league_by_key
from backend.models.database import WhoScoredCompetition, WhoScoredStage
from backend.services.whoscored_id_scanner import (
    LeagueScanSeed,
    StageCandidate,
    WhoscoredIdScanner,
)


@dataclass(frozen=True, slots=True)
class WhoScoredLocator:
    region_id: int
    tournament_id: int

    @property
    def tournament_url(self) -> str:
        return (
            "https://www.whoscored.com/Regions/"
            f"{self.region_id}/Tournaments/{self.tournament_id}"
        )


# Stable tournament coordinates only. Season and stage IDs are intentionally
# absent because WhoScored rotates them at every season rollover.
TIER_A_WHOSCORED_LOCATORS: dict[str, WhoScoredLocator] = {
    "eng.1": WhoScoredLocator(252, 2),
    "eng.2": WhoScoredLocator(252, 7),
    "eng.3": WhoScoredLocator(252, 8),
    "eng.4": WhoScoredLocator(252, 9),
    "esp.1": WhoScoredLocator(206, 4),
    "ita.1": WhoScoredLocator(108, 5),
    "ger.1": WhoScoredLocator(81, 3),
    "ger.2": WhoScoredLocator(81, 6),
    "fra.1": WhoScoredLocator(74, 22),
    "ned.1": WhoScoredLocator(155, 13),
    "por.1": WhoScoredLocator(177, 21),
    "bel.1": WhoScoredLocator(22, 18),
    "tur.1": WhoScoredLocator(225, 17),
    "rus.1": WhoScoredLocator(182, 77),
    "sco.1": WhoScoredLocator(253, 20),
    "bra.1": WhoScoredLocator(31, 95),
    "usa.1": WhoScoredLocator(233, 85),
}


@dataclass(frozen=True, slots=True)
class DiscoveredWhoScoredStage:
    region_id: int
    tournament_id: int
    season_id: str
    stage_id: str
    provider_season: str | None
    stage_name: str | None = None
    stage_slug: str | None = None
    url: str | None = None
    discovery_source: str = "provider_discovery"


@dataclass(frozen=True, slots=True)
class ResolvedWhoScoredStage:
    league_key: str
    competition: str
    target_season: str
    provider_season: str
    region_id: int
    tournament_id: int
    season_id: int
    stage_id: int
    stats_url: str
    discovery_source: str


class TierAWhoScoredError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int,
        context: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.context = context or {}

    def detail(self) -> dict:
        return {"code": self.code, "message": self.message, **self.context}


class StageDiscovery(Protocol):
    def discover(
        self,
        *,
        league: TierALeague,
        locator: WhoScoredLocator,
        target_season: str,
    ) -> list[DiscoveredWhoScoredStage]: ...


_SPLIT_SEASON_RE = re.compile(r"(20\d{2})\s*[/\-]\s*(20\d{2}|\d{2})")
_CALENDAR_SEASON_RE = re.compile(r"\b(20\d{2})\b")
_NON_REGULAR_STAGE_RE = re.compile(
    r"\b(?:play[ -]?offs?|promotion|relegation|championship[ -](?:round|group)|"
    r"conference league|finals?)\b",
    re.IGNORECASE,
)


def _canonical_observed_season(candidate: StageCandidate, target_season: str) -> str | None:
    """Read season evidence emitted by the provider, never the requested seed.

    ``_discover_stages`` may fill ``season_label`` from its request seed, so the
    label itself is intentionally not trusted here. URLs/slugs/raw provider data
    are independent evidence and therefore safe for exact-target validation.
    """
    raw = json.dumps(candidate.raw_payload, ensure_ascii=False, default=str)
    evidence = " ".join(
        str(value or "")
        for value in (candidate.url, candidate.stage_slug, candidate.stage_name, raw)
    )
    split = _SPLIT_SEASON_RE.search(evidence)
    if split:
        end = split.group(2)
        if len(end) == 2:
            end = f"20{end}"
        return f"{split.group(1)}-{end}"
    if "-" not in target_season:
        calendar = _CALENDAR_SEASON_RE.search(evidence)
        if calendar:
            return calendar.group(1)
    return None


class ProviderStageDiscovery:
    def __init__(self, scanner: WhoscoredIdScanner | None = None) -> None:
        self._scanner = scanner or WhoscoredIdScanner()

    def discover(
        self,
        *,
        league: TierALeague,
        locator: WhoScoredLocator,
        target_season: str,
    ) -> list[DiscoveredWhoScoredStage]:
        seed = LeagueScanSeed(
            league_key_internal=league.league_key,
            country=league.country,
            competition_name=league.name,
            season=target_season,
            seed_url=locator.tournament_url,
            scan_matches=False,
            scan_teams=False,
            scan_stages=True,
        )
        candidates = self._scanner.discover_stages(seed)
        discovered: list[DiscoveredWhoScoredStage] = []
        for candidate in candidates:
            if not candidate.season_id or not candidate.stage_id:
                continue
            discovered.append(DiscoveredWhoScoredStage(
                region_id=int(candidate.region_id or locator.region_id),
                tournament_id=int(candidate.tournament_id or locator.tournament_id),
                season_id=str(candidate.season_id),
                stage_id=str(candidate.stage_id),
                provider_season=_canonical_observed_season(candidate, target_season),
                stage_name=candidate.stage_name,
                stage_slug=candidate.stage_slug,
                url=candidate.url,
                discovery_source=candidate.discovery_source,
            ))
        return discovered


def _healthy(value: str | None) -> bool:
    return (value or "OK").upper() not in {"STALE", "FAILED", "ERROR", "MISSING_ID"}


def _cache_candidates(
    db: Session,
    *,
    league_key: str,
    target_season: str,
) -> list[DiscoveredWhoScoredStage]:
    competitions = (
        db.query(WhoScoredCompetition)
        .filter(
            WhoScoredCompetition.provider == "whoscored",
            WhoScoredCompetition.league_key_internal == league_key,
            WhoScoredCompetition.season_key_canonical == target_season,
        )
        .all()
    )
    result: list[DiscoveredWhoScoredStage] = []
    for competition in competitions:
        if not _healthy(competition.status) or not _healthy(competition.scan_status):
            continue
        stages = (
            db.query(WhoScoredStage)
            .filter(
                WhoScoredStage.provider == "whoscored",
                WhoScoredStage.league_key_internal == league_key,
                WhoScoredStage.season_id == competition.season_id,
            )
            .all()
        )
        for stage in stages:
            if (
                not stage.stage_id
                or not _healthy(stage.status)
                or not _healthy(stage.scan_status)
            ):
                continue
            result.append(DiscoveredWhoScoredStage(
                region_id=int(stage.region_id or competition.region_id or 0),
                tournament_id=int(stage.tournament_id or competition.tournament_id or 0),
                season_id=str(stage.season_id),
                stage_id=str(stage.stage_id),
                provider_season=str(competition.season_key_canonical),
                stage_name=stage.stage_name,
                stage_slug=stage.stage_slug,
                url=stage.raw_url,
                discovery_source="cache",
            ))
    return result


def _stage_label(stage: DiscoveredWhoScoredStage) -> str:
    return " ".join(
        value for value in (stage.stage_name, stage.stage_slug) if value
    )


def _select_exact_regular_stage(
    candidates: list[DiscoveredWhoScoredStage],
    *,
    league_key: str,
    target_season: str,
) -> DiscoveredWhoScoredStage:
    provider_seasons = sorted({
        str(stage.provider_season)
        for stage in candidates
        if stage.provider_season
    })
    exact: dict[tuple[str, str], DiscoveredWhoScoredStage] = {}
    for stage in candidates:
        if stage.provider_season != target_season:
            continue
        if _NON_REGULAR_STAGE_RE.search(_stage_label(stage)):
            continue
        exact[(stage.season_id, stage.stage_id)] = stage

    context = {
        "league_key": league_key,
        "target_season": target_season,
        "provider_seasons": provider_seasons,
    }
    regular = sorted(exact.values(), key=lambda stage: (stage.season_id, stage.stage_id))
    if not regular:
        raise TierAWhoScoredError(
            "TARGET_SEASON_UNAVAILABLE",
            "WhoScored tidak menyediakan regular stage untuk target season.",
            status_code=409,
            context=context,
        )
    if len(regular) > 1:
        raise TierAWhoScoredError(
            "AMBIGUOUS_REGULAR_STAGE",
            "WhoScored mengembalikan lebih dari satu kandidat regular stage.",
            status_code=409,
            context={
                **context,
                "candidate_stage_ids": [stage.stage_id for stage in regular],
            },
        )
    return regular[0]


def _persist_discovery(
    db: Session,
    *,
    league: TierALeague,
    target_season: str,
    selected: DiscoveredWhoScoredStage,
) -> None:
    now = datetime.now(timezone.utc)
    competition = (
        db.query(WhoScoredCompetition)
        .filter(
            WhoScoredCompetition.provider == "whoscored",
            WhoScoredCompetition.league_key_internal == league.league_key,
            WhoScoredCompetition.season_id == selected.season_id,
        )
        .first()
    )
    if competition is None:
        competition = WhoScoredCompetition(
            provider="whoscored",
            league_key_internal=league.league_key,
            season_id=selected.season_id,
        )
        db.add(competition)
    for key, value in {
        "country": league.country,
        "region_id": selected.region_id,
        "region_name": league.country,
        "tournament_id": selected.tournament_id,
        "tournament_name": league.name,
        "season_name": selected.provider_season,
        "season_label": selected.provider_season,
        "season_label_raw": selected.provider_season,
        "season_key_canonical": target_season,
        "raw_url": selected.url,
        "discovery_source": selected.discovery_source,
        "scan_status": "OK",
        "scan_error": None,
        "status": "OK",
        "updated_at": now,
    }.items():
        setattr(competition, key, value)

    stage = (
        db.query(WhoScoredStage)
        .filter(
            WhoScoredStage.provider == "whoscored",
            WhoScoredStage.league_key_internal == league.league_key,
            WhoScoredStage.season_id == selected.season_id,
            WhoScoredStage.stage_id == selected.stage_id,
        )
        .first()
    )
    if stage is None:
        stage = WhoScoredStage(
            provider="whoscored",
            league_key_internal=league.league_key,
            season_id=selected.season_id,
            stage_id=selected.stage_id,
        )
        db.add(stage)
    for key, value in {
        "stage_name": selected.stage_name,
        "stage_slug": selected.stage_slug,
        "region_id": selected.region_id,
        "tournament_id": selected.tournament_id,
        "raw_url": selected.url,
        "discovery_source": selected.discovery_source,
        "scan_status": "OK",
        "scan_error": None,
        "status": "OK",
        "updated_at": now,
    }.items():
        setattr(stage, key, value)

    # A forced re-discovery supersedes any prior regular stage cached for this
    # exact target. Without this, the next request would become ambiguous.
    cached = _cache_candidates(
        db,
        league_key=league.league_key,
        target_season=target_season,
    )
    selected_identity = (selected.season_id, selected.stage_id)
    for candidate in cached:
        if (candidate.season_id, candidate.stage_id) == selected_identity:
            continue
        old_stage = (
            db.query(WhoScoredStage)
            .filter(
                WhoScoredStage.provider == "whoscored",
                WhoScoredStage.league_key_internal == league.league_key,
                WhoScoredStage.season_id == candidate.season_id,
                WhoScoredStage.stage_id == candidate.stage_id,
            )
            .first()
        )
        if old_stage is not None:
            old_stage.status = "STALE"
            old_stage.scan_status = "STALE"
            old_stage.scan_error = "superseded_by_stage_rediscovery"
            old_stage.updated_at = now
    db.commit()


def _resolved(
    league: TierALeague,
    target_season: str,
    stage: DiscoveredWhoScoredStage,
) -> ResolvedWhoScoredStage:
    stats_url = stage.url or (
        "https://www.whoscored.com/Regions/"
        f"{stage.region_id}/Tournaments/{stage.tournament_id}/"
        f"Seasons/{stage.season_id}/Stages/{stage.stage_id}"
    )
    return ResolvedWhoScoredStage(
        league_key=league.league_key,
        competition=league.name,
        target_season=target_season,
        provider_season=str(stage.provider_season),
        region_id=stage.region_id,
        tournament_id=stage.tournament_id,
        season_id=int(stage.season_id),
        stage_id=int(stage.stage_id),
        stats_url=stats_url,
        discovery_source=stage.discovery_source,
    )


def resolve_stage(
    db: Session,
    league_key: str,
    target_season: str,
    *,
    discovery: StageDiscovery | None = None,
    force_discovery: bool = False,
) -> ResolvedWhoScoredStage:
    league = get_tier_a_league_by_key(league_key)
    locator = TIER_A_WHOSCORED_LOCATORS.get(league_key)
    if league is None or locator is None:
        raise TierAWhoScoredError(
            "TIER_A_LEAGUE_NOT_FOUND",
            "League bukan bagian dari katalog Tier A.",
            status_code=400,
            context={"league_key": league_key, "target_season": target_season},
        )

    if not force_discovery:
        cached = _cache_candidates(
            db,
            league_key=league_key,
            target_season=target_season,
        )
        cached = [
            stage
            for stage in cached
            if stage.region_id == locator.region_id
            and stage.tournament_id == locator.tournament_id
        ]
        if cached:
            return _resolved(
                league,
                target_season,
                _select_exact_regular_stage(
                    cached,
                    league_key=league_key,
                    target_season=target_season,
                ),
            )

    adapter = discovery or ProviderStageDiscovery()
    try:
        candidates = adapter.discover(
            league=league,
            locator=locator,
            target_season=target_season,
        )
    except TierAWhoScoredError:
        raise
    except Exception as error:
        raise TierAWhoScoredError(
            "PROVIDER_DISCOVERY_UNAVAILABLE",
            "Discovery season/stage WhoScored gagal.",
            status_code=503,
            context={
                "league_key": league_key,
                "target_season": target_season,
                "provider_error": str(error),
            },
        ) from error

    selected = _select_exact_regular_stage(
        candidates,
        league_key=league_key,
        target_season=target_season,
    )
    if (
        selected.region_id != locator.region_id
        or selected.tournament_id != locator.tournament_id
    ):
        raise TierAWhoScoredError(
            "PROVIDER_DISCOVERY_UNAVAILABLE",
            "WhoScored discovery keluar dari tournament locator yang diharapkan.",
            status_code=503,
            context={
                "league_key": league_key,
                "target_season": target_season,
                "region_id": selected.region_id,
                "tournament_id": selected.tournament_id,
            },
        )
    _persist_discovery(
        db,
        league=league,
        target_season=target_season,
        selected=selected,
    )
    return _resolved(league, target_season, selected)


def validate_tier_a_records(
    records: list[dict],
    resolved: ResolvedWhoScoredStage,
) -> list[dict]:
    """Fail closed unless every provider team has stable identity and xG/xGA."""
    overall = [
        record
        for record in records
        if record.get("scope") == "Overall"
        and str(record.get("team_name") or "").strip()
    ]
    identities = [
        str(record.get("team_id") or record.get("teamId") or "").strip()
        for record in overall
    ]
    missing_identity = [
        str(record.get("team_name") or "unknown")
        for record, identity in zip(overall, identities)
        if not identity
    ]
    duplicate_identity = sorted({
        identity for identity in identities if identity and identities.count(identity) > 1
    })
    missing_xg = [
        str(record.get("team_name"))
        for record in overall
        if record.get("xg_pm") is None
    ]
    missing_xga = [
        str(record.get("team_name"))
        for record in overall
        if record.get("xga_pm") is None
    ]
    if (
        not records
        or not overall
        or missing_identity
        or duplicate_identity
        or missing_xg
        or missing_xga
    ):
        raise TierAWhoScoredError(
            "PROVIDER_STATS_INCOMPLETE",
            "Payload WhoScored tidak lengkap; tidak ada data yang disimpan.",
            status_code=502,
            context={
                "league_key": resolved.league_key,
                "target_season": resolved.target_season,
                "provider_season": resolved.provider_season,
                "stage_id": resolved.stage_id,
                "season_id": resolved.season_id,
                "n_teams": len(overall),
                "missing_identity": missing_identity,
                "duplicate_provider_identity": duplicate_identity,
                "missing_xg": missing_xg,
                "missing_xga": missing_xga,
            },
        )
    return overall
