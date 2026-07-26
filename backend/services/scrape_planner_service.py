"""Build safe scrape plans for dashboard-triggered jobs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from backend.models.database import (
    FotMobMatchLineupPlayer,
    MatchManagerAssignment,
    Match,
    TeamCanonical,
    TeamProviderId,
    WhoScoredStage,
    WhoScoredTeamStatsCanonical,
)
from backend.services.team_identity_service import VERIFIED_STATUSES, TeamIdentityService
from backend.services.match_identity_service import MatchIdentityService

SUPPORTED_SCOPES = {"continent", "international", "competition", "team", "all"}
SUPPORTED_MODES = {"missing_only", "failed_only", "force_refresh", "dry_run"}
_CONFED_PREFIXES = {
    "UEFA": ("uefa.",),
    "CONMEBOL": ("conmebol.",),
    "CONCACAF": ("concacaf.",),
    "AFC": ("afc.",),
    "CAF": ("caf.",),
    "OFC": ("ofc.",),
}


class ScrapePlannerService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.identity = TeamIdentityService(db)
        self.match_identity = MatchIdentityService(db)

    def build_team_stats_scope_plan(
        self,
        scope_type: str,
        scope_key: str | int | None,
        mode: str = "missing_only",
    ) -> dict[str, Any]:
        self._validate_scope(scope_type, mode)
        if scope_type == "team":
            return self._build_team_stats_team_plan(scope_key, mode)

        steps = []
        for stage in self._matching_stages(scope_type, scope_key):
            if self._stage_not_available(stage):
                steps.append(self._stage_step(stage, status="SKIPPED_NOT_AVAILABLE"))
                continue
            if mode == "missing_only" and self._stage_has_stats(stage):
                steps.append(self._stage_step(stage, status="SKIPPED_CACHE_HIT"))
                continue
            steps.append(self._stage_step(stage))

        return {
            "status": "READY",
            "scope_type": scope_type,
            "scope_key": str(scope_key) if scope_key is not None else None,
            "mode": mode,
            "estimated_items": len(steps),
            "estimated_duration_hint": "unknown",
            "steps": steps,
        }

    def build_match_lineup_plan(self, match_id: int) -> dict[str, Any]:
        deps = self.match_identity.prepare_fotmob_match_dependencies(match_id)
        if deps.get("status") != "READY":
            return self._match_mapping_required(match_id, deps)
        fotmob_match_id = self.match_identity.resolve_match_provider_id(match_id, "fotmob")
        if not fotmob_match_id:
            return {
                "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
                "match_id": match_id,
                "missing": ["fotmob_match_id"],
                "candidates": self.match_identity.find_fotmob_match_candidates(match_id),
            }
        return {
            "status": "READY",
            "match_id": match_id,
            "fotmob_match_id": fotmob_match_id,
            "estimated_items": 1,
            "estimated_duration_hint": "unknown",
            "dependencies": deps,
            "home": {
                "canonical_team_id": deps["home"]["canonical_team_id"],
                "fotmob_team_id": deps["home"]["fotmob_team_id"],
            },
            "away": {
                "canonical_team_id": deps["away"]["canonical_team_id"],
                "fotmob_team_id": deps["away"]["fotmob_team_id"],
            },
            "steps": [
                {
                    "provider": "fotmob",
                    "action": "scrape_lineup",
                    "match_id": match_id,
                    "fotmob_match_id": fotmob_match_id,
                    "home": {
                        "canonical_team_id": deps["home"]["canonical_team_id"],
                        "fotmob_team_id": deps["home"]["fotmob_team_id"],
                    },
                    "away": {
                        "canonical_team_id": deps["away"]["canonical_team_id"],
                        "fotmob_team_id": deps["away"]["fotmob_team_id"],
                    },
                    "team_ids": [deps["home"]["fotmob_team_id"], deps["away"]["fotmob_team_id"]],
                }
            ],
        }

    def build_match_player_stats_plan(self, match_id: int) -> dict[str, Any]:
        deps = self.match_identity.prepare_fotmob_match_dependencies(match_id)
        if deps.get("status") != "READY":
            return self._match_mapping_required(match_id, deps)
        fotmob_match_id = self.match_identity.resolve_match_provider_id(match_id, "fotmob")
        if not fotmob_match_id:
            return {
                "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
                "match_id": match_id,
                "missing": ["fotmob_match_id"],
                "candidates": self.match_identity.find_fotmob_match_candidates(match_id),
            }
        steps = []
        requires = []
        if not self._has_fotmob_lineup(match_id):
            requires.append("MATCH_LINEUP")
            steps.extend(self.build_match_lineup_plan(match_id).get("steps") or [])
        steps.append({
            "provider": "fotmob",
            "action": "scrape_player_stats",
            "match_id": match_id,
            "fotmob_match_id": fotmob_match_id,
            "home": {
                "canonical_team_id": deps["home"]["canonical_team_id"],
                "fotmob_team_id": deps["home"]["fotmob_team_id"],
            },
            "away": {
                "canonical_team_id": deps["away"]["canonical_team_id"],
                "fotmob_team_id": deps["away"]["fotmob_team_id"],
            },
            "team_ids": [deps["home"]["fotmob_team_id"], deps["away"]["fotmob_team_id"]],
        })
        return {
            "status": "READY",
            "match_id": match_id,
            "fotmob_match_id": fotmob_match_id,
            "requires": requires,
            "estimated_items": len(steps),
            "estimated_duration_hint": "unknown",
            "dependencies": deps,
            "steps": steps,
        }

    def build_match_history_context_plan(self, match_id: int, url_override: str | None = None) -> dict[str, Any]:
        match = self.db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return {"status": "MATCH_NOT_FOUND", "match_id": match_id}
        if not match.home_canonical_team_id or not match.away_canonical_team_id:
            missing = []
            if not match.home_canonical_team_id:
                missing.append("home.canonical_team_id")
            if not match.away_canonical_team_id:
                missing.append("away.canonical_team_id")
            return {"status": "TEAM_MAPPING_REQUIRED", "match_id": match_id, "missing": missing}
        whoscored_match_id = self.match_identity.resolve_whoscored_match_id(match_id)
        if not whoscored_match_id and url_override:
            whoscored_match_id = self._whoscored_match_id_from_url(url_override)
        if not whoscored_match_id:
            return {
                "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
                "match_id": match_id,
                "missing": ["whoscored_match_id"],
                "candidates": self.match_identity.find_whoscored_match_candidate(match_id),
            }
        return {
            "status": "READY",
            "match_id": match_id,
            "whoscored_match_id": whoscored_match_id,
            "estimated_items": 1,
            "estimated_duration_hint": "unknown",
            "steps": [{
                "provider": "whoscored",
                "action": "scrape_match_context",
                "match_id": match_id,
                "whoscored_match_id": whoscored_match_id,
                "whoscored_url": url_override or self.match_identity.resolve_whoscored_match_url(match_id),
            }],
        }

    def build_match_manager_context_plan(self, match_id: int) -> dict[str, Any]:
        deps = self.match_identity.prepare_fotmob_match_dependencies(match_id)
        if deps.get("status") != "READY":
            return self._match_mapping_required(match_id, deps)
        fotmob_match_id = self.match_identity.resolve_match_provider_id(match_id, "fotmob")
        if not fotmob_match_id:
            return {
                "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
                "match_id": match_id,
                "missing": ["fotmob_match_id"],
                "candidates": self.match_identity.find_fotmob_match_candidates(match_id),
            }
        steps = []
        requires = []
        if not self._has_fotmob_lineup(match_id):
            requires.append("MATCH_LINEUP")
            steps.extend(self.build_match_lineup_plan(match_id).get("steps") or [])
        steps.append({
            "provider": "fotmob",
            "action": "scrape_manager_context",
            "match_id": match_id,
            "fotmob_match_id": fotmob_match_id,
        })
        return {
            "status": "READY",
            "match_id": match_id,
            "fotmob_match_id": fotmob_match_id,
            "requires": requires,
            "estimated_items": len(steps),
            "estimated_duration_hint": "unknown",
            "dependencies": deps,
            "steps": steps,
        }

    def build_match_all_data_plan(self, match_id: int) -> dict[str, Any]:
        deps = self.identity.prepare_match_scrape_dependencies(match_id)
        if deps.get("status") != "READY":
            # `prepare_match_scrape_dependencies` mensyaratkan espn+fotmob+whoscored.
            # Tapi match-detail (lineup/H2H/form/player) 100% FotMob untuk SEMUA tier;
            # WhoScored cuma provider Tier A dan step-nya di plan ini memang sudah
            # SKIPPED_NOT_AVAILABLE. Mapping whoscored yang absen TIDAK boleh memblokir
            # seluruh plan — dulu liga Tier B/C ber-fotmob lengkap tetap mentok
            # TEAM_MAPPING_REQUIRED gara-gara 'home.whoscored_team_id' (mis. 22874
            # BK Häcken–AIK) lalu jatuh ke Sofascore.
            blocking = [m for m in deps.get("missing", []) if not m.endswith(".whoscored_team_id")]
            if blocking:
                return self._match_mapping_required(match_id, deps)
        lineup_plan = self.build_match_lineup_plan(match_id)
        if lineup_plan.get("status") != "READY":
            return lineup_plan
        steps = [
            {
                "provider": "whoscored",
                "action": "scrape_team_stats",
                "match_id": match_id,
                "side": "home",
                "canonical_team_id": deps["home"]["canonical_team_id"],
                "provider_team_id": deps["home"]["whoscored_team_id"],
                "execution_status": "SKIPPED_NOT_AVAILABLE",
            },
            {
                "provider": "whoscored",
                "action": "scrape_team_stats",
                "match_id": match_id,
                "side": "away",
                "canonical_team_id": deps["away"]["canonical_team_id"],
                "provider_team_id": deps["away"]["whoscored_team_id"],
                "execution_status": "SKIPPED_NOT_AVAILABLE",
            },
        ]
        history_plan = self.build_match_history_context_plan(match_id)
        if history_plan.get("status") == "READY":
            steps.extend(history_plan["steps"])
        else:
            steps.append({
                "provider": "whoscored",
                "action": "scrape_match_context",
                "match_id": match_id,
                "execution_status": "SKIPPED_NOT_AVAILABLE",
                "reason": f"{history_plan.get('status')}: whoscored_match_id",
                "missing": history_plan.get("missing", []),
            })
        steps.extend(lineup_plan["steps"])
        player_stats_plan = self.build_match_player_stats_plan(match_id)
        if player_stats_plan.get("status") == "READY":
            steps.extend([
                step for step in player_stats_plan["steps"]
                if not (step.get("provider") == "fotmob" and step.get("action") == "scrape_lineup")
            ])
        else:
            # Soft-fail: fotmob_match_id belum di-mapping atau deps lain tidak siap.
            # Jangan abort seluruh plan — tambah SKIPPED step, lanjutkan step berikutnya.
            steps.append({
                "provider": "fotmob",
                "action": "scrape_player_stats",
                "match_id": match_id,
                "execution_status": "SKIPPED_NOT_AVAILABLE",
                "reason": player_stats_plan.get("status"),
                "missing": player_stats_plan.get("missing", []),
                "candidates": player_stats_plan.get("candidates", []),
            })
        manager_plan = self.build_match_manager_context_plan(match_id)
        if manager_plan.get("status") == "READY":
            steps.extend([
                step for step in manager_plan["steps"]
                if not (step.get("provider") == "fotmob" and step.get("action") == "scrape_lineup")
            ])
        else:
            steps.append({
                "provider": "fotmob",
                "action": "scrape_manager_context",
                "match_id": match_id,
                "execution_status": "SKIPPED_NOT_AVAILABLE",
                "reason": manager_plan.get("status"),
                "missing": manager_plan.get("missing", []),
            })
        # H2H + recent form: baca dari FotMobMatchLineupRaw.raw_json['h2h'] yg sudah ada
        # (tidak butuh Playwright extra — data sudah di-fetch saat scrape_lineup)
        steps.append({
            "provider": "fotmob",
            "action": "save_form_h2h",
            "match_id": match_id,
            "home_canonical_team_id": deps["home"]["canonical_team_id"],
            "away_canonical_team_id": deps["away"]["canonical_team_id"],
        })
        # Odds: 1xBet by team name + date, tidak butuh sofascore_event_id
        steps.append({
            "provider": "1xbet",
            "action": "fetch_odds",
            "match_id": match_id,
        })
        return {
            "status": "READY",
            "match_id": match_id,
            "estimated_items": len(steps),
            "estimated_duration_hint": "unknown",
            "dependencies": deps,
            "steps": steps,
        }

    def _has_fotmob_lineup(self, match_id: int) -> bool:
        return bool(self.db.query(func.count(FotMobMatchLineupPlayer.id)).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id)
        ).scalar())

    def _whoscored_match_id_from_url(self, url: str | None) -> str | None:
        import re

        match = re.search(r"/matches/(\d+)(?:/|$)", url or "")
        return match.group(1) if match else None

    def _build_team_stats_team_plan(self, scope_key: str | int | None, mode: str) -> dict[str, Any]:
        if scope_key in (None, ""):
            return {"status": "INVALID_SCOPE", "missing": ["scope_key"]}
        team = self.db.query(TeamCanonical).filter(TeamCanonical.id == int(scope_key)).first()
        if not team:
            return {"status": "TEAM_NOT_FOUND", "scope_key": str(scope_key)}
        mapping = self.db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == team.id,
            TeamProviderId.provider == "whoscored",
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).first()
        if not mapping:
            return {
                "status": "TEAM_MAPPING_REQUIRED",
                "scope_type": "team",
                "scope_key": str(scope_key),
                "missing": ["team.whoscored_team_id"],
            }
        step = {
            "provider": "whoscored",
            "action": "scrape_team_stats",
            "canonical_team_id": team.id,
            "provider_team_id": mapping.provider_team_id,
            "provider_team_name": mapping.provider_team_name,
            "execution_status": "SKIPPED_NOT_IMPLEMENTED",
        }
        return {
            "status": "READY",
            "scope_type": "team",
            "scope_key": str(scope_key),
            "mode": mode,
            "estimated_items": 1,
            "estimated_duration_hint": "unknown",
            "steps": [step],
        }

    def _matching_stages(self, scope_type: str, scope_key: str | int | None) -> list[WhoScoredStage]:
        q = self.db.query(WhoScoredStage).filter(
            WhoScoredStage.provider == "whoscored",
            WhoScoredStage.stage_id.isnot(None),
            WhoScoredStage.status != "STALE",
            WhoScoredStage.scan_status != "STALE",
        )
        if scope_type == "competition":
            key = str(scope_key or "")
            q = q.filter(or_(WhoScoredStage.stage_id == key, WhoScoredStage.league_key_internal == key))
        elif scope_type == "international":
            q = q.filter(
                or_(
                    WhoScoredStage.competition_type == "international",
                    WhoScoredStage.league_key_internal.like("fifa.%"),
                    WhoScoredStage.league_key_internal.like("uefa.%"),
                    WhoScoredStage.league_key_internal.like("conmebol.%"),
                    WhoScoredStage.league_key_internal.like("concacaf.%"),
                    WhoScoredStage.league_key_internal.like("afc.%"),
                    WhoScoredStage.league_key_internal.like("caf.%"),
                    WhoScoredStage.league_key_internal.like("ofc.%"),
                )
            )
        elif scope_type == "continent":
            confed = self._continent_confederation(str(scope_key or ""))
            prefixes = _CONFED_PREFIXES.get(confed, ())
            if not prefixes:
                return []
            rows = q.order_by(WhoScoredStage.league_key_internal, WhoScoredStage.season_id).all()
            return [
                row for row in rows
                if any((row.league_key_internal or "").startswith(prefix) for prefix in prefixes)
            ]
        return q.order_by(WhoScoredStage.league_key_internal, WhoScoredStage.season_id).all()

    def _stage_step(self, stage: WhoScoredStage, *, status: str = "READY") -> dict[str, Any]:
        return {
            "provider": "whoscored",
            "action": "scrape_team_stats_stage",
            "stage_id": str(stage.stage_id),
            "league_key_internal": stage.league_key_internal,
            "season_id": str(stage.season_id) if stage.season_id is not None else None,
            "stage_name": stage.stage_name,
            "region_id": stage.region_id,
            "tournament_id": stage.tournament_id,
            "competition_type": stage.competition_type,
            "execution_status": status,
        }

    def _stage_has_stats(self, stage: WhoScoredStage) -> bool:
        return bool(self.db.query(func.count(WhoScoredTeamStatsCanonical.id)).filter(
            WhoScoredTeamStatsCanonical.provider == "whoscored",
            WhoScoredTeamStatsCanonical.stage_id == str(stage.stage_id),
            WhoScoredTeamStatsCanonical.season_id == str(stage.season_id),
        ).scalar())

    def _stage_not_available(self, stage: WhoScoredStage) -> bool:
        values = {
            (stage.status or "").upper(),
            (stage.scan_status or "").upper(),
            (stage.fixture_count_status or "").upper(),
        }
        return "SKIPPED_NOT_AVAILABLE" in values or "NOT_AVAILABLE" in values

    def _validate_scope(self, scope_type: str, mode: str) -> None:
        if scope_type not in SUPPORTED_SCOPES:
            raise ValueError(f"unsupported team stats scope_type: {scope_type}")
        if mode not in SUPPORTED_MODES:
            raise ValueError(f"unsupported scrape mode: {mode}")

    def _continent_confederation(self, key: str) -> str | None:
        config_path = Path(__file__).resolve().parents[2] / "config" / "scrape_scopes.json"
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        return payload.get("continents", {}).get(key, {}).get("confederation")

    def _match_mapping_required(self, match_id: int, deps: dict[str, Any]) -> dict[str, Any]:
        match = self.db.query(Match).filter(Match.id == match_id).first()
        return {
            "status": deps.get("status", "TEAM_MAPPING_REQUIRED"),
            "match_id": match_id,
            "match": f"{match.home_team} vs {match.away_team}" if match else None,
            "missing": deps.get("missing", []),
        }
