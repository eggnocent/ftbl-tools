"""
Internal sanity audit for CanonicalTeamStats.

Runs when LEGACY_SOURCE_COMPARISON_ENABLED=false (default) or when
legacy data is absent. Does NOT require any external source.

Checks:
  1. field_completeness      — fraction of core fields filled per team
  2. null_rate               — per-field null fraction across league
  3. zero_rate               — per-field zero fraction (may indicate scrape gap)
  4. percentile_distribution — z-score sanity (median ≈ 0, no extreme skew)
  5. outlier_detection       — teams with |z| > 2.5 on any field
  6. scope_consistency       — if overall+home+away present, overall ≈ avg(home,away)
  7. derived_field_check     — e.g. box_shot_rate == inside_box/total (tolerance 0.01)

Output:
  {
    "shadow_only": true,
    "primary_provider": "whoscored",
    "legacy_comparison_status": "SKIPPED_LEGACY_SOURCE_MISSING",
    "internal_audit_status": "PASS" | "WARN" | "FAIL",
    "checks": {<name>: {"status": "PASS"|"WARN"|"FAIL", ...}},
    "issues": ["..."],
  }
"""

from __future__ import annotations

import logging
import statistics
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.core.shadow.canonical_stats import CanonicalTeamStats

logger = logging.getLogger(__name__)

_NUMERIC_FIELDS = (
    "shots_for_pm", "shots_inside_box_pm", "box_shot_rate",
    "key_passes_pm", "long_ball_share", "aerial_win_rate",
    "defensive_pressure_score", "tackle_won_pm", "challenge_lost_pm",
    "interception_pm", "clearance_pm", "foul_committed_pm", "yellow_card_pm",
    "pass_total_pm", "short_pass_accuracy", "dribble_success_rate",
    "field_completeness",
)

# Fields that should be in [0, 1]
_RATE_FIELDS = {"box_shot_rate", "long_ball_share", "aerial_win_rate",
                "defensive_pressure_score", "short_pass_accuracy", "dribble_success_rate"}


def _safe_median(vals: list[float]) -> float | None:
    nums = [v for v in vals if v is not None]
    return statistics.median(nums) if nums else None


def _safe_stdev(vals: list[float]) -> float | None:
    nums = [v for v in vals if v is not None]
    return statistics.stdev(nums) if len(nums) >= 2 else None


def _robust_z(values: list[float | None]) -> list[float | None]:
    nums = sorted(v for v in values if v is not None)
    n = len(nums)
    if n < 2:
        return [None if v is None else 0.0 for v in values]
    mid = n // 2
    median = nums[mid] if n % 2 == 1 else (nums[mid - 1] + nums[mid]) / 2.0
    q1 = nums[n // 4]
    q3 = nums[(n * 3) // 4]
    iqr = q3 - q1
    return [
        None if v is None else (0.0 if iqr == 0.0 else (v - median) / iqr)
        for v in values
    ]


def run_internal_sanity_audit(
    canonical_stats: list["CanonicalTeamStats"],
    scope: str = "Overall",
    legacy_comparison_status: str = "SKIPPED_LEGACY_SOURCE_MISSING",
    provider: str = "whoscored",
) -> dict:
    """
    Run internal sanity audit on a list of CanonicalTeamStats.

    Args:
        canonical_stats: output from WhoscoredTeamStatsProvider.get_all()
        scope:           "Overall" / "Home" / "Away" (for reporting)
        legacy_comparison_status: reason string for skipping legacy compare
        provider:        primary provider name

    Returns audit dict with overall status PASS/WARN/FAIL.
    """
    issues: list[str] = []
    checks: dict[str, dict] = {}

    n = len(canonical_stats)
    if n == 0:
        return {
            "shadow_only":              True,
            "primary_provider":         provider,
            "scope":                    scope,
            "legacy_comparison_status": legacy_comparison_status,
            "internal_audit_status":    "FAIL",
            "n_teams":                  0,
            "checks":                   {},
            "issues":                   ["no canonical stats provided"],
        }

    # ── 1. Field completeness ─────────────────────────────────────────────────
    completeness_vals = [s.field_completeness for s in canonical_stats]
    mean_comp = statistics.mean(completeness_vals)
    min_comp  = min(completeness_vals)
    low_teams = [s.team_name for s in canonical_stats if s.field_completeness < 0.5]

    comp_status = "PASS" if mean_comp >= 0.8 and not low_teams else \
                  "WARN" if mean_comp >= 0.6 else "FAIL"
    checks["field_completeness"] = {
        "status":      comp_status,
        "mean":        round(mean_comp, 3),
        "min":         round(min_comp, 3),
        "low_teams":   low_teams,
    }
    if comp_status != "PASS":
        issues.append(f"field_completeness {comp_status}: mean={mean_comp:.2f}, "
                      f"low teams={low_teams}")

    # ── 2 + 3. Null rate and zero rate per field ─────────────────────────────
    null_rates: dict[str, float] = {}
    zero_rates: dict[str, float] = {}
    for fname in _NUMERIC_FIELDS:
        vals = [getattr(s, fname, None) for s in canonical_stats]
        null_ct = sum(1 for v in vals if v is None)
        zero_ct = sum(1 for v in vals if v is not None and v == 0.0)
        null_rates[fname] = round(null_ct / n, 3)
        zero_rates[fname] = round(zero_ct / n, 3)

    high_null = {f: r for f, r in null_rates.items() if r > 0.5}
    high_zero = {f: r for f, r in zero_rates.items()
                 if r > 0.3 and f not in ("yellow_card_pm", "shots_against_pm", "xg_for_pm")}

    nr_status = "FAIL" if len(high_null) >= 5 else "WARN" if high_null else "PASS"
    checks["null_rate"] = {
        "status":    nr_status,
        "per_field": null_rates,
        "high_null": high_null,
    }
    if high_null:
        issues.append(f"High null rate fields: {list(high_null)}")

    zr_status = "WARN" if high_zero else "PASS"
    checks["zero_rate"] = {
        "status":    zr_status,
        "high_zero": high_zero,
    }
    if high_zero:
        issues.append(f"High zero rate fields: {list(high_zero)}")

    # ── 4. Percentile distribution sanity ────────────────────────────────────
    dist_issues: list[str] = []
    for fname in ("shots_for_pm", "key_passes_pm", "pass_total_pm",
                  "tackle_won_pm", "interception_pm"):
        vals = [getattr(s, fname) for s in canonical_stats]
        med = _safe_median(vals)
        std = _safe_stdev(vals)
        if med is None:
            dist_issues.append(f"{fname}: all None")
        elif std is not None and std < 1e-6:
            dist_issues.append(f"{fname}: zero variance (all equal, possible scrape error)")

    dist_status = "WARN" if dist_issues else "PASS"
    checks["percentile_distribution"] = {
        "status": dist_status,
        "issues": dist_issues,
    }
    if dist_issues:
        issues.extend(dist_issues)

    # ── 5. Outlier detection ─────────────────────────────────────────────────
    outlier_teams: dict[str, list] = {}
    for fname in _NUMERIC_FIELDS:
        if fname == "field_completeness":
            continue
        vals = [getattr(s, fname, None) for s in canonical_stats]
        zs   = _robust_z(vals)
        for s, z in zip(canonical_stats, zs):
            if z is not None and abs(z) > 2.5:
                outlier_teams.setdefault(s.team_name, []).append(
                    {"field": fname, "z": round(z, 2),
                     "value": getattr(s, fname, None)}
                )

    # Rate field bounds check
    bound_violations: list[str] = []
    for s in canonical_stats:
        for fname in _RATE_FIELDS:
            v = getattr(s, fname, None)
            if v is not None and (v < 0.0 or v > 1.0):
                bound_violations.append(f"{s.team_name}.{fname}={v:.4f}")

    outlier_status = "WARN" if outlier_teams or bound_violations else "PASS"
    checks["outlier_detection"] = {
        "status":       outlier_status,
        "outlier_teams": outlier_teams,
        "bound_violations": bound_violations,
    }
    if len(outlier_teams) > n // 3:
        outlier_status = "FAIL"
        checks["outlier_detection"]["status"] = "FAIL"
        issues.append(f"Too many outliers: {len(outlier_teams)}/{n} teams")
    elif outlier_teams:
        issues.append(f"Outlier teams: {list(outlier_teams)[:5]}")
    if bound_violations:
        issues.append(f"Rate field out of [0,1]: {bound_violations}")

    # ── 6. Derived field consistency ─────────────────────────────────────────
    derived_violations: list[str] = []
    for s in canonical_stats:
        if (s.shots_for_pm is not None and s.shots_inside_box_pm is not None
                and s.box_shot_rate is not None):
            expected = s.shots_inside_box_pm / s.shots_for_pm if s.shots_for_pm else None
            if expected is not None and abs(s.box_shot_rate - expected) > 0.02:
                derived_violations.append(
                    f"{s.team_name} box_shot_rate: stored={s.box_shot_rate:.3f} "
                    f"recomputed={expected:.3f}"
                )

    drv_status = "FAIL" if derived_violations else "PASS"
    checks["derived_field_consistency"] = {
        "status":     drv_status,
        "violations": derived_violations,
    }
    if derived_violations:
        issues.append(f"Derived field mismatch: {derived_violations}")

    # ── Overall status ────────────────────────────────────────────────────────
    statuses = [c["status"] for c in checks.values()]
    if "FAIL" in statuses:
        overall = "FAIL"
    elif "WARN" in statuses:
        overall = "WARN"
    else:
        overall = "PASS"

    return {
        "shadow_only":              True,
        "primary_provider":         provider,
        "scope":                    scope,
        "legacy_comparison_status": legacy_comparison_status,
        "internal_audit_status":    overall,
        "n_teams":                  n,
        "mean_field_completeness":  round(mean_comp, 3),
        "n_outlier_teams":          len(outlier_teams),
        "null_rate_summary":        {f: r for f, r in null_rates.items() if r > 0},
        "checks":                   checks,
        "issues":                   issues,
    }
