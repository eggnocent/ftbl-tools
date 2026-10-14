"""Quality of the match-level xG evidence actually used by a lambda input.

Age is measured at the aggregation cutoff, not at replay wall-clock time.
Staleness blocks recommendations only when newer scored fixtures demonstrate
missing xG coverage; a competition break alone is an advisory. These are data
readiness thresholds, not fitted probability adjustments.
"""
from __future__ import annotations

from backend.core.prediction.offensive_efficiency import OFFEFF_MIN_XG_COVERAGE_RATIO

XG_STALE_DAYS = 30
XG_STALE_MISSING_MATCHES = 3


def assess_xg_evidence(stats: dict, side: str, *, minimum_matches: int) -> dict:
    venue_key = f"xg_{side}_pm"
    rate_key = venue_key if stats.get(venue_key) is not None else "xg_per_match"
    prefix = f"_current_{side}" if rate_key == venue_key else "_current"
    # Older providers may expose only overall coverage. Do not invent a venue
    # sample count, but still evaluate the overall evidence they do expose.
    if f"{prefix}_xg_matches" not in stats:
        prefix = "_current"
    sample = stats.get(f"{prefix}_xg_matches")
    scores = stats.get(f"{prefix}_score_matches")
    coverage = sample / scores if sample is not None and scores else None
    age = stats.get(f"{prefix}_xg_age_days")
    missing = stats.get(f"{prefix}_matches_since_xg")
    blend = stats.get("seasonal_blend") or {}
    metric_source = (blend.get("metrics") or {}).get(rate_key)
    local_rates = stats.get("_current_xg_rate_keys")
    external = str(stats.get("stats_source") or "").startswith("arbitrated:")
    uses_local = (
        not external and metric_source != "prior_only"
        and (local_rates is None or rate_key in local_rates)
    )
    prior_backed = bool(
        blend.get("prior_source") and (blend.get("prior_weight") or 0) > 0
        and (blend.get("prior_matches") or 0) >= 20
        and metric_source == "blended"
    )
    blocking, advisory = [], []
    code = f"XG_{side.upper()}"
    if uses_local:
        if sample is not None and sample < minimum_matches:
            (advisory if prior_backed else blocking).append(f"{code}_SAMPLE_TOO_SMALL")
        # Advisory `_SAMPLE_LIMITED` (sample < 10) DIHAPUS 2026-10-14: keputusan
        # operator agar xG/xGA musim berjalan dipakai apa adanya tanpa ambang
        # minimal laga. Blokir `SAMPLE_TOO_SMALL` (< `minimum_matches`) TETAP —
        # itu penjaga kelayakan, bukan label awal-musim.
        if coverage is not None and coverage < OFFEFF_MIN_XG_COVERAGE_RATIO:
            advisory.append(f"{code}_COVERAGE_LOW")
        if age is not None and age > XG_STALE_DAYS:
            if missing is not None and missing >= XG_STALE_MISSING_MATCHES:
                blocking.append(f"{code}_STALE")
            else:
                advisory.append(f"{code}_AGED")
    if sample is None or age is None:
        advisory.append(f"{code}_EVIDENCE_UNKNOWN")
    return {
        "rate_key": rate_key,
        "sample_scope": side if prefix != "_current" else "overall",
        "overall_matches": stats.get("_current_xg_matches"),
        "sample_matches": sample,
        "score_matches": scores,
        "coverage_ratio": round(coverage, 4) if coverage is not None else None,
        "age_days": age,
        "matches_since_xg": missing,
        "applies_to_lambda": uses_local,
        "blocking_reason_codes": blocking,
        "advisory_reason_codes": advisory,
    }
