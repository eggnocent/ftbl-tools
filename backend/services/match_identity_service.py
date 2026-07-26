"""Provider-native match identity resolver."""

from __future__ import annotations

from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any

import requests
from sqlalchemy.orm import Session

from backend.models.database import Match, MatchProviderId, TeamProviderId, WhoScoredMatch
from backend.scraper.team_alias import search_terms, team_fuzzy
from backend.services.team_identity_service import VERIFIED_STATUSES

VALID_MATCH_MAPPING_STATUSES = VERIFIED_STATUSES | {"CANDIDATE", "REJECTED"}
FOTMOB_SUGGEST_URL = "https://apigw.fotmob.com/searchapi/suggest"
FOTMOB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Origin": "https://www.fotmob.com",
}


class MatchIdentityService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def resolve_match_provider_id(
        self,
        match_id: str | int,
        provider: str,
        *,
        production_only: bool = True,
    ) -> str | None:
        q = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == provider,
        )
        if production_only:
            q = q.filter(MatchProviderId.status.in_(VERIFIED_STATUSES))
        row = q.first()
        return row.provider_match_id if row else None

    def get_match_provider_mapping(
        self,
        match_id: str | int,
        provider: str,
        *,
        production_only: bool = True,
    ) -> MatchProviderId | None:
        q = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == provider,
        )
        if production_only:
            q = q.filter(MatchProviderId.status.in_(VERIFIED_STATUSES))
        return q.first()

    def upsert_match_provider_id(
        self,
        *,
        match_id: str | int,
        provider: str,
        provider_match_id: str | int,
        provider_match_name: str | None = None,
        provider_match_url: str | None = None,
        confidence: float = 1.0,
        status: str = "CANDIDATE",
        source: str = "system",
        force: bool = False,
        allow_manual_overwrite: bool = False,
    ) -> MatchProviderId:
        if status not in VALID_MATCH_MAPPING_STATUSES:
            raise ValueError(f"invalid match provider mapping status: {status}")
        match_key = str(match_id)
        provider_id = str(provider_match_id)
        row = self.db.query(MatchProviderId).filter(
            MatchProviderId.provider == provider,
            MatchProviderId.provider_match_id == provider_id,
        ).first()
        if row and row.match_id != match_key:
            raise ValueError(
                f"provider match already mapped: {provider}:{provider_id} -> match {row.match_id}"
            )
        by_match = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == match_key,
            MatchProviderId.provider == provider,
        ).first()
        if by_match and by_match.provider_match_id != provider_id:
            if not self._can_replace_mapping(
                by_match,
                incoming_confidence=float(confidence),
                incoming_status=status,
                force=force,
                allow_manual_overwrite=allow_manual_overwrite,
            ):
                return by_match
            row = by_match
            row.provider_match_id = provider_id
        if row is None:
            row = by_match or MatchProviderId(
                match_id=match_key,
                provider=provider,
                provider_match_id=provider_id,
            )
            self.db.add(row)
        if not self._can_update_mapping(
            row,
            incoming_confidence=float(confidence),
            incoming_status=status,
            force=force,
            allow_manual_overwrite=allow_manual_overwrite,
        ):
            return row
        row.provider_match_name = provider_match_name
        row.provider_match_url = provider_match_url
        row.confidence = confidence
        row.status = status
        row.source = source
        row.updated_at = datetime.utcnow()
        self.db.flush()
        return row

    def resolve_whoscored_match_id(self, match_id: str | int) -> str | None:
        return self.resolve_match_provider_id(match_id, "whoscored")

    def resolve_whoscored_match_url(self, match_id: str | int) -> str | None:
        row = self.get_match_provider_mapping(match_id, "whoscored")
        if row and row.provider_match_url:
            return row.provider_match_url
        provider_id = row.provider_match_id if row else self.resolve_whoscored_match_id(match_id)
        if not provider_id:
            return None
        ws = self.db.query(WhoScoredMatch).filter(
            WhoScoredMatch.provider == "whoscored",
            WhoScoredMatch.whoscored_match_id == int(provider_id),
        ).first()
        return ws.match_url if ws and ws.match_url else None

    def find_whoscored_match_candidate(self, match_id: str | int) -> list[dict[str, Any]]:
        match = self.db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return []
        existing = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == "whoscored",
        ).all()
        candidates = [
            {
                "provider": "whoscored",
                "provider_match_id": row.provider_match_id,
                "provider_match_name": row.provider_match_name,
                "provider_match_url": row.provider_match_url,
                "confidence": float(row.confidence or 0),
                "status": row.status,
                "source": row.source,
                "reason": "existing_match_provider_mapping",
            }
            for row in existing
        ]
        home_ws = self._team_provider_id(match.home_canonical_team_id, "whoscored")
        away_ws = self._team_provider_id(match.away_canonical_team_id, "whoscored")
        if not (home_ws and away_ws):
            return candidates
        try:
            home_ws_int = int(home_ws)
            away_ws_int = int(away_ws)
        except (TypeError, ValueError):
            return candidates
        q = self.db.query(WhoScoredMatch).filter(
            WhoScoredMatch.provider == "whoscored",
            WhoScoredMatch.home_team_id == home_ws_int,
            WhoScoredMatch.away_team_id == away_ws_int,
        )
        if match.match_date:
            start = match.match_date - timedelta(days=2)
            end = match.match_date + timedelta(days=2)
            q = q.filter(WhoScoredMatch.kickoff_time >= start, WhoScoredMatch.kickoff_time <= end)
        rows = q.order_by(WhoScoredMatch.kickoff_time.desc().nullslast()).limit(10).all()
        scored: list[dict[str, Any]] = []
        for row in rows:
            hours = None
            if match.match_date and row.kickoff_time:
                hours = round(abs((row.kickoff_time - match.match_date).total_seconds()) / 3600, 2)
            confidence = 1.0 if len(rows) == 1 and (hours is None or hours <= 36) else 0.9
            status = "AUTO_VERIFIED" if confidence >= 0.98 else "CANDIDATE"
            scored.append({
                "provider": "whoscored",
                "provider_match_id": str(row.whoscored_match_id),
                "provider_match_name": f"{row.home_team_name} vs {row.away_team_name}",
                "provider_match_url": row.match_url,
                "confidence": confidence,
                "status": status,
                "source": "whoscored_matches",
                "reason": "EXACT_TEAM_IDS_AND_DATE" if status == "AUTO_VERIFIED" else "AMBIGUOUS_OR_DATE_LOOSE",
                "date_diff_hours": hours,
                "home_whoscored_team_id": str(row.home_team_id) if row.home_team_id is not None else None,
                "away_whoscored_team_id": str(row.away_team_id) if row.away_team_id is not None else None,
            })
        candidates.extend(scored)
        return sorted(candidates, key=lambda c: (-float(c.get("confidence") or 0), str(c.get("provider_match_id") or "")))

    def best_whoscored_match_candidate(self, match_id: str | int) -> dict[str, Any] | None:
        candidates = [c for c in self.find_whoscored_match_candidate(match_id) if c.get("provider_match_id")]
        if not candidates:
            return None
        candidates.sort(key=lambda c: (-float(c.get("confidence") or 0), str(c.get("provider_match_id"))))
        best = dict(candidates[0])
        same = [
            c for c in candidates
            if float(c.get("confidence") or 0) >= float(best.get("confidence") or 0) - 0.0001
        ]
        if len(same) > 1 and best.get("status") == "AUTO_VERIFIED":
            best["status"] = "CANDIDATE"
            best["reason"] = "AMBIGUOUS_MULTIPLE_BEST_CANDIDATES"
            best["confidence"] = min(float(best.get("confidence") or 0), 0.97)
        return best

    def find_fotmob_match_candidates(self, match_id: str | int) -> list[dict[str, Any]]:
        match = self.db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return []
        home_fotmob = self._team_provider_id(match.home_canonical_team_id, "fotmob")
        away_fotmob = self._team_provider_id(match.away_canonical_team_id, "fotmob")
        existing = self.db.query(MatchProviderId).filter(
            MatchProviderId.match_id == str(match_id),
            MatchProviderId.provider == "fotmob",
        ).all()
        candidates = [
            {
                "provider_match_id": row.provider_match_id,
                "provider_match_name": row.provider_match_name,
                "confidence": float(row.confidence or 0),
                "status": row.status,
                "source": row.source,
                "reason": "existing_match_provider_mapping",
            }
            for row in existing
        ]
        if home_fotmob and away_fotmob:
            discovered = self.discover_fotmob_match_candidates(match, home_fotmob, away_fotmob)
            scored = [
                self.score_fotmob_match_candidate(match, candidate, home_fotmob, away_fotmob)
                for candidate in discovered
            ]
            # Fallback team-ID (Playwright team-fixtures): suggest by-NAMA sering
            # miss (tim wanita membayangi "Hammarby", nama non-Inggris "Brommapojkarna"
            # 0-hasil). Bila tak ada AUTO_VERIFIED, cari deterministik via fixtures
            # tim (kita punya fotmob team-ID) — cocokkan opponent-id + tanggal.
            if not any(c.get("status") == "AUTO_VERIFIED" for c in scored):
                tf = self.discover_fotmob_match_via_team_fixtures(match, home_fotmob, away_fotmob)
                scored.extend(
                    self.score_fotmob_match_candidate(match, candidate, home_fotmob, away_fotmob)
                    for candidate in tf
                )
            candidates.extend(sorted(
                scored,
                key=lambda c: (-float(c.get("confidence") or 0), str(c.get("provider_match_id") or "")),
            ))
        return candidates

    def discover_fotmob_match_via_team_fixtures(
        self,
        match: Match,
        home_fotmob_team_id: str | int,
        away_fotmob_team_id: str | int,
    ) -> list[dict[str, Any]]:
        """Fallback discovery by team-ID: ambil fixtures tim (Playwright __NEXT_DATA__)
        lalu cocokkan pertandingan dua tim ini + tanggal → fotmob_match_id deterministik.

        Dipakai saat suggest by-nama gagal (searchapi/suggest tak surface match pria).
        """
        from backend.scraper.fotmob_match import fetch_team_fixtures

        home_id, away_id = str(home_fotmob_team_id), str(away_fotmob_team_id)
        fixtures = fetch_team_fixtures(home_id) or fetch_team_fixtures(away_id)
        if not fixtures:
            return []
        want_ids = {home_id, away_id}
        out: list[dict[str, Any]] = []
        for f in fixtures:
            if {f.get("home_id"), f.get("away_id")} != want_ids:
                continue  # bukan pertandingan dua tim ini
            dinfo = _date_distance(match.match_date, f.get("utc"))
            if dinfo["hours"] is None or dinfo["hours"] > 168:
                continue  # tanggal terlalu jauh (fixture lain / musim beda)
            out.append({
                "provider": "fotmob",
                "provider_match_id": f.get("id"),
                "provider_match_name": f"{f.get('home_name')} v {f.get('away_name')}",
                "match_date": f.get("utc"),
                "league_id": f.get("league_id"),
                "league": f.get("tournament"),
                "home_fotmob_team_id": f.get("home_id"),
                "away_fotmob_team_id": f.get("away_id"),
                "home_name": f.get("home_name"),
                "away_name": f.get("away_name"),
                "home_score": None,
                "away_score": None,
                "status_id": None,
                "source": "fotmob_team_fixtures",
                "search_team_ids": {"home": home_id, "away": away_id},
            })
        return out

    def discover_fotmob_match_candidates(
        self,
        match: Match,
        home_fotmob_team_id: str | int,
        away_fotmob_team_id: str | int,
    ) -> list[dict[str, Any]]:
        """Find FotMob match candidates using the public search suggest endpoint."""
        seen: set[str] = set()
        candidates: list[dict[str, Any]] = []
        for term in search_terms(match.home_team, match.away_team):
            try:
                response = requests.get(
                    FOTMOB_SUGGEST_URL,
                    params={"term": term, "lang": "en"},
                    headers=FOTMOB_HEADERS,
                    timeout=15,
                )
            except Exception:
                continue
            if response.status_code != 200:
                continue
            try:
                payload = response.json()
            except ValueError:
                continue
            for group in payload.get("matchSuggest") or []:
                for option in group.get("options") or []:
                    raw = option.get("payload") or {}
                    provider_match_id = raw.get("id")
                    if provider_match_id in (None, ""):
                        continue
                    provider_match_id = str(provider_match_id)
                    if provider_match_id in seen:
                        continue
                    seen.add(provider_match_id)
                    candidates.append({
                        "provider": "fotmob",
                        "provider_match_id": provider_match_id,
                        "provider_match_name": option.get("text") or _match_name(raw),
                        "match_date": raw.get("matchDate"),
                        "league_id": raw.get("leagueId"),
                        "league": raw.get("leagueName"),
                        "home_fotmob_team_id": _str_or_none(raw.get("homeTeamId")),
                        "away_fotmob_team_id": _str_or_none(raw.get("awayTeamId")),
                        "home_name": raw.get("homeName"),
                        "away_name": raw.get("awayName"),
                        "home_score": raw.get("homeScore"),
                        "away_score": raw.get("awayScore"),
                        "status_id": raw.get("statusId"),
                        "source": "fotmob_search",
                        "search_team_ids": {
                            "home": str(home_fotmob_team_id),
                            "away": str(away_fotmob_team_id),
                        },
                    })
        return candidates

    def score_fotmob_match_candidate(
        self,
        espn_match: Match,
        candidate: dict[str, Any],
        home_fotmob_team_id: str | int | None,
        away_fotmob_team_id: str | int | None,
    ) -> dict[str, Any]:
        home_id = str(home_fotmob_team_id) if home_fotmob_team_id is not None else None
        away_id = str(away_fotmob_team_id) if away_fotmob_team_id is not None else None
        cand_home_id = _str_or_none(candidate.get("home_fotmob_team_id") or candidate.get("homeTeamId"))
        cand_away_id = _str_or_none(candidate.get("away_fotmob_team_id") or candidate.get("awayTeamId"))
        exact_team_ids = bool(home_id and away_id and cand_home_id == home_id and cand_away_id == away_id)
        reversed_team_ids = bool(home_id and away_id and cand_home_id == away_id and cand_away_id == home_id)

        home_name_score = team_fuzzy(espn_match.home_team, candidate.get("home_name") or "")
        away_name_score = team_fuzzy(espn_match.away_team, candidate.get("away_name") or "")
        reversed_name_score = (
            team_fuzzy(espn_match.home_team, candidate.get("away_name") or "")
            + team_fuzzy(espn_match.away_team, candidate.get("home_name") or "")
        ) / 2
        name_score = (home_name_score + away_name_score) / 2

        date_info = _date_distance(espn_match.match_date, candidate.get("match_date"))
        date_close = date_info["hours"] is not None and date_info["hours"] <= 36
        date_loose = date_info["hours"] is not None and date_info["hours"] <= 168
        league_compatible = _league_compatible(espn_match.league, candidate.get("league"))

        status = "CANDIDATE"
        reason = "AMBIGUOUS_OR_FUZZY"
        confidence = 0.0

        if reversed_team_ids:
            confidence = 0.95 if date_close else 0.85
            reason = "HOME_AWAY_REVERSED_NEEDS_REVIEW"
        elif exact_team_ids and date_close:
            confidence = 1.0 if league_compatible else 0.99
            status = "AUTO_VERIFIED"
            reason = "EXACT_TEAM_IDS_AND_DATE"
        elif exact_team_ids and date_loose:
            confidence = 0.9
            reason = "TEAM_IDS_EXACT_DATE_LOOSE"
        elif exact_team_ids:
            confidence = 0.55
            status = "REJECTED"
            reason = "TEAM_IDS_EXACT_DATE_TOO_FAR"
        elif name_score >= 0.94 and date_close:
            confidence = 0.92
            reason = "FUZZY_NAME_DATE_MATCH_NEEDS_REVIEW"
        elif reversed_name_score >= 0.94 and date_close:
            confidence = 0.85
            reason = "HOME_AWAY_REVERSED_NEEDS_REVIEW"
        else:
            confidence = max(0.1, min(0.7, name_score))
            status = "REJECTED"
            reason = "TEAM_MISMATCH_OR_DATE_TOO_FAR"

        scored = dict(candidate)
        scored.update({
            "confidence": round(confidence, 4),
            "status": status,
            "reason": reason,
            "date_diff_hours": date_info["hours"],
            "date_diff_days": date_info["days"],
            "league_compatible": league_compatible,
            "home_team_exact": bool(cand_home_id and home_id and cand_home_id == home_id),
            "away_team_exact": bool(cand_away_id and away_id and cand_away_id == away_id),
            "home_away_reversed": reversed_team_ids,
            "name_score": round(name_score, 4),
            "source": candidate.get("source") or "fotmob_search",
        })
        return scored

    def best_fotmob_match_candidate(self, match_id: str | int) -> dict[str, Any] | None:
        candidates = [
            c for c in self.find_fotmob_match_candidates(match_id)
            if c.get("provider_match_id")
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda c: (-float(c.get("confidence") or 0), str(c.get("provider_match_id"))))
        best = dict(candidates[0])
        same_best = [
            c for c in candidates
            if float(c.get("confidence") or 0) >= float(best.get("confidence") or 0) - 0.0001
        ]
        if len(same_best) > 1 and best.get("status") == "AUTO_VERIFIED":
            best["status"] = "CANDIDATE"
            best["reason"] = "AMBIGUOUS_MULTIPLE_BEST_CANDIDATES"
            best["confidence"] = min(float(best.get("confidence") or 0), 0.97)
        return best

    def prepare_fotmob_match_dependencies(self, match_id: str | int) -> dict[str, Any]:
        match = self.db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return {"match_id": int(match_id), "status": "MATCH_NOT_FOUND"}

        missing: list[str] = []

        def _side(side: str) -> dict[str, Any]:
            canonical_id = getattr(match, f"{side}_canonical_team_id")
            payload: dict[str, Any] = {"canonical_team_id": canonical_id}
            if not canonical_id:
                missing.append(f"{side}.canonical_team_id")
                payload["fotmob_team_id"] = None
                return payload
            fotmob_team_id = self._team_provider_id(canonical_id, "fotmob")
            payload["fotmob_team_id"] = fotmob_team_id
            if not fotmob_team_id:
                missing.append(f"{side}.fotmob_team_id")
            return payload

        result = {
            "match_id": int(match_id),
            "status": "READY",
            "home": _side("home"),
            "away": _side("away"),
        }
        if missing:
            result["status"] = "TEAM_MAPPING_REQUIRED"
            result["missing"] = missing
        return result

    def _can_replace_mapping(
        self,
        row: MatchProviderId,
        *,
        incoming_confidence: float,
        incoming_status: str,
        force: bool,
        allow_manual_overwrite: bool,
    ) -> bool:
        if row.status == "MANUAL_APPROVED" and not allow_manual_overwrite:
            return False
        if row.status in VERIFIED_STATUSES and incoming_status not in VERIFIED_STATUSES:
            return False
        if not force and row.status in VERIFIED_STATUSES:
            return False
        return incoming_confidence >= float(row.confidence or 0)

    def _can_update_mapping(
        self,
        row: MatchProviderId,
        *,
        incoming_confidence: float,
        incoming_status: str,
        force: bool,
        allow_manual_overwrite: bool,
    ) -> bool:
        if row.status == "MANUAL_APPROVED" and not allow_manual_overwrite:
            return False
        if row.status in VERIFIED_STATUSES and incoming_status not in VERIFIED_STATUSES:
            return False
        if not force and row.status in VERIFIED_STATUSES and incoming_confidence < float(row.confidence or 0):
            return False
        return incoming_confidence >= float(row.confidence or 0) or force

    def _team_provider_id(self, canonical_team_id: int | None, provider: str) -> str | None:
        if not canonical_team_id:
            return None
        row = self.db.query(TeamProviderId).filter(
            TeamProviderId.canonical_team_id == int(canonical_team_id),
            TeamProviderId.provider == provider,
            TeamProviderId.status.in_(VERIFIED_STATUSES),
        ).first()
        return row.provider_team_id if row else None


def _str_or_none(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _parse_fotmob_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _date_distance(espn_date: datetime | None, candidate_date: Any) -> dict[str, float | None]:
    cand = _parse_fotmob_datetime(candidate_date)
    if not espn_date or not cand:
        return {"hours": None, "days": None}
    espn = espn_date.replace(tzinfo=None)
    offsets = (timedelta(hours=0), timedelta(hours=7), timedelta(hours=-7))
    hours = min(abs((cand + offset - espn).total_seconds()) / 3600 for offset in offsets)
    return {"hours": round(hours, 2), "days": round(hours / 24, 2)}


def _league_compatible(left: str | None, right: str | None) -> bool:
    left_norm = _league_tokens(left)
    right_norm = _league_tokens(right)
    if not left_norm or not right_norm:
        return False
    if left_norm & right_norm:
        return True
    return SequenceMatcher(None, " ".join(sorted(left_norm)), " ".join(sorted(right_norm))).ratio() >= 0.72


def _league_tokens(value: str | None) -> set[str]:
    text = (value or "").casefold()
    replacements = {
        "wc": "world cup",
        "qualifiers": "qualification",
        "qualifier": "qualification",
        "intl": "international",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return {token for token in "".join(ch if ch.isalnum() else " " for ch in text).split() if len(token) > 2}


def _match_name(raw: dict[str, Any]) -> str | None:
    home = raw.get("homeName")
    away = raw.get("awayName")
    if home and away:
        return f"{home} - {away}"
    return None
