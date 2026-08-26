"""Canonical team identity resolver.

This layer connects provider-native identities (ESPN, FotMob, WhoScored,
Sofascore) to stable internal team IDs. It deliberately keeps fuzzy matches as
CANDIDATE records so production flows only consume verified mappings.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy.orm import Session
from sqlalchemy import or_

from backend.models.database import (
    Match,
    TeamStats,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
)

VERIFIED_STATUSES = {"AUTO_VERIFIED", "MANUAL_APPROVED"}
VALID_MAPPING_STATUSES = VERIFIED_STATUSES | {"CANDIDATE", "REJECTED"}


@dataclass
class TeamIdentityCandidate:
    canonical_team_id: int
    canonical_name: str
    confidence: float
    reason: str
    status: str = "CANDIDATE"

    def as_dict(self) -> dict[str, Any]:
        return {
            "canonical_team_id": self.canonical_team_id,
            "canonical_name": self.canonical_name,
            "confidence": round(self.confidence, 4),
            "reason": self.reason,
            "status": self.status,
        }


def normalize_team_name(name: str | None) -> str:
    value = unicodedata.normalize("NFKD", name or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = value.replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def identity_team_names(db: Session, canonical_team_id: int | None) -> set[str]:
    """Semua nama yang dikenal milik satu identitas klub.

    Gabungan `canonical_name` + seluruh alias + nama provider yang sudah
    TERVERIFIKASI. Diekstrak agar `resolve_team_stats_row` dan pembaca lain
    (mis. endpoint `GET /stats`) memakai definisi identitas yang SAMA —
    menyalinnya adalah kelas bug yang berulang di repo ini.
    """
    if not canonical_team_id:
        return set()
    names: set[str] = set()
    team = db.query(TeamCanonical).filter(TeamCanonical.id == canonical_team_id).first()
    if team and team.canonical_name:
        names.add(team.canonical_name)
    names.update(
        alias.alias
        for alias in db.query(TeamAliasCanonical).filter(
            TeamAliasCanonical.canonical_team_id == canonical_team_id
        ).all()
        if alias.alias
    )
    names.update(
        mapping.provider_team_name
        for mapping in db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == canonical_team_id,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).all()
        if mapping.provider_team_name
    )
    return names


def resolve_team_stats_row(
    db: Session,
    team_name: str,
    league: str,
    canonical_team_id: int | None = None,
    preferred_season: str | None = None,
    excluded_seasons: tuple[str, ...] = ("PIT", "NT_PIT"),
    as_of: datetime | None = None,
) -> TeamStats | None:
    """Resolve a league-scoped TeamStats row from canonical identity first.

    TeamStats keeps provider-native display names while Match keeps the stable
    canonical ID.  This bridge prevents names such as ``Anzoátegui FC`` and
    ``Academia Anzoátegui`` from becoming a false missing-data case.  It also
    deliberately refuses ambiguous fuzzy matches: a missing row is safer than
    silently borrowing another club's statistics.
    """
    query = db.query(TeamStats).filter(TeamStats.league == league)
    if excluded_seasons:
        query = query.filter(
            or_(TeamStats.season.is_(None), TeamStats.season.notin_(excluded_seasons))
        )
    if as_of is not None:
        # TeamStats is a mutable materialization. Unknown availability or a
        # refresh after the decision cannot be asserted as point-in-time data.
        query = query.filter(
            TeamStats.updated_at.isnot(None),
            TeamStats.updated_at <= as_of,
        )
    rows = query.all()

    def _has_real_xg(row: TeamStats) -> bool:
        """xG yang benar-benar terisi. Nol itu sentinel "kolom sumber kosong",
        bukan nilai — doktrin yang sama dengan `_pos()` di seluruh repo."""
        for key in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                    "ws_xg_per_match", "sc_xg_per_match"):
            value = getattr(row, key, None)
            try:
                if value is not None and float(value) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _latest(candidates: list[TeamStats]) -> TeamStats | None:
        if not candidates:
            return None
        if preferred_season is not None:
            preferred = [row for row in candidates if row.season == preferred_season]
            if preferred:
                candidates = preferred
        # Di antara kandidat SEMUSIM, pilih yang datanya benar-benar ada.
        # Sebelumnya urutannya hanya `season` menurun — dan `sorted` itu stabil,
        # jadi saat satu klub punya DUA baris di musim yang sama (nama provider
        # berbeda, mis. `Boyacá Chicó` vs `Boyacá Chicó FC`) pemenangnya
        # ditentukan urutan query, bukan kualitas data: baris tanpa xG bisa
        # mengalahkan baris ber-xG dan λ jatuh ke placeholder. Peringkat ini
        # sengaja mencerminkan `_domestic_row_rank` di `prediction_service`
        # supaya dua jalur baca tak memakai aturan berbeda.
        return sorted(
            candidates,
            key=lambda row: (str(row.season or ""), _has_real_xg(row),
                             row.matches_played or 0),
            reverse=True,
        )[0]

    identity_names = identity_team_names(db, canonical_team_id)

    requested = normalize_team_name(team_name)
    normalized_names = {normalize_team_name(name) for name in identity_names if name}
    if requested:
        normalized_names.add(requested)
    identity_rows = [
        row for row in rows
        if normalize_team_name(row.team_name) in normalized_names
    ]
    row = _latest(identity_rows)
    if row:
        return row

    # No canonical identity available: allow only accent/punctuation-insensitive
    # exact matching, then a very conservative unique fuzzy match.
    exact_rows = [row for row in rows if normalize_team_name(row.team_name) == requested]
    row = _latest(exact_rows)
    if row:
        return row

    scored = sorted(
        [
            (SequenceMatcher(None, requested, normalize_team_name(row.team_name)).ratio(), row)
            for row in rows
        ],
        key=lambda item: item[0],
        reverse=True,
    )
    if scored and scored[0][0] >= 0.94:
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        if scored[0][0] - runner_up >= 0.04:
            return scored[0][1]
    return None


class TeamIdentityService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self._team_cache: list[TeamCanonical] | None = None
        self._alias_team_cache: list[tuple[TeamAliasCanonical, TeamCanonical]] | None = None

    def _clear_cache(self) -> None:
        self._team_cache = None
        self._alias_team_cache = None

    def _teams(self) -> list[TeamCanonical]:
        if self._team_cache is None:
            # Merged identities are retained for audit/history but must never
            # participate in a fresh name resolution, otherwise an ESPN alias
            # can recreate the very duplicate canonical we just reconciled.
            self._team_cache = self.db.query(TeamCanonical).filter(
                TeamCanonical.status != "MERGED"
            ).all()
        return self._team_cache

    def _alias_team_rows(self) -> list[tuple[TeamAliasCanonical, TeamCanonical]]:
        if self._alias_team_cache is None:
            self._alias_team_cache = (
                self.db.query(TeamAliasCanonical, TeamCanonical)
                .join(TeamCanonical, TeamCanonical.id == TeamAliasCanonical.canonical_team_id)
                .filter(TeamCanonical.status != "MERGED")
                .all()
            )
        return self._alias_team_cache

    def best_canonical_id_for_name(self, name: str) -> int | None:
        """
        Resolve nama tim ASLI (bukan placeholder) → canonical_team_id dengan verified
        provider-mapping TERBANYAK. Tie-break: id terkecil (identitas tertua, di atas
        duplikat hasil resolution).

        Dipakai untuk re-point `Match.{side}_canonical_team_id` saat placeholder
        knockout ter-resolve ke nama asli — memilih identitas tim sungguhan (yang punya
        mapping WhoScored/FotMob/ESPN) ketimbang placeholder yatim / duplikat kosong.
        Nama placeholder ('Group A 2nd Place', dll) TIDAK akan match nama tim asli →
        otomatis terabaikan. Return None bila tak ada canonical bernama sama.
        """
        norm = normalize_team_name(name)
        if not norm:
            return None
        # Kandidat dari canonical_name DAN alias (alias-aware) — nama display ESPN sering
        # beda dari canonical_name (mis. 'United States' vs canonical 'USA', 'Congo DR' vs
        # 'DR Congo'); tanpa alias, selektor name-only salah pilih / miss.
        cand_ids: set[int] = {
            t.id for t in self._teams() if normalize_team_name(t.canonical_name) == norm
        }
        for alias, team in self._alias_team_rows():
            if normalize_team_name(alias.alias) == norm:
                cand_ids.add(team.id)
        if not cand_ids:
            return None

        def _verified_count(cid: int) -> int:
            return self.db.query(TeamProviderId).filter(
                TeamProviderId.canonical_team_id == cid,
                TeamProviderId.status.in_(VERIFIED_STATUSES),
            ).count()

        # Pilih verified-mapping terbanyak (identitas tim sungguhan di atas duplikat/
        # placeholder kosong); tie-break id terkecil (identitas tertua).
        return max(cand_ids, key=lambda cid: (_verified_count(cid), -cid))

    def resolve_team_by_provider(
        self,
        provider: str,
        provider_team_id: str | int | None,
        *,
        production_only: bool = True,
    ) -> int | None:
        if provider_team_id in (None, ""):
            return None
        q = self.db.query(TeamProviderId).filter(
            TeamProviderId.provider == provider,
            TeamProviderId.provider_team_id == str(provider_team_id),
        )
        if production_only:
            q = q.filter(TeamProviderId.status.in_(VERIFIED_STATUSES))
        row = q.first()
        return int(row.canonical_team_id) if row else None

    def resolve_team_by_name(
        self,
        provider: str,
        name: str,
        country: str | None = None,
        is_national_team: bool | None = None,
        *,
        include_fuzzy: bool = True,
    ) -> list[TeamIdentityCandidate]:
        norm = normalize_team_name(name)
        if not norm:
            return []

        candidates: dict[int, TeamIdentityCandidate] = {}

        for alias, team in self._alias_team_rows():
            if normalize_team_name(alias.alias) != norm:
                continue
            if alias.provider not in (None, provider):
                continue
            if country and team.country and normalize_team_name(team.country) != normalize_team_name(country):
                continue
            if is_national_team is not None and bool(team.is_national_team) != bool(is_national_team):
                continue
            candidates[team.id] = TeamIdentityCandidate(
                canonical_team_id=team.id,
                canonical_name=team.canonical_name,
                confidence=1.0,
                reason="alias_exact",
                status="AUTO_VERIFIED",
            )

        team_rows = self._teams()
        for team in team_rows:
            if normalize_team_name(team.canonical_name) != norm:
                continue
            if country and team.country and normalize_team_name(team.country) != normalize_team_name(country):
                continue
            if is_national_team is not None and bool(team.is_national_team) != bool(is_national_team):
                continue
            candidates.setdefault(
                team.id,
                TeamIdentityCandidate(
                    canonical_team_id=team.id,
                    canonical_name=team.canonical_name,
                    confidence=1.0,
                    reason="canonical_name_exact",
                    status="AUTO_VERIFIED",
                ),
            )

        if candidates:
            exact = sorted(candidates.values(), key=lambda c: (-c.confidence, c.canonical_name))
            if len(exact) == 1:
                return exact
            return [
                TeamIdentityCandidate(
                    canonical_team_id=c.canonical_team_id,
                    canonical_name=c.canonical_name,
                    confidence=0.5,
                    reason=f"ambiguous_{c.reason}",
                    status="CANDIDATE",
                )
                for c in exact
            ]

        if not include_fuzzy:
            return []

        fuzzy: list[TeamIdentityCandidate] = []
        for team in team_rows:
            if is_national_team is not None and bool(team.is_national_team) != bool(is_national_team):
                continue
            score = SequenceMatcher(None, norm, normalize_team_name(team.canonical_name)).ratio()
            if score >= 0.75:
                fuzzy.append(TeamIdentityCandidate(
                    canonical_team_id=team.id,
                    canonical_name=team.canonical_name,
                    confidence=score,
                    reason="fuzzy_name_candidate",
                    status="CANDIDATE",
                ))
        return sorted(fuzzy, key=lambda c: (-c.confidence, c.canonical_name))[:10]

    def upsert_canonical_team(
        self,
        canonical_name: str,
        *,
        country: str | None = None,
        is_national_team: bool = False,
        confederation: str | None = None,
        status: str = "ACTIVE",
    ) -> TeamCanonical:
        name_norm = normalize_team_name(canonical_name)
        country_norm = normalize_team_name(country)
        row = None
        for existing in self.db.query(TeamCanonical).filter(
            TeamCanonical.is_national_team == bool(is_national_team),
            TeamCanonical.status != "MERGED",
        ).all():
            if (
                normalize_team_name(existing.canonical_name) == name_norm
                and normalize_team_name(existing.country) == country_norm
            ):
                row = existing
                break
        if row is None:
            row = TeamCanonical(
                canonical_name=canonical_name,
                country=country,
                is_national_team=bool(is_national_team),
                confederation=confederation,
                status=status,
            )
            self.db.add(row)
            self.db.flush()
            self._clear_cache()
        else:
            if confederation and not row.confederation:
                row.confederation = confederation
            if country and not row.country:
                row.country = country
            row.status = row.status or status
        return row

    def upsert_provider_mapping(
        self,
        canonical_team_id: int,
        provider: str,
        provider_team_id: str | int,
        provider_team_name: str,
        *,
        league_key: str | None = None,
        season_key: str | None = None,
        stage_id: str | None = None,
        confidence: float = 1.0,
        status: str = "CANDIDATE",
        source: str = "system",
    ) -> TeamProviderId:
        if status not in VALID_MAPPING_STATUSES:
            raise ValueError(f"invalid team provider mapping status: {status}")
        row = self.db.query(TeamProviderId).filter(
            TeamProviderId.provider == provider,
            TeamProviderId.provider_team_id == str(provider_team_id),
        ).first()
        if row and row.canonical_team_id != canonical_team_id:
            raise ValueError(
                f"provider team already mapped: {provider}:{provider_team_id} "
                f"-> canonical {row.canonical_team_id}"
            )
        if row is None:
            row = TeamProviderId(
                canonical_team_id=canonical_team_id,
                provider=provider,
                provider_team_id=str(provider_team_id),
                provider_team_name=provider_team_name,
            )
            self.db.add(row)
        row.provider_team_name = provider_team_name
        row.league_key = league_key
        row.season_key = season_key
        row.stage_id = stage_id
        row.confidence = confidence
        row.status = status
        row.source = source
        self.db.flush()
        self._clear_cache()
        return row

    def upsert_alias(
        self,
        canonical_team_id: int,
        alias: str,
        *,
        provider: str | None = None,
        source: str = "system",
    ) -> TeamAliasCanonical:
        alias_norm = normalize_team_name(alias)
        provider_key = provider or ""
        for row in self.db.query(TeamAliasCanonical).filter(
            TeamAliasCanonical.canonical_team_id == canonical_team_id
        ).all():
            if normalize_team_name(row.alias) == alias_norm and (row.provider or "") == provider_key:
                return row
        row = TeamAliasCanonical(
            canonical_team_id=canonical_team_id,
            alias=alias,
            provider=provider,
            source=source,
        )
        self.db.add(row)
        self.db.flush()
        self._clear_cache()
        return row

    def link_provider_team_to_canonical(
        self,
        *,
        canonical_team_id: int,
        provider: str,
        provider_team_id: str | int,
        provider_team_name: str,
        manual: bool = False,
        **kwargs: Any,
    ) -> TeamProviderId:
        return self.upsert_provider_mapping(
            canonical_team_id,
            provider,
            provider_team_id,
            provider_team_name,
            status="MANUAL_APPROVED" if manual else "AUTO_VERIFIED",
            source="manual" if manual else kwargs.pop("source", "system"),
            **kwargs,
        )

    def prepare_match_scrape_dependencies(self, match_id: int) -> dict[str, Any]:
        match = self.db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return {"match_id": match_id, "status": "MATCH_NOT_FOUND"}

        missing: list[str] = []

        def _side_payload(side: str) -> dict[str, Any]:
            canonical_id = getattr(match, f"{side}_canonical_team_id")
            payload = {"canonical_team_id": canonical_id}
            if not canonical_id:
                missing.append(f"{side}.canonical_team_id")
                payload.update({"espn_team_id": None, "fotmob_team_id": None, "whoscored_team_id": None})
                return payload

            for provider in ("espn", "fotmob", "whoscored"):
                row = self.db.query(TeamProviderId).filter(
                    TeamProviderId.canonical_team_id == canonical_id,
                    TeamProviderId.provider == provider,
                    TeamProviderId.status.in_(VERIFIED_STATUSES),
                ).first()
                key = f"{provider}_team_id"
                payload[key] = row.provider_team_id if row else None
                if row is None:
                    missing.append(f"{side}.{key}")
            return payload

        result = {
            "match_id": match_id,
            "status": "READY",
            "home": _side_payload("home"),
            "away": _side_payload("away"),
        }
        if missing:
            result["status"] = "TEAM_MAPPING_REQUIRED"
            result["missing"] = missing
        return result

    def build_one_click_scrape_plan(self, match_id: int) -> dict[str, Any]:
        dependencies = self.prepare_match_scrape_dependencies(match_id)
        if dependencies.get("status") != "READY":
            return {
                "match_id": match_id,
                "status": dependencies.get("status", "TEAM_MAPPING_REQUIRED"),
                "missing": dependencies.get("missing", []),
            }

        home = dependencies["home"]
        away = dependencies["away"]
        return {
            "match_id": match_id,
            "status": "READY",
            "dependencies": dependencies,
            "steps": [
                {
                    "provider": "whoscored",
                    "action": "scrape_team_stats",
                    "team_ids": [home["whoscored_team_id"], away["whoscored_team_id"]],
                },
                {
                    "provider": "fotmob",
                    "action": "scrape_lineup_players",
                    "team_ids": [home["fotmob_team_id"], away["fotmob_team_id"]],
                },
            ],
        }
