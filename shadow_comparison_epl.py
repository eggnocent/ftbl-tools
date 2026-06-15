"""
Shadow comparison: WhoScored Detailed probe data via WhoscoredTeamStatsProvider.

Reads probe_ws_fields.json (from probe_ws_field_names.py), constructs canonical
CanonicalTeamStats via WhoscoredTeamStatsProvider, runs all three shadow modules,
and runs the internal sanity audit (default) or legacy comparison (opt-in).

Output:
  1. Field audit (missing input %)
  2. Canonical stats summary per team (sample)
  3. Shadow module scores per team (sample)
  4. Internal sanity audit result (when LEGACY_SOURCE_COMPARISON_ENABLED=false)
  5. Module audit table

Run: venv/bin/python -u shadow_comparison_epl.py
     LEGACY_SOURCE_COMPARISON_ENABLED=true venv/bin/python -u shadow_comparison_epl.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from backend.core.shadow.canonical_stats import WhoscoredTeamStatsProvider
from backend.core.shadow.internal_audit import run_internal_sanity_audit
from backend.core.shadow.provider_config import LEGACY_SOURCE_COMPARISON_ENABLED, TEAM_STATS_PROVIDER
from backend.core.shadow.whoscored_shadow import (
    build_team_field_map,
    compute_shadow_team_process,
    compute_shadow_gap,
    compute_shadow_dci,
    compare_vs_existing,
    field_map_audit,
    _SHADOW_FIELD_REGISTRY,
)

_METADATA_KEYS = frozenset({
    "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName",
    "rating", "ranking", "apps", "minsPlayed",
})


def load_probe_as_records(probe_path: str = "probe_ws_fields.json") -> list[dict]:
    with open(probe_path) as f:
        probe = json.load(f)

    records = []
    for cat, info in probe.items():
        if info.get("status") != "OK":
            continue
        teams_full = info.get("teams_full", [])
        if not teams_full:
            continue

        sample = teams_full[0]
        field_types = {k: "count" for k in sample if k not in _METADATA_KEYS}

        records.append({
            "scope":         "Overall",
            "category":      cat,
            "subfilter":     "default",
            "rate_mode":     "per_game",
            "parse_status":  "OK",
            "field_types":   field_types,
            "teams":         teams_full,
            "error_message": None,
        })

    return records


def load_existing_epl_stats() -> dict[str, dict]:
    """Load Sofascore sc_* from TeamStats (legacy optional reference)."""
    try:
        from backend.models.database import SessionLocal, TeamStats
        session = SessionLocal()
        rows = session.query(TeamStats).filter(
            TeamStats.league == "Premier League",
            TeamStats.season == "2025-2026",
        ).all()
        session.close()
    except Exception as e:
        print(f"  [DB] Could not load TeamStats: {e}")
        return {}

    existing = {}
    for r in rows:
        existing[r.team_name] = {
            "sc_shots_inside_box":    r.sc_shots_inside_box,
            "sc_big_chances_pm":      r.sc_big_chances_pm,
            "sc_long_balls_pct":      r.sc_long_balls_pct,
            "sc_aerial_duels_won_pct":r.sc_aerial_duels_won_pct,
            "sc_duels_won_pm":        r.sc_duels_won_pm,
            "sc_ball_recovery_pm":    r.sc_ball_recovery_pm,
            "xg_per_match":           r.sc_xg_per_match,
        }
    return existing


def _fmt(v) -> str:
    if v is None:
        return " None"
    return f"{v:+.3f}" if isinstance(v, float) else str(v)


def main():
    print(f"Provider config: TEAM_STATS_PROVIDER={TEAM_STATS_PROVIDER}, "
          f"LEGACY_SOURCE_COMPARISON_ENABLED={LEGACY_SOURCE_COMPARISON_ENABLED}")

    print("\nLoading probe data...")
    records = load_probe_as_records()
    print(f"  Loaded {len(records)} category records from probe_ws_fields.json")

    # ── WhoscoredTeamStatsProvider → CanonicalTeamStats ──────────────────────
    print("\n=== CANONICAL TEAM STATS (WhoscoredTeamStatsProvider) ===")
    provider = WhoscoredTeamStatsProvider(records)
    canonical = provider.get_all(scope="Overall", rate_mode="per_game")
    print(f"  n_teams: {len(canonical)}")
    if canonical:
        print(f"  provider_confidence: {canonical[0].provider_confidence}")
        print(f"  sample field_completeness: min={min(s.field_completeness for s in canonical):.3f}, "
              f"mean={sum(s.field_completeness for s in canonical)/len(canonical):.3f}")

    print(f"\n  {'Team':<28} {'shots_pm':>8} {'box_pm':>7} {'kp_pm':>6} "
          f"{'aerial_wr':>9} {'dps':>7} {'comp':>6}")
    for s in sorted(canonical, key=lambda x: x.shots_for_pm or 0, reverse=True)[:10]:
        print(f"  {s.team_name:<28} {_fmt(s.shots_for_pm):>8} {_fmt(s.shots_inside_box_pm):>7} "
              f"{_fmt(s.key_passes_pm):>6} {_fmt(s.aerial_win_rate):>9} "
              f"{_fmt(s.defensive_pressure_score):>7} {s.field_completeness:>6.3f}")

    # ── Field audit ───────────────────────────────────────────────────────────
    print("\n=== FIELD MAP AUDIT ===")
    audit = field_map_audit(records)
    print(f"  n_teams={audit['n_teams']}, fields_checked={audit['n_fields_checked']}, "
          f"OK={audit['n_ok']}, MISSING={audit['n_missing']}, ALL_NULL={audit['n_all_null']}")
    if audit["module_missing_inputs"]:
        print("  Module missing inputs:")
        for mod, fields in audit["module_missing_inputs"].items():
            print(f"    {mod}: {fields}")
    else:
        print("  All module inputs present.")

    # ── Shadow modules ────────────────────────────────────────────────────────
    print("\n=== RUNNING SHADOW MODULES ===")
    res_tp  = compute_shadow_team_process(records, competition="Premier League")
    res_gap = compute_shadow_gap(records,          competition="Premier League")
    res_dci = compute_shadow_dci(records,          competition="Premier League")
    print(f"  team_process: {res_tp['n_teams']} teams")
    print(f"  gap:          {res_gap['n_teams']} teams")
    print(f"  dci:          {res_dci['n_teams']} teams")

    # ── Attacking process sample ──────────────────────────────────────────────
    print("\n=== ATTACKING PROCESS (team_process) ===")
    tp_teams = res_tp["teams"]
    by_attack = sorted(tp_teams.items(),
                       key=lambda x: x[1]["attack_process"]["z_score"] or -99,
                       reverse=True)
    print(f"  {'Team':<28} {'attack_z':>8} {'shot_q_z':>9} {'direct_z':>9}")
    for team, data in by_attack:
        ap = data["attack_process"]["z_score"]
        sq = data["shot_quality"]["z_score"]
        dx = data["directness"]["z_score"]
        print(f"  {team:<28} {_fmt(ap):>8} {_fmt(sq):>9} {_fmt(dx):>9}")

    # ── DCI sample ────────────────────────────────────────────────────────────
    print("\n=== DEFENSIVE VULNERABILITY (dci) ===")
    dci_teams = res_dci["teams"]
    by_vuln = sorted(dci_teams.items(),
                     key=lambda x: x[1]["pressure_allowed"]["z_score"] or -99,
                     reverse=True)
    print(f"  {'Team':<28} {'pressure_z':>10} {'resist_z':>9} {'solid_z':>8}")
    for team, data in by_vuln:
        pa  = data["pressure_allowed"]["z_score"]
        rs  = data["resistance"]["z_score"]
        sol = data["defensive_solidity"]["z_score"]
        print(f"  {team:<28} {_fmt(pa):>10} {_fmt(rs):>9} {_fmt(sol):>8}")

    # ── compare_vs_existing (dispatches to legacy compare or internal audit) ──
    print("\n=== LEGACY COMPARE / INTERNAL AUDIT ===")
    existing_raw = {}
    if LEGACY_SOURCE_COMPARISON_ENABLED:
        print("  Loading existing EPL TeamStats from DB (LEGACY_SOURCE_COMPARISON_ENABLED=true)...")
        existing_raw = load_existing_epl_stats()
        print(f"  Loaded {len(existing_raw)} teams from DB")

    cmp_gap = compare_vs_existing(res_gap, existing_raw, canonical_stats=canonical)
    print(f"  legacy_comparison_status: {cmp_gap['legacy_comparison_status']}")
    if cmp_gap["legacy_comparison_status"] == "SKIPPED_LEGACY_SOURCE_MISSING":
        ia = cmp_gap.get("internal_audit", {})
        print(f"  internal_audit_status: {cmp_gap.get('internal_audit_status')}")
        print(f"  n_teams: {ia.get('n_teams')}, "
              f"mean_completeness: {ia.get('mean_field_completeness')}, "
              f"n_outlier_teams: {ia.get('n_outlier_teams')}")
        if ia.get("issues"):
            print(f"  issues: {ia['issues']}")
        else:
            print("  No issues found.")

    # ── Internal sanity audit (always run regardless of legacy flag) ──────────
    print("\n=== INTERNAL SANITY AUDIT (standalone) ===")
    ia_result = run_internal_sanity_audit(canonical, scope="Overall")
    print(f"  Status: {ia_result['internal_audit_status']}")
    print(f"  n_teams: {ia_result['n_teams']}, "
          f"mean_completeness: {ia_result['mean_field_completeness']}, "
          f"n_outlier_teams: {ia_result['n_outlier_teams']}")
    for check_name, check in ia_result["checks"].items():
        status = check["status"]
        print(f"  [{status}] {check_name}")
    if ia_result["issues"]:
        print(f"\n  Issues:")
        for issue in ia_result["issues"]:
            print(f"    - {issue}")
    else:
        print("  All checks clean.")

    # ── Module audit table ────────────────────────────────────────────────────
    print("\n=== MODULE AUDIT TABLE ===")
    print(f"  {'Module':<25} {'Teams':>6} {'MissingInput%':>14} {'Note'}")
    for mod_name, res in [
        ("team_process", res_tp),
        ("gap",          res_gap),
        ("dci",          res_dci),
    ]:
        missing_fields = audit["module_missing_inputs"].get(mod_name, [])
        missing_pct = round(len(missing_fields) / max(1, len(_SHADOW_FIELD_REGISTRY)) * 100, 1)
        print(f"  {mod_name:<25} {res['n_teams']:>6} {missing_pct:>13.1f}% "
              f"{'internal audit' if not LEGACY_SOURCE_COMPARISON_ENABLED else 'vs legacy sc_*'}")

    print("\n=== DONE ===")


if __name__ == "__main__":
    main()
