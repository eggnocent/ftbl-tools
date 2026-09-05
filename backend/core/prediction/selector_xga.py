"""Pure selector xGA resolution shared by live selection and immutable replay."""
import math


def _resolve_xga(stats: dict, venue_key: str, match_league: str | None = None) -> tuple[float, str]:
    if float(stats.get("xg_estimate_confidence_haircut") or 0.0) > 0:
        # A calibrated prior-season estimate is valid for λ, but must not
        # silently pass the native-xGA BTTS gate as an event/provider model.
        #
        # This short-circuit is only sound because the field is written by
        # `applied_confidence_haircut`, which zeroes it once the prior
        # carries no weight.  Without that gate this branch fires on mature
        # seasons too and mislabels REAL current-season venue xGA as an
        # estimate (log 23904, Eliteserien: 0.72/1.21 tagged
        # `estimated_non_goal` → `[PySelect] xGA nulled` → O/U prior ×0.70).
        value = stats.get(venue_key) or stats.get("xga_per_match")
        try:
            return float(value), "estimated_non_goal"
        except (TypeError, ValueError):
            return 0.0, "estimated_non_goal"
    ws      = stats.get("ws_xga_per_match")
    ws_apps = stats.get("ws_xg_apps") or 0
    ws_comp = stats.get("ws_xg_competition")
    if (
        ws is not None
        and ws_apps >= 2
        and (not match_league or ws_comp == match_league)
    ):
        return float(ws), "ws"

    # Tag "proxy" DULU terlalu kasar: ia menyatukan xGA venue riil (agregat
    # MatchStatistics Sofascore) dengan proxy gol-kebobolan ala nt_service.
    # Gate xGA di market_service memakai tag ini untuk memutuskan apakah
    # whitelist nama liga boleh dilewati, jadi kekasaran itu men-null xGA RIIL
    # di 13 liga (audit 2026-07-29: Liga Profesional, J1 League, Allsvenskan,
    # Liga BetPlay, dst — nol tim yang xga_per_match-nya sama dengan gol
    # kebobolan). Kini dibedakan tiga tingkat.
    def _num(key):
        value = stats.get(key)
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if value == value else None       # NaN guard

    # (1) xGA venue = agregasi MatchStatistics.home_xg → xG model per laga,
    #     riil by construction (lintas-tier: dipakai liga Tier B & C juga).
    venue = _num(venue_key)
    if venue is not None and venue > 0:
        return venue, "xg_model"

    # (2) xGA musim (Understat/TSDL) — RIIL kecuali persis sama dengan
    #     avg_goals_against, yang berarti baris itu memang menyimpan gol
    #     kebobolan sebagai pengganti xGA (nt_service menulis begitu:
    #     215/215 baris season='NT' identik).
    season = _num("xga_per_match")
    if season is not None and season > 0:
        avg_ga = _num("avg_goals_against")
        is_goal_proxy = avg_ga is not None and abs(season - avg_ga) < 0.005
        return season, ("proxy" if is_goal_proxy else "xg_model")

    return 0.0, "proxy"


def _xga_ownership(stats: dict, value: float, source: str) -> dict:
    """Freeze xGA lineage before market-specific selection.

    The direct opponent-xGA adjustment is marked by prediction_service.
    A downstream consumer must not infer ownership merely from an xGA
    value being present: unavailable provenance remains explicitly unknown.
    """
    upstream = stats.get("_xga_upstream_lambda") or {}
    upstream_value = upstream.get("xga_upstream_value")
    try:
        same_signal = bool(
            upstream.get("xga_consumed_upstream_lambda")
            and source == "xg_model"
            and value > 0
            and upstream_value is not None
            and math.isclose(float(value), float(upstream_value), rel_tol=0.0, abs_tol=1e-9)
        )
    except (TypeError, ValueError):
        same_signal = False
    return {
        "xga_signal_available": bool(value > 0),
        "xga_signal_pit_valid": upstream.get("xga_signal_pit_valid"),
        "xga_consumed_upstream_lambda": bool(upstream.get("xga_consumed_upstream_lambda")),
        "xga_upstream_source": upstream.get("xga_upstream_source"),
        "xga_upstream_value": upstream_value,
        "xga_upstream_transform": upstream.get("xga_upstream_transform"),
        "xga_affects_lambda": upstream.get("xga_affects_lambda"),
        "xga_owner_reason": upstream.get("xga_owner_reason", "UPSTREAM_LINEAGE_UNAVAILABLE"),
        "xga_downstream_source": source,
        "xga_downstream_value": value if value > 0 else None,
        # ``ws`` can be a separately sourced xGA estimate.  It is not
        # asserted equivalent merely because both values are called xGA;
        # only an identical venue xg_model value can inherit the direct
        # lambda owner's lineage.
        "xga_same_signal_as_upstream": same_signal,
    }

