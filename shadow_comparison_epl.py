"""
Shadow comparison: WhoScored Detailed probe data vs existing DB sources (TeamStats sc_*).

Reads probe_ws_fields.json (from probe_ws_field_names.py) and EPL TeamStats from DB,
then runs all three shadow modules and compare_vs_existing.

Output:
  1. Field audit (missing input %)
  2. Module scores per team (sample)
  3. Comparison vs existing sc_* columns
  4. Audit table: module | n_teams | missing_input% | outlier_count | notes

Run: venv/bin/python -u shadow_comparison_epl.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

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


# ── Load probe data → whoscored_http record format ────────────────────────────

def load_probe_as_records(probe_path: str = "probe_ws_fields.json") -> list[dict]:
    """Convert probe_ws_fields.json into the whoscored_http record format."""
    with open(probe_path) as f:
        probe = json.load(f)

    records = []
    for cat, info in probe.items():
        if info.get("status") != "OK":
            continue
        teams_full = info.get("teams_full", [])
        if not teams_full:
            continue

        # Build field_types from sample
        sample = teams_full[0]
        field_types = {}
        for k in sample:
            if k not in _METADATA_KEYS:
                field_types[k] = "count"

        records.append({
            "scope":        "Overall",
            "category":     cat,
            "subfilter":    "default",
            "rate_mode":    "per_game",
            "parse_status": "OK",
            "field_types":  field_types,
            "teams":        teams_full,
            "error_message": None,
        })

    return records


# ── Load existing TeamStats from DB ──────────────────────────────────────────

def load_existing_epl_stats() -> dict[str, dict[str, float | None]]:
    """
    Load Sofascore sc_* + Understat xG from TeamStats for EPL 2025-2026.
    Returns {team_name: {metric: value}}.
    """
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
        team = r.team_name
        existing[team] = {
            "sc_shots_inside_box":    r.sc_shots_inside_box,
            "sc_big_chances_pm":      r.sc_big_chances_pm,
            "sc_long_balls_pm":       r.sc_long_balls_pm,
            "sc_long_balls_pct":      r.sc_long_balls_pct,
            "sc_crosses_pm":          r.sc_crosses_pm,
            "sc_aerial_duels_won_pm": r.sc_aerial_duels_won_pm,
            "sc_aerial_duels_won_pct":r.sc_aerial_duels_won_pct,
            "sc_possession_lost_pm":  r.sc_possession_lost_pm,
            "sc_duels_won_pm":        r.sc_duels_won_pm,
            "sc_duels_won_pct":       r.sc_duels_won_pct,
            "sc_saves_pm":            r.sc_saves_pm,
            "sc_clearances_off_line": r.sc_clearances_off_line,
            "sc_ball_recovery_pm":    r.sc_ball_recovery_pm,
            "xg":                     r.xg,
            "xga":                    r.xga,
            "xg_per_match":           r.sc_xg_per_match,
        }
    return existing


# ── Fuzzy name match between WhoScored names and DB names ────────────────────

def _best_match(ws_name: str, db_names: list[str]) -> str | None:
    """Simple substring match WhoScored team name → DB team name."""
    ws_lower = ws_name.lower()
    for db in db_names:
        db_lower = db.lower()
        # Exact
        if ws_lower == db_lower:
            return db
    for db in db_names:
        db_lower = db.lower()
        # Partial — one contains the other
        ws_words = set(ws_lower.split())
        db_words = set(db_lower.split())
        if ws_words & db_words:
            return db
    return None


def match_team_names(ws_teams: list[str], db_teams: list[str]) -> dict[str, str]:
    """Return {ws_name → db_name} for matched teams."""
    mapping = {}
    for ws in ws_teams:
        db = _best_match(ws, db_teams)
        if db:
            mapping[ws] = db
    return mapping


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print("Loading probe data...")
    records = load_probe_as_records()
    print(f"  Loaded {len(records)} category records from probe")

    print("Loading existing EPL TeamStats from DB...")
    existing_raw = load_existing_epl_stats()
    print(f"  Loaded {len(existing_raw)} teams from DB")

    # ── Field audit ───────────────────────────────────────────────────────────
    print("\n=== FIELD MAP AUDIT ===")
    audit = field_map_audit(records)
    print(f"  n_teams={audit['n_teams']}, fields_checked={audit['n_fields_checked']}, "
          f"OK={audit['n_ok']}, MISSING={audit['n_missing']}, ALL_NULL={audit['n_all_null']}")

    if audit["n_missing"] > 0 or audit["n_all_null"] > 0:
        print("  Problem fields:")
        for e in audit["per_field"]:
            if e["status"] != "OK":
                print(f"    [{e['status']}] {e['expected_field']} "
                      f"(used by: {e['used_by_module']})")
    if audit["module_missing_inputs"]:
        print("  Module missing inputs:")
        for mod, fields in audit["module_missing_inputs"].items():
            print(f"    {mod}: {fields}")
    else:
        print("  All module inputs present.")

    # Missing input % per module (critical fields only)
    ws_teams = sorted(build_team_field_map(records))
    n = len(ws_teams)
    print(f"\n  n_teams in WhoScored data: {n}")

    # ── Run shadow modules ────────────────────────────────────────────────────
    print("\n=== RUNNING SHADOW MODULES ===")
    res_tp  = compute_shadow_team_process(records, competition="Premier League")
    res_gap = compute_shadow_gap(records,          competition="Premier League")
    res_dci = compute_shadow_dci(records,          competition="Premier League")

    print(f"  team_process: {res_tp['n_teams']} teams")
    print(f"  gap:          {res_gap['n_teams']} teams")
    print(f"  dci:          {res_dci['n_teams']} teams")

    # ── Sample: attacking process ─────────────────────────────────────────────
    print("\n=== SAMPLE: ATTACKING PROCESS (team_process) ===")
    tp_teams = res_tp["teams"]
    by_attack = sorted(
        tp_teams.items(),
        key=lambda x: x[1]["attack_process"]["z_score"] or -99,
        reverse=True,
    )
    print(f"  {'Team':<28} {'attack_z':>8} {'attack_pct':>10} {'shot_qual_z':>12} {'directness_z':>13}")
    for team, data in by_attack:
        ap  = data["attack_process"]["z_score"]
        ap_p = data["attack_process"]["pct_rank"]
        sq  = data["shot_quality"]["z_score"]
        dx  = data["directness"]["z_score"]
        print(f"  {team:<28} {_fmt(ap):>8} {_fmt(ap_p):>10} {_fmt(sq):>12} {_fmt(dx):>13}")

    # ── Sample: defensive vulnerability (DCI) ─────────────────────────────────
    print("\n=== SAMPLE: DEFENSIVE VULNERABILITY (dci) ===")
    dci_teams = res_dci["teams"]
    by_vuln = sorted(
        dci_teams.items(),
        key=lambda x: x[1]["pressure_allowed"]["z_score"] or -99,
        reverse=True,
    )
    print(f"  {'Team':<28} {'pressure_z':>10} {'resist_z':>9} {'solidity_z':>11} {'disc_z':>8}")
    for team, data in by_vuln:
        pa  = data["pressure_allowed"]["z_score"]
        rs  = data["resistance"]["z_score"]
        sol = data["defensive_solidity"]["z_score"]
        dr  = data["discipline_risk"]["z_score"]
        print(f"  {team:<28} {_fmt(pa):>10} {_fmt(rs):>9} {_fmt(sol):>11} {_fmt(dr):>8}")

    # ── Highlight 10 teams requested ─────────────────────────────────────────
    print("\n=== HIGHLIGHT SAMPLE (10 teams) ===")
    top3_attack   = [t for t, _ in by_attack[:3]]
    bot3_attack   = [t for t, _ in by_attack[-3:]]
    top3_vuln     = [t for t, _ in by_vuln[:3]]   # highest pressure_allowed = most vulnerable
    # Outlier: biggest |z| across all components
    all_z = []
    for team, data in tp_teams.items():
        scores = [
            v.get("z_score") for v in data.values()
            if isinstance(v, dict) and "z_score" in v
        ]
        max_abs = max((abs(z) for z in scores if z is not None), default=0)
        all_z.append((team, max_abs))
    outlier_team = max(all_z, key=lambda x: x[1])[0] if all_z else None

    print(f"\n  3 strongest attack_process: {top3_attack}")
    print(f"  3 weakest  attack_process:  {bot3_attack}")
    print(f"  3 most defensively vulnerable (pressure_allowed): {top3_vuln}")
    print(f"  Most extreme outlier (max |z| across components): {outlier_team}")

    if outlier_team and outlier_team in tp_teams:
        od = tp_teams[outlier_team]
        print(f"\n  {outlier_team} profile:")
        for comp, val in od.items():
            if isinstance(val, dict) and "z_score" in val:
                z = val["z_score"]
                p = val.get("pct_rank")
                print(f"    {comp:<25} z={_fmt(z):>7}  pct={_fmt(p):>6}")

    # ── Comparison vs existing DB ─────────────────────────────────────────────
    print("\n=== COMPARISON VS EXISTING DB (Sofascore sc_*) ===")
    if not existing_raw:
        print("  [SKIP] No DB data available")
    else:
        name_map = match_team_names(ws_teams, list(existing_raw))
        matched_existing = {}
        for ws_name, db_name in name_map.items():
            matched_existing[ws_name] = existing_raw[db_name]
        print(f"  Teams matched WhoScored→DB: {len(matched_existing)}/{n}")
        unmatched = [t for t in ws_teams if t not in matched_existing]
        if unmatched:
            print(f"  Unmatched WhoScored names: {unmatched[:5]}")

        # GAP: compare shadow shots_inside_box z vs DB sc_shots_inside_box
        gap_existing = {
            t: {"sc_shots_inside_box": matched_existing[t].get("sc_shots_inside_box"),
                "xg_per_match":        matched_existing[t].get("xg_per_match")}
            for t in matched_existing
        }
        cmp_gap = compare_vs_existing(res_gap, gap_existing)
        print(f"\n  GAP vs sc_shots_inside_box:")
        print(f"  {'Team':<28} {'shadow_vol_z':>13} {'sc_shots_z':>10} {'delta_z':>8} {'outlier':>8}")
        for team in sorted(cmp_gap["teams"]):
            td = cmp_gap["teams"][team]
            if "volume" not in td:
                continue
            vd = td["volume"]
            print(f"  {team:<28} {_fmt(vd['shadow_z']):>13} {_fmt(vd.get('existing_z')):>10} "
                  f"{_fmt(vd.get('delta_z')):>8} {'YES' if vd.get('is_outlier') else 'no':>8}")

        # DCI: compare shadow resistance vs DB sc_duels_won_pm + sc_ball_recovery_pm
        dci_existing = {
            t: {
                "sc_duels_won_pm":    matched_existing[t].get("sc_duels_won_pm"),
                "sc_ball_recovery_pm": matched_existing[t].get("sc_ball_recovery_pm"),
            }
            for t in matched_existing
        }
        cmp_dci = compare_vs_existing(res_dci, dci_existing)
        outlier_count_dci = sum(
            1 for td in cmp_dci["teams"].values()
            for vd in td.values()
            if isinstance(vd, dict) and vd.get("is_outlier")
        )
        print(f"\n  DCI outlier count vs sc_duels_won/ball_recovery: {outlier_count_dci}")

    # ── Module audit table ────────────────────────────────────────────────────
    print("\n=== MODULE AUDIT TABLE ===")
    print(f"  {'Module':<25} {'Teams':>6} {'Missing input %':>16} {'Outlier ct':>11} {'Note'}")
    for mod_name, res in [
        ("whoscored_shadow_team_process", res_tp),
        ("whoscored_shadow_gap",          res_gap),
        ("whoscored_shadow_dci",          res_dci),
    ]:
        mod_short = mod_name.replace("whoscored_shadow_", "")
        missing_fields = audit["module_missing_inputs"].get(mod_short, [])
        missing_pct = round(len(missing_fields) / max(1, len(_SHADOW_FIELD_REGISTRY)) * 100, 1)
        cmp_result = (
            cmp_gap if mod_short == "gap" else
            cmp_dci if mod_short == "dci" else None
        )
        outlier_ct = sum(
            1 for td in (cmp_result["teams"].values() if cmp_result else [])
            for vd in td.values()
            if isinstance(vd, dict) and vd.get("is_outlier")
        ) if cmp_result else "n/a"
        note = "no DB cmp" if cmp_result is None else (
            "vs sc_shots_inside_box" if mod_short == "gap" else "vs sc_duels_won/ball_recovery"
        )
        print(f"  {mod_short:<25} {res['n_teams']:>6} {missing_pct:>15.1f}% {str(outlier_ct):>11} {note}")

    print("\n=== DONE ===")


def _fmt(v) -> str:
    if v is None:
        return "None"
    return f"{v:+.3f}" if isinstance(v, float) else str(v)


if __name__ == "__main__":
    main()
