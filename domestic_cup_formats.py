"""Versioned, provider-neutral domestic-cup format registry.

The module is intentionally pure: scraper and backend adapters share the same
artifact without importing service or database code.  A lookup never guesses
outside an explicitly declared competition, season, effective date, and round.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping


ARTIFACT_PATH = Path(__file__).resolve().parent / "config" / "domestic_cup_formats_v1.json"
_TIE_FORMATS = {"SINGLE_LEG", "TWO_LEG"}
_VENUE_MODES = {"HOME", "NEUTRAL"}
_STAGE_CODES = {"GROUP_STAGE", "KNOCKOUT", "FINAL"}


@dataclass(frozen=True)
class DomesticCupFormatRule:
    competition_key: str
    season_key: str
    stage_code: str
    round_code: str
    tie_format: str
    venue_mode: str
    format_family: str
    resolution_status: str
    rule_version: str
    rule_checksum: str
    effective_from: datetime | None
    source_urls: tuple[str, ...]
    reason_codes: tuple[str, ...] = ()

    @property
    def source(self) -> str:
        """Compatibility label consumed by the v2 adapters."""
        return self.rule_version

    def to_dict(self) -> dict[str, Any]:
        return {
            "competition_key": self.competition_key,
            "season_key": self.season_key,
            "stage_code": self.stage_code,
            "round_code": self.round_code,
            "tie_format": self.tie_format,
            "venue_mode": self.venue_mode,
            "format_family": self.format_family,
            "resolution_status": self.resolution_status,
            "rule_version": self.rule_version,
            "rule_checksum": self.rule_checksum,
            "effective_from": self.effective_from.isoformat() if self.effective_from else None,
            "source_urls": list(self.source_urls),
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class DomesticCupFormatLookup:
    competition_key: str | None
    season_key: str | None
    stage_code: str | None
    round_code: str | None
    format_family: str | None
    resolution_status: str
    rule_version: str
    rule_checksum: str
    rule: DomesticCupFormatRule | None = None
    reason_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "competition_key": self.competition_key,
            "season_key": self.season_key,
            "stage_code": self.stage_code,
            "round_code": self.round_code,
            "format_family": self.format_family,
            "resolution_status": self.resolution_status,
            "rule_version": self.rule_version,
            "rule_checksum": self.rule_checksum,
            "reason_codes": list(self.reason_codes),
        }
        payload["rule"] = self.rule.to_dict() if self.rule else None
        return payload


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _parse_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _load_artifact(path: Path = ARTIFACT_PATH) -> tuple[dict[str, Any], str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema_version") != 1:
        raise ValueError("unsupported domestic-cup format artifact schema")
    version = str(payload.get("artifact_version") or "").strip()
    competitions = payload.get("competitions")
    if not version or not isinstance(competitions, dict):
        raise ValueError("invalid domestic-cup format artifact")
    for name, record in competitions.items():
        if not isinstance(record, dict) or not record.get("season_keys"):
            raise ValueError(f"invalid domestic-cup registry entry: {name}")
        if not isinstance(record.get("sources"), list) or not record["sources"]:
            raise ValueError(f"official source required for domestic-cup registry entry: {name}")
        for source in record["sources"]:
            if not all(source.get(key) for key in ("title", "url", "accessed_at")):
                raise ValueError(f"incomplete official source for domestic-cup registry entry: {name}")
    return payload, hashlib.sha256(_canonical_json(payload).encode()).hexdigest()


_ARTIFACT, DOMESTIC_CUP_FORMAT_CHECKSUM = _load_artifact()
DOMESTIC_CUP_FORMAT_VERSION = str(_ARTIFACT["artifact_version"])


def _text(value: str | None) -> str:
    text = str(value or "").casefold()
    text = text.replace("¼", " quarter ").replace("½", " semi ")
    text = re.sub(r"\b(?:1st|2nd|first|second|ida|vuelta|andata|ritorno)\s+leg\b", " ", text)
    text = re.sub(r"\b(?:first|second)\s+match\b", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def canonical_round_code(
    round_name: str | None,
    round_number: int | None = None,
) -> str | None:
    """Normalize common provider round labels without inventing a round."""
    raw_text = str(round_name or "").casefold()
    text = _text(round_name)
    if any(token in text for token in ("group", "grupo", "gruppo", "poule", "zone", "zona")):
        return "GROUP_STAGE"
    if re.search(r"\bsemi(?:final| finals?)?\b|\bsemifinal", text):
        return "SEMI_FINALS"
    if re.search(r"\bquarter(?:final| finals?)?\b|\bcuartos?\b|\bquart[io]", text):
        return "QUARTER_FINALS"
    round_of_patterns = (
        (64, (r"round of 64", r"1 32 finals?", r"32avos")),
        (32, (r"round of 32", r"1 16 finals?", r"16avos", r"32nd finals?")),
        (16, (r"round of 16", r"1 8 finals?", r"octavos", r"8avos")),
    )
    for size, patterns in round_of_patterns:
        if any(re.search(pattern, text) for pattern in patterns):
            return f"ROUND_OF_{size}"
    if re.search(r"^(?:grand |gran )?final(?:e|s)?(?: match)?(?: at .+)?$", text):
        return "FINAL"
    if any(token in text for token in ("preliminary", "preliminar", "qualifying", "qualification")):
        return "PRELIMINARY"
    leg_label = re.search(
        r"\b(?:1st|2nd|first|second)\s+(?:leg|match)\b",
        raw_text,
    )
    has_round_semantics = re.search(
        r"\b(?:round|semi|quarter|final|group|phase|fase|octavos?|cuartos?)\b",
        raw_text,
    )
    number = None if leg_label and not has_round_semantics else round_number
    if number is None:
        word_numbers = {
            "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
            "sixth": 6, "seventh": 7, "eighth": 8,
        }
        for word, parsed in word_numbers.items():
            if re.search(rf"\b{word}\s+round\b|\bround\s+{word}\b", text):
                number = parsed
                break
    if number is None:
        match = re.search(r"\bround\s*(\d+)\b|\b(\d+)(?:st|nd|rd|th)\s+round\b", text)
        if match:
            number = int(match.group(1) or match.group(2))
    return f"ROUND_{int(number)}" if number is not None else None


def canonical_stage_code(round_code: str | None) -> str | None:
    if round_code == "GROUP_STAGE":
        return "GROUP_STAGE"
    if round_code == "FINAL":
        return "FINAL"
    return "KNOCKOUT" if round_code else None


def _season_key(record: Mapping[str, Any], season: str | None) -> str | None:
    raw = str(season or "").strip()
    if not raw:
        return None
    aliases = dict(record.get("season_aliases") or {})
    return str(aliases.get(raw) or raw)


def _lookup_result(
    *,
    competition: str | None,
    season: str | None,
    stage: str | None,
    round_code: str | None,
    family: str | None,
    status: str,
    reasons: tuple[str, ...],
    rule: DomesticCupFormatRule | None = None,
) -> DomesticCupFormatLookup:
    return DomesticCupFormatLookup(
        competition_key=competition,
        season_key=season,
        stage_code=stage,
        round_code=round_code,
        format_family=family,
        resolution_status=status,
        rule_version=DOMESTIC_CUP_FORMAT_VERSION,
        rule_checksum=DOMESTIC_CUP_FORMAT_CHECKSUM,
        rule=rule,
        reason_codes=reasons,
    )


def resolve_domestic_cup_format(
    competition: str | None,
    season: str | None,
    round_name: str | None,
    round_number: int | None = None,
    *,
    observed_at: datetime | None = None,
) -> DomesticCupFormatLookup:
    """Resolve an official rule, returning an explicit fail-closed status."""
    # Import lazily to keep artifact validation independent of the competition registry.
    from domestic_competitions import canonical_competition_name

    canonical = canonical_competition_name(competition)
    record = dict(_ARTIFACT["competitions"].get(canonical) or {})
    round_code = canonical_round_code(round_name, round_number)
    inferred_stage = canonical_stage_code(round_code)
    if not record:
        return _lookup_result(
            competition=canonical, season=str(season or "") or None,
            stage=inferred_stage, round_code=round_code, family=None,
            status="UNSUPPORTED", reasons=("DOMESTIC_CUP_FORMAT_COMPETITION_UNSUPPORTED",),
        )
    family = str(record.get("format_family") or "") or None
    normalized_season = _season_key(record, season)
    if normalized_season not in {str(item) for item in record.get("season_keys", [])}:
        return _lookup_result(
            competition=canonical, season=normalized_season,
            stage=inferred_stage, round_code=round_code, family=family,
            status="UNSUPPORTED", reasons=("DOMESTIC_CUP_FORMAT_SEASON_UNSUPPORTED",),
        )
    if round_code is None:
        return _lookup_result(
            competition=canonical, season=normalized_season,
            stage=None, round_code=None, family=family,
            status="UNRESOLVED", reasons=("DOMESTIC_CUP_FORMAT_ROUND_REQUIRED",),
        )

    decision_at = (
        observed_at or datetime.now(UTC).replace(tzinfo=None)
    ).replace(tzinfo=None)
    candidates: list[tuple[datetime, Mapping[str, Any]]] = []
    for ruleset in record.get("rulesets", []):
        effective = _parse_datetime(ruleset.get("effective_from")) or datetime.min
        if effective <= decision_at:
            candidates.append((effective, ruleset))
    if not candidates:
        return _lookup_result(
            competition=canonical, season=normalized_season,
            stage=inferred_stage, round_code=round_code, family=family,
            status="UNSUPPORTED", reasons=("DOMESTIC_CUP_FORMAT_RULE_NOT_YET_EFFECTIVE",),
        )
    effective, ruleset = max(candidates, key=lambda item: item[0])
    values = dict(dict(ruleset.get("rounds") or {}).get(round_code) or {})
    if not values:
        values = dict(ruleset.get("default") or {})
    if not values:
        return _lookup_result(
            competition=canonical, season=normalized_season,
            stage=inferred_stage, round_code=round_code, family=family,
            status="UNRESOLVED", reasons=("DOMESTIC_CUP_FORMAT_ROUND_UNSUPPORTED",),
        )
    stage = str(values.get("stage_code") or inferred_stage or "")
    tie_format = str(values.get("tie_format") or "")
    venue_mode = str(values.get("venue_mode") or "")
    if stage not in _STAGE_CODES or tie_format not in _TIE_FORMATS or venue_mode not in _VENUE_MODES:
        return _lookup_result(
            competition=canonical, season=normalized_season,
            stage=inferred_stage, round_code=round_code, family=family,
            status="UNRESOLVED", reasons=("DOMESTIC_CUP_FORMAT_RULE_INVALID",),
        )
    sources = tuple(
        str(source["url"]) for source in record.get("sources", []) if source.get("url")
    )
    rule = DomesticCupFormatRule(
        competition_key=str(canonical),
        season_key=str(normalized_season),
        stage_code=stage,
        round_code=round_code,
        tie_format=tie_format,
        venue_mode=venue_mode,
        format_family=str(family or "UNKNOWN"),
        resolution_status="READY",
        rule_version=DOMESTIC_CUP_FORMAT_VERSION,
        rule_checksum=DOMESTIC_CUP_FORMAT_CHECKSUM,
        effective_from=None if effective == datetime.min else effective,
        source_urls=sources,
    )
    return _lookup_result(
        competition=canonical, season=normalized_season,
        stage=stage, round_code=round_code, family=family,
        status="READY", reasons=(), rule=rule,
    )


def registry_health() -> dict[str, Any]:
    coverage = dict(_ARTIFACT.get("coverage") or {})
    active = list(coverage.get("active_local_data") or [])
    inactive = list(coverage.get("no_local_data") or [])
    return {
        "artifact_version": DOMESTIC_CUP_FORMAT_VERSION,
        "artifact_checksum": DOMESTIC_CUP_FORMAT_CHECKSUM,
        "active_local_data": active,
        "active_local_data_count": len(active),
        "no_local_data": inactive,
        "no_local_data_count": len(inactive),
        "registered_competitions": sorted(_ARTIFACT["competitions"]),
    }


__all__ = (
    "ARTIFACT_PATH",
    "DOMESTIC_CUP_FORMAT_CHECKSUM",
    "DOMESTIC_CUP_FORMAT_VERSION",
    "DomesticCupFormatLookup",
    "DomesticCupFormatRule",
    "canonical_round_code",
    "canonical_stage_code",
    "registry_health",
    "resolve_domestic_cup_format",
)
