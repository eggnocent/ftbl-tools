"""
Model Scope Router — Phase 34 / Phase 34.5.

Resolves which model family and scope applies to a given match based on
the competition name. This is the single source of truth for routing
decisions: league logic stays on league matches, NT V1 stays on NT matches.

Rules (in order):
  1. Competition null/empty              → UNKNOWN_SCOPE_BLOCKED
  2. Competition in _NT_COMPETITIONS     → national_team  (national_team_v1)
  3. Competition in _CONTINENTAL_CLUB    → continental_club (continental_club_legacy)
  4. Competition in _DOMESTIC_CUP        → domestic_cup   (domestic_league_legacy)
  5. Competition in _DOMESTIC_LEAGUES    → domestic_league (domestic_league_legacy)
  6. Otherwise (ALLOW_UNKNOWN=False)     → UNKNOWN_SCOPE_BLOCKED (no silent fallback)
     Otherwise (ALLOW_UNKNOWN=True)      → domestic_league (DOMESTIC_LEAGUE_FALLBACK_UNKNOWN_COMPETITION)

Phase 34.5 changes:
  - ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK = False by default.
    Unknown competitions are blocked, not silently routed to domestic_league.
  - continental_club now uses continental_club_legacy (not domestic_league_legacy)
    for correct provenance, even though implementation is reused.

Guardrails:
  - NT guard (cross-confed bias, FIFA ranking, DC-NT) only valid for national_team scope.
  - League season aggregate only valid for domestic_league scope.
  - This router NEVER writes Predictions, NEVER calls LLM, NEVER fits calibration.
"""
from __future__ import annotations

# ── Competition classification sets ───────────────────────────────────────────
# `_DOMESTIC_CUP` DITURUNKAN dari registri ingest `espn.CUP_LEAGUES`, tak lagi
# diketik ulang: daftar manualnya berisi 7 cup sementara registri sudah mengenal
# 50, sehingga 35 cup (Copa do Brasil, Copa Colombia, King's Cup, Scottish Cup, …)
# jatuh ke `UNKNOWN_SCOPE_BLOCKED` dan tak terjangkau audit sama sekali.
#
# Larangan lama "jangan impor dari prediction_service" TETAP dihormati — yang
# diimpor adalah `scraper.espn`, modul DAUN yang tak mengimpor apa pun dari
# `backend.*` (terverifikasi), jadi tak ada siklus maupun ketergantungan ke
# service layer.
from backend.scraper.espn import CUP_LEAGUES as _REGISTERED_CUPS

_NT_COMPETITIONS: frozenset[str] = frozenset({
    "FIFA World Cup",
    "UEFA WC Qualifiers",
    "CONMEBOL WC Qualifiers",
    "CONCACAF WC Qualifiers",
    "AFC WC Qualifiers",
    "CAF WC Qualifiers",
    "UEFA Nations League",
    "CONCACAF Nations League",
    "FIFA Friendlies",
    "Copa America",
    "EURO",
    "Africa Cup of Nations",
    "AFC Asian Cup",
})

_CONTINENTAL_CLUB: frozenset[str] = frozenset({
    "Champions League",
    "Europa League",
    "Conference League",
    "CONMEBOL Libertadores",
    "CONMEBOL Sudamericana",
    "AFC Champions League Elite",
    "Concacaf Champions Cup",
    "Concacaf League",
})

# Cup terdaftar MINUS yang sudah diklasifikasi kontinental — urutan cabang di
# `resolve_model_scope_by_competition` memeriksa kontinental lebih dulu, jadi
# pengurangan ini menjaga klasifikasi lama tetap utuh sekaligus menutup 35 cup
# domestik yang dulu ter-blokir.
_DOMESTIC_CUP: frozenset[str] = frozenset(_REGISTERED_CUPS) - _CONTINENTAL_CLUB

# Known domestic leagues — everything else that is not NT/continental/cup also
# falls through to domestic_league, but listing the main ones here allows the
# audit tool to verify routing without relying on a catch-all.
_DOMESTIC_LEAGUES: frozenset[str] = frozenset({
    "Premier League",
    "La Liga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    "Championship",
    "League One",
    "League Two",
    "La Liga 2",
    "Serie B",
    "2. Bundesliga",
    "Ligue 2",
    "Eredivisie",
    "Primeira Liga",
    "Belgian Pro League",
    "Süper Lig",
    "Saudi Pro League",
    "MLS",
    "Brasileirão Série A",
    "Brasileirão Série B",
    "J1 League",
    "K League 1",
    "Liga 1",
    "Liga 2",
    "Liga MX",
})

# ── Scope → model family mapping ──────────────────────────────────────────────

_SCOPE_TO_MODEL_FAMILY: dict[str, str] = {
    "national_team":    "national_team_v1",
    "continental_club": "continental_club_legacy",  # Phase 34.5: correct provenance
    "domestic_cup":     "domestic_league_legacy",
    "domestic_league":  "domestic_league_legacy",
}

# ── Unknown competition routing policy ────────────────────────────────────────
# Default False: unknown competitions → UNKNOWN_SCOPE_BLOCKED (no silent fallback).
# Set True only for explicit legacy migration paths where unrecognised competitions
# must continue to be served by the domestic league model without blocking.
ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK: bool = False

# ── NT-only features: guard names used by downstream tools ────────────────────

NT_ONLY_GUARDS: frozenset[str] = frozenset({
    "cross_confed_bias_guard",
    "fifa_ranking_allowed",
    "dc_nt_opponent_adjustment",
    "neutral_venue_blend",
    "confederation_mapping",
})

# ── League-only features: guard names ─────────────────────────────────────────

LEAGUE_ONLY_GUARDS: frozenset[str] = frozenset({
    "home_away_season_aggregate",
    "league_table_position",
    "league_ppda_stat",
    "league_standing_form",
    "domestic_venue_split",
})


# ── Main router ───────────────────────────────────────────────────────────────

def resolve_model_scope(match) -> dict:
    """
    Resolve model scope for a match object (or dict-like with .league / ['league']).

    Returns a provenance dict — never raises. Unknown scope → UNKNOWN_SCOPE_BLOCKED.
    No DB writes, no LLM, no calibration.
    """
    competition = _get_competition(match)
    return _classify(competition, match_id=_get_match_id(match))


def resolve_model_scope_by_competition(competition: str, match_id: int | None = None) -> dict:
    """Resolve scope from a raw competition string. Useful for tests and audit tools."""
    return _classify(competition, match_id=match_id)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _get_competition(match) -> str | None:
    if match is None:
        return None
    if isinstance(match, dict):
        return match.get("league") or match.get("competition")
    return getattr(match, "league", None) or getattr(match, "competition", None)


def _get_match_id(match) -> int | None:
    if match is None:
        return None
    if isinstance(match, dict):
        return match.get("id") or match.get("match_id")
    return getattr(match, "id", None) or getattr(match, "match_id", None)


def _classify(competition: str | None, match_id: int | None) -> dict:
    if not competition:
        return _blocked(match_id, competition, "NO_COMPETITION_NAME")

    if competition in _NT_COMPETITIONS:
        scope = "national_team"
        reason = "NT_COMPETITION_MATCHED"
    elif competition in _CONTINENTAL_CLUB:
        scope = "continental_club"
        reason = "CONTINENTAL_CLUB_COMPETITION_MATCHED"
    elif competition in _DOMESTIC_CUP:
        scope = "domestic_cup"
        reason = "DOMESTIC_CUP_COMPETITION_MATCHED"
    elif competition in _DOMESTIC_LEAGUES:
        scope = "domestic_league"
        reason = "DOMESTIC_LEAGUE_MATCHED"
    else:
        if ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK:
            # Explicit opt-in legacy path only — must not be the default.
            scope = "domestic_league"
            reason = "DOMESTIC_LEAGUE_FALLBACK_UNKNOWN_COMPETITION"
        else:
            # Default: block unknown competitions. No silent fallback to domestic_league.
            # NT logic must NEVER be applied to unknown competitions, and domestic_league
            # logic must not silently absorb competitions that might be NT/continental.
            return _blocked(match_id, competition, "UNKNOWN_SCOPE_BLOCKED")

    model_family = _SCOPE_TO_MODEL_FAMILY[scope]
    production_allowed = False  # Phase 34: no scope produces production_allowed=True here

    return {
        "match_id": match_id,
        "competition": competition,
        "model_scope": scope,
        "model_family": model_family,
        "reason": reason,
        "production_allowed": production_allowed,
        "nt_guards_applicable": scope == "national_team",
        "league_guards_applicable": scope in ("domestic_league", "domestic_cup", "continental_club"),
        "llm_guardrail": {"uses_llm": False, "status": "OK_NO_LLM"},
    }


def _blocked(match_id: int | None, competition: str | None, reason: str) -> dict:
    return {
        "match_id": match_id,
        "competition": competition,
        "model_scope": "UNKNOWN_SCOPE_BLOCKED",
        "model_family": None,
        "reason": reason,
        "production_allowed": False,
        "nt_guards_applicable": False,
        "league_guards_applicable": False,
        "llm_guardrail": {"uses_llm": False, "status": "OK_NO_LLM"},
    }


def assert_scope_is_nt(scope_result: dict, tool_name: str) -> None:
    """
    Hard guard for NT-only tools. Call at the start of any tool that should only
    run on national_team matches. Raises ValueError with NT_GUARD_NOT_ALLOWED_FOR_LEAGUE
    if scope is not national_team.
    """
    if scope_result.get("model_scope") != "national_team":
        raise ValueError(
            f"NT_GUARD_NOT_ALLOWED_FOR_LEAGUE: tool '{tool_name}' is NT-only but "
            f"received scope='{scope_result.get('model_scope')}' "
            f"(competition='{scope_result.get('competition')}'). "
            "Apply NT logic only to national_team competitions."
        )


def assert_scope_is_league(scope_result: dict, tool_name: str) -> None:
    """
    Hard guard for league-only logic. Raises ValueError with
    LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE if scope is national_team.
    """
    if scope_result.get("model_scope") == "national_team":
        raise ValueError(
            f"LEAGUE_SEASON_AGG_NOT_ALLOWED_FOR_NT_UNLESS_PIT_SAFE: tool '{tool_name}' "
            "uses league-only logic (home/away season aggregate, league table) that is "
            "not PIT-safe for national_team scope. Use dc_nt_opponent_adjustment instead."
        )
