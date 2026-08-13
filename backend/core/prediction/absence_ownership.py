"""Canonical identity and single-owner policy for player absences.

An absence is information, not an adjustment.  This module assigns every
absence event to exactly one lambda owner before either the legacy heuristic or
the player module is allowed to apply it.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import unicodedata
from typing import Iterable


LEGACY_OWNER = "LEGACY"
PLAYER_MODULE_OWNER = "PLAYER_MODULE"
NO_OWNER = "NONE"

LEGACY_TEAM_HARD_CAP = 0.18
PLAYER_MODULE_HARD_CAP = 0.05


def normalize_person_name(value: object) -> str:
    """Return a conservative provider-neutral name key."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _identity_value(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _source(entry: dict, default_source: str) -> str:
    return str(entry.get("source") or default_source or "unknown")


def _player_id(entry: dict) -> str | None:
    return _identity_value(
        entry.get("player_id")
        or entry.get("fotmob_player_id")
        or entry.get("canonical_player_id")
    )


def _richness(entry: dict) -> tuple[int, int, str]:
    useful = sum(
        entry.get(key) not in (None, "", 0)
        for key in ("appearances", "rating", "goals", "position", "reason")
    )
    return (1 if _player_id(entry) else 0, useful, _source(entry, "unknown"))


def _event_hash(match_id: object, team_id: object, stable_player_key: str) -> str:
    material = f"absence_event_v1|{match_id}|{team_id}|{stable_player_key}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def canonicalize_absence_events(
    entries: Iterable[dict] | None,
    *,
    match_id: object,
    team_id: object,
    default_source: str,
) -> list[dict]:
    """Merge duplicate provider rows and attach a match/team scoped identity.

    ID is preferred.  A normalized name is only the fallback, but is also used
    as an alias to merge a name-only row with an ID-bearing row (or two provider
    IDs for the same named player) inside this prediction context.
    """
    raw = [dict(item) for item in (entries or []) if isinstance(item, dict)]
    if not raw:
        return []

    # Small lists (normally <15) make an explicit union pass clearer and safer
    # than a provider-specific lookup graph.
    groups: list[list[dict]] = []
    for item in raw:
        pid = _player_id(item)
        name_key = normalize_person_name(item.get("name") or item.get("player_name"))
        matched: list[int] = []
        for index, group in enumerate(groups):
            group_ids = {_player_id(member) for member in group} - {None}
            group_names = {
                normalize_person_name(member.get("name") or member.get("player_name"))
                for member in group
            } - {""}
            if (pid and pid in group_ids) or (name_key and name_key in group_names):
                matched.append(index)
        if not matched:
            groups.append([item])
            continue
        primary = matched[0]
        groups[primary].append(item)
        for index in reversed(matched[1:]):
            groups[primary].extend(groups.pop(index))

    canonical: list[dict] = []
    for group in groups:
        ordered = sorted(group, key=_richness, reverse=True)
        merged = dict(ordered[0])
        for other in ordered[1:]:
            for key, value in other.items():
                if merged.get(key) in (None, "", 0) and value not in (None, ""):
                    merged[key] = value

        pid = next((_player_id(item) for item in ordered if _player_id(item)), None)
        name = next(
            (item.get("name") or item.get("player_name") for item in ordered
             if item.get("name") or item.get("player_name")),
            "unknown",
        )
        name_key = normalize_person_name(name)
        stable_key = f"player_id:{pid}" if pid else f"name:{name_key}"
        sources = sorted({_source(item, default_source) for item in ordered})

        merged.update({
            "name": name,
            "player_id": pid,
            "absence_id": _event_hash(match_id, team_id, stable_key),
            "absence_identity_version": "absence_event_v1",
            "source": sources[0] if len(sources) == 1 else "multiple",
            "sources": sources,
            "source_duplicates_merged": max(0, len(group) - 1),
            "name_fallback_used": pid is None,
        })
        canonical.append(merged)
    return canonical


@dataclass(frozen=True)
class LegacyAbsenceEffect:
    own_factor_delta: float
    opponent_factor_delta: float
    importance: float
    attacker_proxy: bool


def legacy_absence_effect(event: dict) -> LegacyAbsenceEffect | None:
    """Return the existing legacy heuristic effect for one eligible event."""
    if not event.get("appearances") and not event.get("rating"):
        return None
    try:
        appearances = float(event.get("appearances") or 0)
        goals = float(event.get("goals") or 0)
        rating = float(event.get("rating") or 6.5)
    except (TypeError, ValueError):
        return None

    importance = round(
        0.45 * min(1.0, appearances / 25)
        + 0.35 * min(1.0, goals / 12)
        + 0.20 * max(0.0, (rating - 6.0) / 2.5),
        3,
    )
    if importance < 0.05:
        return None
    base = min(0.08, importance * 0.12)
    attacker = goals / (appearances or 1.0) >= 0.3
    if attacker:
        own, opponent = -base * 0.80, base * 0.20
    else:
        own, opponent = -base * 0.35, base * 0.65
    return LegacyAbsenceEffect(own, opponent, importance, attacker)


def assign_absence_ownership(
    events: Iterable[dict],
    *,
    player_module_report: dict | None,
    player_module_missing_effect_enabled: bool,
) -> list[dict]:
    """Assign exactly one lambda owner to each canonical event."""
    report = player_module_report or {}
    status = str(report.get("status") or "UNAVAILABLE")
    contributors = report.get("missing_contributors") or []
    recognized_ids = {
        str(item.get("absence_id")) for item in contributors if item.get("absence_id")
    }
    recognized_player_ids = {
        str(item.get("player_id")) for item in contributors if item.get("player_id")
    }
    recognized_names = {
        normalize_person_name(item.get("name")) for item in contributors if item.get("name")
    }
    contributor_by_absence = {
        str(item.get("absence_id")): item for item in contributors if item.get("absence_id")
    }

    owned: list[dict] = []
    for raw in events:
        event = dict(raw)
        absence_id = str(event.get("absence_id") or "")
        pid = _player_id(event)
        name_key = normalize_person_name(event.get("name"))
        player_recognized = bool(
            (absence_id and absence_id in recognized_ids)
            or (pid and pid in recognized_player_ids)
            or (name_key and name_key in recognized_names)
        )
        legacy_recognized = legacy_absence_effect(event) is not None
        player_owns = (
            player_recognized
            and status == "ACTIVE"
            and player_module_missing_effect_enabled
        )
        if player_owns:
            owner = PLAYER_MODULE_OWNER
            reason = "ACTIVE_PLAYER_MODULE_RECOGNIZED_EVENT"
        elif legacy_recognized:
            owner = LEGACY_OWNER
            reason = (
                f"LEGACY_FALLBACK_PLAYER_MODULE_{status}"
                if player_recognized else "LEGACY_ONLY_RECOGNIZED_EVENT"
            )
        else:
            owner = NO_OWNER
            reason = (
                f"NO_LAMBDA_EFFECT_PLAYER_MODULE_{status}"
                if player_recognized else "NO_RECOGNIZED_LAMBDA_INPUT"
            )
        event.update({
            "recognized_by_legacy": legacy_recognized,
            "recognized_by_player_module": player_recognized,
            "player_module_status": status,
            "lambda_owner": owner,
            "ownership_reason": reason,
            "skipped_duplicate": bool(player_owns and legacy_recognized),
            "applied_effect": None,
        })
        if absence_id in contributor_by_absence:
            event["player_module_component"] = dict(contributor_by_absence[absence_id])
        owned.append(event)
    return owned


def assert_owner_policy_cap(owner: str, multiplier: float, *, configured_cap: float) -> None:
    """Fail loudly if an owner path exceeds its declared multiplier contract."""
    hard_cap = PLAYER_MODULE_HARD_CAP if owner == PLAYER_MODULE_OWNER else LEGACY_TEAM_HARD_CAP
    allowed = min(abs(float(configured_cap)), hard_cap)
    if abs(float(multiplier) - 1.0) > allowed + 1e-9:
        raise ValueError(
            f"ABSENCE_OWNER_CAP_EXCEEDED owner={owner} multiplier={multiplier} cap={allowed}"
        )
