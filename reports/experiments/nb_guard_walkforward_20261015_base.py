from __future__ import annotations

import json
import math
import random
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from backend.core.ou_evidence import entry_status
from backend.core.timeframes import utc_naive, wib_naive_to_utc_naive
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.tier_a_catalog import TIER_A_LEAGUES
from backend.models.database import Match, OuReplaySnapshot, SessionLocal
from backend.scraper.espn import TIER_B_LEAGUES

DATE = "20261015"
ROOT = Path("reports/experiments")
JSON_PATH = ROOT / f"nb_guard_walkforward_{DATE}.json"
MD_PATH = ROOT / f"nb_guard_walkforward_{DATE}.md"
EPS = 1e-12
SEED = 20261015


def finite_pos(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def n_value(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def mean(values):
    return sum(values) / len(values) if values else None


def pvar(values):
    return sum((v - mean(values)) ** 2 for v in values) / len(values) if values else None


def total_moments(distribution):
    values = [(int(k), float(v)) for k, v in distribution.items()]
    expected = sum(k * p for k, p in values)
    return expected, sum((k - expected) ** 2 * p for k, p in values)


def event_prob(distribution, direction, line):
    if direction == "over":
        return sum(float(p) for k, p in distribution.items() if int(k) > line)
    return sum(float(p) for k, p in distribution.items() if int(k) < line)


def selected_snapshot_rows():
    """Select exactly one frozen, pre-kickoff snapshot per settled fixture.

    We use the newest valid snapshot, which is still information available before
    kickoff.  No TeamStats row is re-read: this is an immutable snapshot replay.
    """
    raw, eligible = 0, []
    with SessionLocal() as db:
        query = (db.query(OuReplaySnapshot, Match).join(Match, Match.id == OuReplaySnapshot.match_id)
                 .order_by(Match.match_date, OuReplaySnapshot.captured_at, OuReplaySnapshot.id).yield_per(1))
        for snapshot, match in query:
            raw += 1
            payload = snapshot.payload or {}
            inputs = payload.get("selector_inputs") or {}
            data = inputs.get("poisson_data") or {}
            status = entry_status(match.match_date, snapshot.captured_at, snapshot.captured_at, "PREMATCH")
            if status != "VALID" or match.status != "finished" or match.home_score is None or match.away_score is None:
                continue
            lh, la = finite_pos(data.get("lambda_home")), finite_pos(data.get("lambda_away"))
            if lh is None or la is None or not isinstance(data.get("total_distribution"), dict):
                continue
            upstream = data.get("_ou_upstream_inputs") or {}
            home, away = upstream.get("home_stats") or {}, upstream.get("away_stats") or {}
            # `var_goals_*_matches` is absent from these frozen payloads.  The
            # model's own n context is min(matches_played); retain side values to
            # disclose that this is a proxy, not an invented venue count.
            nh, na = n_value(home.get("matches_played")), n_value(away.get("matches_played"))
            offeff = data.get("offeff_pit_v1") or {}
            n_min = min(nh, na) if nh and na else n_value(offeff.get("n_matches_for_variance"))
            market = inputs.get("market_odds") or {}
            implied = bool((market.get("totals") or {}).get("implied_over") is not None or
                           (market.get("btts") or {}).get("implied_yes") is not None)
            eligible.append({
                "snapshot_id": snapshot.id, "match_id": match.id, "captured_at": snapshot.captured_at,
                "kickoff": match.match_date, "league": match.league, "total": int(match.home_score + match.away_score),
                "btts": int(match.home_score > 0 and match.away_score > 0), "lh": lh, "la": la,
                "vh": finite_pos(data.get("var_home")), "va": finite_pos(data.get("var_away")),
                "nh": nh, "na": na, "n": n_min, "implied_market": implied,
                "frozen_distribution": {str(k): float(v) for k, v in data["total_distribution"].items()},
                "frozen_btts_yes": float((data.get("p_btts") or {}).get("yes", 0.0)) / 100.0,
                "is_cup": bool(inputs.get("cup_context") or inputs.get("uefa_phase_policy")),
                "is_nt": bool(data.get("nt_market_anchored")) or "national" in (match.league or "").lower(),
            })
    # Last capture per fixture is legal because every candidate capture is prior to kickoff.
    latest = {}
    for row in eligible:
        if row["match_id"] not in latest or (row["captured_at"], row["snapshot_id"]) > (latest[row["match_id"]]["captured_at"], latest[row["match_id"]]["snapshot_id"]):
            latest[row["match_id"]] = row
    return raw, eligible, sorted(latest.values(), key=lambda r: (r["kickoff"], r["match_id"]))


def rule_variances(row, rule):
    """Return candidate variance or a deliberate undefined negative control."""
    if rule["kind"] == "negative_control":
        # NB r=mu^2/(var-mu) is non-positive for underdispersed data.  Do not
        # manufacture a distribution by clipping it: mark the counterfactual invalid.
        if row["vh"] is None or row["va"] is None:
            return None, None, "missing_variance"
        if row["vh"] <= row["lh"] or row["va"] <= row["la"]:
            return None, None, "invalid_nb_parameter_var_lte_mean"
        return row["vh"], row["va"], None
    vh, va = row["vh"], row["va"]
    if vh is None or va is None:
        return vh, va, None
    gate = rule.get("m", 0)
    if gate and (row["n"] is None or row["n"] < gate):
        return None, None, "gate_n"
    if rule["kind"] == "status_quo":
        return vh, va, None
    phi = rule["phi"]
    if rule["kind"] == "floor":
        return max(vh, phi * row["lh"]), max(va, phi * row["la"]), None
    # In these snapshots n is matches_played, not a persisted venue-variance
    # count.  Refuse the shrinkage sensitivity if that proxy is unavailable.
    if row["nh"] is None or row["na"] is None:
        # Shrinkage cannot be estimated without n.  Preserve the frozen
        # production prediction instead of dropping this fixture from a score.
        return None, None, "fallback_status_quo"
    k = rule["k"]
    return ((row["nh"] * vh + k * phi * row["lh"]) / (row["nh"] + k),
            (row["na"] * va + k * phi * row["la"]) / (row["na"] + k), None)


def calculate(row, rule):
    vh, va, invalid = rule_variances(row, rule)
    if invalid == "fallback_status_quo" or (
        rule["kind"] != "status_quo" and rule["kind"] != "negative_control"
        and (row["vh"] is None or row["va"] is None)
    ):
        return calculate(row, {"name": "A_status_quo", "kind": "status_quo"})
    if invalid:
        return {"invalid": invalid, "used_nb": False}
    if rule["kind"] == "status_quo":
        distribution = row["frozen_distribution"]
        btts = row["frozen_btts_yes"]
        used_nb = vh is not None and va is not None and vh > row["lh"] and va > row["la"]
    else:
        markets = _compute_ensemble_markets(row["lh"], row["la"], vh, va,
            is_cup=row["is_cup"], is_nt=row["is_nt"], n_matches=row["n"], match_league=row["league"])
        distribution = markets["total_distribution"]
        btts = float(markets["p_btts"]["yes"]) / 100.0
        used_nb = "NegBinomial" in markets["model_used"]
    expected, variance = total_moments(distribution)
    total = row["total"]
    return {"invalid": None, "used_nb": used_nb, "distribution": distribution, "btts_yes": btts,
            "total_logloss": -math.log(max(EPS, float(distribution.get(str(total), 0.0)))),
            "total_brier": sum((float(p) - (int(k) == total)) ** 2 for k, p in distribution.items()),
            "z": (total - expected) / math.sqrt(variance) if variance > 0 else None,
            "o25": event_prob(distribution, "over", 2.5), "u35": event_prob(distribution, "under", 3.5),
            "btts_brier": (btts - row["btts"]) ** 2}


def reliability(event_rows):
    bands = ((.50, .55), (.55, .60), (.60, .65), (.65, .70), (.70, .75), (.75, 1.0000001))
    result, chi = [], 0.0
    for lo, hi in bands:
        group = [r for r in event_rows if lo <= r[0] < hi]
        if not group:
            result.append({"band": f"{lo:.2f}-{hi if hi < 1 else '+'}", "n": 0, "mean_pred": None, "hit_rate": None})
            continue
        p, y = mean([r[0] for r in group]), mean([r[1] for r in group])
        denom = max(EPS, p * (1 - p))
        chi += len(group) * (y - p) ** 2 / denom
        result.append({"band": f"{lo:.2f}-{hi if hi < 1 else '+'}", "n": len(group), "mean_pred": p, "hit_rate": y})
    return result, chi / len(event_rows) if event_rows else None


def metrics(outcomes, baseline=None):
    valid = [(r, x) for r, x in outcomes if not x["invalid"]]
    if not valid:
        return {"status": "UNDEFINED", "n": 0, "invalid": dict(Counter(x["invalid"] for _, x in outcomes))}
    zs = [x["z"] for _, x in valid if x["z"] is not None]
    binary = []
    for r, x in valid:
        for p, hit in ((x["o25"], int(r["total"] > 2.5)), (x["u35"], int(r["total"] < 3.5))):
            if p >= .5:
                binary.append((p, hit))
    rel, chi = reliability(binary)
    switched = None
    if baseline:
        switched = {"poisson_to_nb": sum(not b["used_nb"] and x["used_nb"] for (_, b), (_, x) in zip(baseline, outcomes) if not x["invalid"]),
                    "nb_to_poisson": sum(b["used_nb"] and not x["used_nb"] for (_, b), (_, x) in zip(baseline, outcomes) if not x["invalid"])}
    return {"status": "OK", "n": len(valid), "invalid": dict(Counter(x["invalid"] for _, x in outcomes if x["invalid"])),
            "nb_matches": sum(x["used_nb"] for _, x in valid), "switches": switched,
            "total_logloss": mean([x["total_logloss"] for _, x in valid]), "total_brier": mean([x["total_brier"] for _, x in valid]),
            "btts_brier": mean([x["btts_brier"] for _, x in valid]), "z_mean": mean(zs), "z_variance": pvar(zs),
            "pearson_chi2_per_n": chi, "reliability": rel}


def stratified(outcomes, baseline):
    tiers_a = {x.name for x in TIER_A_LEAGUES}
    tiers_b = set(TIER_B_LEAGUES)
    slices = {
        "n_lt_3": lambda r: r["n"] is not None and r["n"] < 3,
        "n_gte_3": lambda r: r["n"] is not None and r["n"] >= 3,
        "tier_a": lambda r: r["league"] in tiers_a,
        "tier_b": lambda r: r["league"] in tiers_b,
        "market_implied_present": lambda r: r["implied_market"],
        "market_implied_absent": lambda r: not r["implied_market"],
    }
    report = {}
    for name, pred in slices.items():
        subset = [(r, x) for r, x in outcomes if pred(r)]
        base = [(r, x) for r, x in baseline if pred(r)]
        mm = metrics(subset, base)
        if mm["status"] == "OK" and base:
            bm = metrics(base)
            mm["delta_vs_status_quo"] = {k: mm[k] - bm[k] for k in ("total_logloss", "total_brier", "btts_brier")}
        report[name] = mm
    return report


def paired_bootstrap(outcomes, baseline, rounds=5000):
    pairs = [(x, b) for (_, x), (_, b) in zip(outcomes, baseline) if not x["invalid"] and not b["invalid"]]
    if len(pairs) < 2:
        return None
    rng, values = random.Random(SEED), {"total_logloss": [], "total_brier": [], "btts_brier": []}
    for _ in range(rounds):
        draw = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        for metric in values:
            values[metric].append(mean([x[metric] - b[metric] for x, b in draw]))
    return {metric: {"delta": mean(xs), "ci95": [sorted(xs)[int(.025 * rounds)], sorted(xs)[int(.975 * rounds) - 1]]} for metric, xs in values.items()}


def rule_grid():
    rules = [{"name": "A_status_quo", "kind": "status_quo"}, {"name": "E_remove_guard_no_floor", "kind": "negative_control"}]
    for phi in (1.00, 1.10, 1.25):
        rules.append({"name": f"B_floor_phi_{phi:.2f}", "kind": "floor", "phi": phi})
        for m in (0, 3, 5, 10):
            rules.append({"name": f"D_floor_phi_{phi:.2f}_m_{m}", "kind": "floor", "phi": phi, "m": m})
    for phi in (1.10, 1.25):
        for k in (0, 3, 8, 20):
            rules.append({"name": f"C_shrink_phi_{phi:.2f}_k_{k}", "kind": "shrink", "phi": phi, "k": k})
            for m in (0, 3, 5, 10):
                rules.append({"name": f"D_shrink_phi_{phi:.2f}_k_{k}_m_{m}", "kind": "shrink", "phi": phi, "k": k, "m": m})
    return rules


def fmt(value, digits=4):
    return "—" if value is None else f"{value:.{digits}f}"


def markdown(report, recommendation):
    rows = [m for m in report["candidates"].values() if m["metrics"]["status"] == "OK"]
    lines = [f"# NB variance-guard walk-forward — {DATE}", "", "## Scope and point-in-time contract", "",
        "All observations are frozen `OuReplaySnapshot` records. The evaluator accepts a row only when `entry_status(match_date, captured_at, captured_at, 'PREMATCH') == 'VALID'`; this invokes `utc_naive` and `wib_naive_to_utc_naive`, so UTC capture time is never compared as a WIB wall clock. One latest valid pre-kickoff snapshot is selected per settled fixture for the independent-fixture score; the 305 raw settled captures are retained only for the stated baseline diagnostic.", "",
        f"- Raw snapshots: {report['coverage']['raw_snapshots']}; settled/lambda-valid captures: {report['coverage']['settled_snapshot_rows']}; independent fixtures: {report['coverage']['selected_fixtures']}.",
        f"- Raw Poisson residual check (305 captures): mean(z)={fmt(report['precheck']['mean_z'])}, var(z)={fmt(report['precheck']['variance_z'])}. This reproduces the supplied target within rounding.",
        "- `n` for C/D is frozen `home_stats/away_stats.matches_played` (the same min-n context production passes), because dedicated `var_goals_*_matches` is absent from these captures. It is a proxy, not proof of each venue-variance sample size.", "",
        "## Candidate results", "", "Scores are lower-is-better. Total Brier is multiclass over the complete total-goals PMF. Reliability pools event forecasts O2.5 and U3.5 at p≥0.50.", "",
        "| candidate | n | P→NB | NB→P | total log-loss | total Brier | BTTS Brier | mean z | var z | χ²/n |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for item in sorted(rows, key=lambda x: x["metrics"]["total_logloss"]):
        m = item["metrics"]; sw = m["switches"] or {}
        lines.append(f"| {item['rule']['name']} | {m['n']} | {sw.get('poisson_to_nb', 0)} | {sw.get('nb_to_poisson', 0)} | {fmt(m['total_logloss'])} | {fmt(m['total_brier'])} | {fmt(m['btts_brier'])} | {fmt(m['z_mean'])} | {fmt(m['z_variance'])} | {fmt(m['pearson_chi2_per_n'])} |")
    neg = report['candidates']['E_remove_guard_no_floor']['metrics']
    lines += ["", "Negative control E is intentionally undefined whenever var≤λ: " + json.dumps(neg.get("invalid"), sort_keys=True) + ". It cannot produce valid NB parameters without an arbitrary clip/floor; it was not silently converted to Poisson.", "",
        "## Recommendation", "", recommendation["text"], "", "Bootstrap (paired, fixture resampling, 5,000 draws; candidate − status quo):", "", "```json", json.dumps(recommendation["bootstrap"], indent=2), "```", "",
        "## Reliability", ""]
    rec_metrics = report['candidates'][recommendation['name']]['metrics']
    lines += ["| band | n | mean predicted | hit rate |", "|---|---:|---:|---:|"]
    for r in rec_metrics.get("reliability", []): lines.append(f"| {r['band']} | {r['n']} | {fmt(r['mean_pred'])} | {fmt(r['hit_rate'])} |")
    lines += ["", "## Discriminative slices", "", "Values are candidate − status quo; `n=0` is reported rather than inferred.", "", "| slice | n | Δ log-loss | Δ total Brier | Δ BTTS Brier |", "|---|---:|---:|---:|---:|"]
    for name, m in report['candidates'][recommendation['name']]['slices'].items():
        d = m.get('delta_vs_status_quo') or {}
        lines.append(f"| {name} | {m.get('n', 0)} | {fmt(d.get('total_logloss'))} | {fmt(d.get('total_brier'))} | {fmt(d.get('btts_brier'))} |")
    lines += ["", "## Coverage and limits", "", f"- Variance both sides: {report['coverage']['variance_both']}/{report['coverage']['selected_fixtures']}; both `matches_played`: {report['coverage']['n_both']}/{report['coverage']['selected_fixtures']}; n distribution: `{json.dumps(report['coverage']['n_distribution'], sort_keys=True)}`.",
        "- This is only 285 unique fixtures (and heavily concentrated in the frozen capture period), while grid search compares many correlated candidates. Bootstrap intervals quantify sampling noise for the selected candidate; they do not correct selection optimism.",
        "- The 305-capture z diagnostic is not 305 independent matches. No claim about stable calibration, profitability, or a Tier A/B difference is warranted for small slices.",
        "- The frozen snapshots lack model-probability persistence for published BTTS predictions; the BTTS score here is the recomputed score-matrix `p_btts.yes`, not an audit of historical published BTTS selection/calibration.",
        "- A later extension should source TeamStatSnapshot/TeamStatValues only with a strict `captured_at < kickoff` check and persisted side-specific variance counts; this run does not fabricate those counts.", "",
        "## Proposed patch (not applied)", "", "The default remains legacy/unchanged. The recommended candidate below is an opt-in environment control with an explicit legacy killswitch; this report does **not** modify production.", "", "```diff", "diff --git a/backend/services/llm_service.py b/backend/services/llm_service.py", "@@", "+_NB_VARIANCE_GUARD_LEGACY = os.environ.get('NB_VARIANCE_GUARD_LEGACY', '1').lower() in ('1', 'true', 'yes')", "+_NB_VARIANCE_FLOOR_PHI = float(os.environ.get('NB_VARIANCE_FLOOR_PHI', '1.10'))", "@@  # immediately after var_home/var_away are resolved", "+if not _NB_VARIANCE_GUARD_LEGACY:", "+    if var_home is not None: var_home = max(var_home, _NB_VARIANCE_FLOOR_PHI * lam_home)", "+    if var_away is not None: var_away = max(var_away, _NB_VARIANCE_FLOOR_PHI * lam_away)", "```", "", "## Reproduce", "", "The evaluator was run read-only against the local `football.db`:", "", "```bash", "./venv/bin/python /tmp/nb_guard_walkforward.py", "```"]
    return "\n".join(lines) + "\n"


def main():
    raw, captures, fixtures = selected_snapshot_rows()
    # Supplied baseline uses all settled frozen captures, not the deduplicated score set.
    zs = []
    for r in captures:
        lam = r['lh'] + r['la']; zs.append((r['total'] - lam) / math.sqrt(lam))
    precheck = {'settled_snapshot_rows': len(captures), 'mean_z': mean(zs), 'variance_z': pvar(zs)}
    if len(captures) != 305 or abs(precheck['mean_z'] - .023) > .006 or abs(precheck['variance_z'] - 1.248) > .012:
        raise SystemExit(f"BASELINE_MISMATCH: {precheck}; refusing to evaluate candidates")
    rules = rule_grid()
    all_outcomes = {}
    for rule in rules:
        all_outcomes[rule['name']] = [(r, calculate(r, rule)) for r in fixtures]
    baseline = all_outcomes['A_status_quo']
    candidates = {}
    for rule in rules:
        outcomes = all_outcomes[rule['name']]
        candidates[rule['name']] = {'rule': rule, 'metrics': metrics(outcomes, baseline if rule['name'] != 'A_status_quo' else None),
                                    'slices': stratified(outcomes, baseline) if rule['kind'] != 'negative_control' else {}}
    valid = [x for x in candidates.values() if x['rule']['kind'] != 'status_quo' and x['metrics']['status'] == 'OK']
    # Pre-specified simple floor is preferred on ties; do not promote a complex shrink rule for a negligible score gain.
    winner = min(valid, key=lambda x: (x['metrics']['total_logloss'], x['metrics']['total_brier'], x['rule']['kind'] != 'floor', x['rule'].get('phi', 99)))
    win_name = winner['rule']['name']; boot = paired_bootstrap(all_outcomes[win_name], baseline)
    base = candidates['A_status_quo']['metrics']; win = winner['metrics']
    recommendation = {'name': win_name, 'bootstrap': boot,
        'text': (f"Recommended shadow-only next rule: `{win_name}`. On {win['n']} fixtures it changes total log-loss by {win['total_logloss']-base['total_logloss']:+.4f}, total Brier by {win['total_brier']-base['total_brier']:+.4f}, and BTTS Brier by {win['btts_brier']-base['btts_brier']:+.4f}. This is not a cutover recommendation: keep `NB_VARIANCE_GUARD_LEGACY=1` as default until a preregistered forward sample with persisted variance-side n is available.")}
    coverage = {'raw_snapshots': raw, 'settled_snapshot_rows': len(captures), 'selected_fixtures': len(fixtures),
                'variance_both': sum(r['vh'] is not None and r['va'] is not None for r in fixtures),
                'n_both': sum(r['nh'] is not None and r['na'] is not None for r in fixtures),
                'n_distribution': dict(sorted(Counter(r['n'] for r in fixtures if r['n'] is not None).items()))}
    report = {'experiment': 'nb_guard_walkforward_20261015', 'database_contract': 'immutable OuReplaySnapshot; latest VALID pre-kickoff capture per settled fixture',
              'time_contract': 'entry_status + utc_naive + wib_naive_to_utc_naive', 'precheck': precheck, 'coverage': coverage,
              'candidate_grid': rules, 'candidates': candidates, 'recommendation': recommendation}
    ROOT.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    MD_PATH.write_text(markdown(report, recommendation))
    print(json.dumps({'json': str(JSON_PATH), 'markdown': str(MD_PATH), 'recommendation': win_name, 'fixtures': len(fixtures)}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        import traceback
        Path('/tmp/nb_guard_walkforward.error.txt').write_text(traceback.format_exc())
        raise
