"""
Phase A: Offline direction simulation on 1228-match backtest data.
No LLM calls, no DB access — pure in-memory analysis of backtest_llm_results.json.

Tests 4 strategies across 4 scenarios to validate Framework B direction accuracy
and determine if Scenario C override is worthwhile.

Usage: venv/bin/python -u validate_fwb_phase_a.py
"""
import json
import math
from collections import defaultdict

RESULTS_FILE = "backtest_llm_results.json"


def wilson_ci(correct: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval (95% CI)."""
    if total == 0:
        return (0.0, 0.0)
    p = correct / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return (max(0, centre - spread), min(1, centre + spread))


def classify_scenario(llm: str, poisson: str) -> str:
    if llm == poisson:
        return "AGREE"
    if llm == "Draw" and poisson == "Away":
        return "SCENARIO_D"
    if llm == "Draw" and poisson == "Home":
        return "SCENARIO_C"
    # LLM != Poisson, both are Home/Away (or other disagree combos)
    return "DISAGREE_HA"


def strategy_pick(strategy: str, llm: str, poisson: str, scenario: str) -> str:
    """Return 1x2 pick for a given strategy."""
    if strategy == "poisson_only":
        return poisson
    elif strategy == "pure_llm":
        return llm
    elif strategy == "framework_b":
        if scenario == "SCENARIO_D":
            return "Away"  # override
        return llm  # trust LLM in all other cases
    elif strategy == "fwb_scenC":
        if scenario == "SCENARIO_D":
            return "Away"
        if scenario == "SCENARIO_C":
            return "Home"  # override
        return llm
    return llm


def main():
    with open(RESULTS_FILE) as f:
        data = json.load(f)

    results = data["results"]
    n = len(results)
    print(f"\n{'='*80}")
    print(f"  PHASE A: OFFLINE DIRECTION SIMULATION — {n} matches")
    print(f"{'='*80}\n")

    # ── Classify scenarios ──
    scenarios = defaultdict(list)
    for r in results:
        if not r["llm"] or r["llm"] == "n/a":
            continue
        sc = classify_scenario(r["llm"], r["poisson"])
        r["_scenario"] = sc
        scenarios[sc].append(r)

    total_classified = sum(len(v) for v in scenarios.values())
    print(f"  Scenario distribution (n={total_classified}):")
    for sc in ["AGREE", "SCENARIO_D", "SCENARIO_C", "DISAGREE_HA"]:
        rows = scenarios[sc]
        print(f"    {sc:<15} n={len(rows):>4} ({len(rows)/total_classified*100:.1f}%)")
    print()

    # ── Strategy accuracy: overall ──
    strategies = ["poisson_only", "pure_llm", "framework_b", "fwb_scenC"]
    strategy_labels = {
        "poisson_only": "Poisson-only",
        "pure_llm": "Pure LLM",
        "framework_b": "Framework B (current)",
        "fwb_scenC": "FwB + Scenario C override",
    }

    print(f"  {'Strategy':<30} {'Correct':>8} {'Total':>6} {'Acc':>7}  {'95% CI':>16}")
    print(f"  {'─'*72}")

    strategy_results = {}
    for strat in strategies:
        correct = 0
        total = 0
        for r in results:
            if not r["llm"] or r["llm"] == "n/a":
                continue
            sc = r.get("_scenario", "")
            pick = strategy_pick(strat, r["llm"], r["poisson"], sc)
            if pick == r["actual"]:
                correct += 1
            total += 1
        lo, hi = wilson_ci(correct, total)
        pct = correct / total * 100 if total else 0
        strategy_results[strat] = {"correct": correct, "total": total, "pct": pct}
        print(f"  {strategy_labels[strat]:<30} {correct:>8}/{total:<6} {pct:>6.1f}%  [{lo*100:5.1f}%, {hi*100:5.1f}%]")

    # Delta vs Poisson
    poi = strategy_results["poisson_only"]
    print(f"\n  Delta vs Poisson-only:")
    for strat in strategies[1:]:
        s = strategy_results[strat]
        delta = s["correct"] - poi["correct"]
        sign = "+" if delta > 0 else ""
        print(f"    {strategy_labels[strat]:<30} {sign}{delta} matches ({sign}{s['pct']-poi['pct']:.1f}pp)")

    # ── Per-scenario accuracy ──
    print(f"\n\n{'─'*80}")
    print(f"  PER-SCENARIO ACCURACY")
    print(f"{'─'*80}\n")

    for sc in ["AGREE", "SCENARIO_D", "SCENARIO_C", "DISAGREE_HA"]:
        rows = scenarios[sc]
        if not rows:
            continue
        print(f"  {sc} (n={len(rows)}):")
        print(f"    {'Strategy':<30} {'Correct':>8} {'Acc':>7}  {'95% CI':>16}")
        for strat in strategies:
            correct = sum(
                1 for r in rows
                if strategy_pick(strat, r["llm"], r["poisson"], sc) == r["actual"]
            )
            total = len(rows)
            lo, hi = wilson_ci(correct, total)
            pct = correct / total * 100
            print(f"    {strategy_labels[strat]:<30} {correct:>5}/{total:<5} {pct:>6.1f}%  [{lo*100:5.1f}%, {hi*100:5.1f}%]")
        print()

    # ── Scenario C per-league breakdown ──
    print(f"\n{'─'*80}")
    print(f"  SCENARIO C DEEP DIVE (LLM=Draw + Poi=Home)")
    print(f"{'─'*80}\n")

    sc_c = scenarios["SCENARIO_C"]
    league_groups = defaultdict(list)
    for r in sc_c:
        league_groups[r["league"]].append(r)

    print(f"  {'League':<35} {'n':>4} {'LLM(Draw)':>10} {'Poi(Home)':>10} {'Actual Draw%':>12}")
    print(f"  {'─'*75}")

    for league, rows in sorted(league_groups.items(), key=lambda x: -len(x[1])):
        n_lg = len(rows)
        llm_c = sum(1 for r in rows if r["actual"] == "Draw")
        poi_c = sum(1 for r in rows if r["actual"] == "Home")
        draw_pct = sum(1 for r in rows if r["actual"] == "Draw") / n_lg * 100
        llm_lo, llm_hi = wilson_ci(llm_c, n_lg)
        poi_lo, poi_hi = wilson_ci(poi_c, n_lg)
        winner = "LLM" if llm_c > poi_c else "POI" if poi_c > llm_c else "TIE"
        print(
            f"  {league:<35} {n_lg:>4} "
            f"{llm_c:>3}/{n_lg} ({llm_c/n_lg*100:4.0f}%) "
            f"{poi_c:>3}/{n_lg} ({poi_c/n_lg*100:4.0f}%) "
            f"{draw_pct:>5.0f}%  ← {winner}"
        )

    # Aggregate Scenario C
    total_c = len(sc_c)
    llm_c_total = sum(1 for r in sc_c if r["actual"] == "Draw")
    poi_c_total = sum(1 for r in sc_c if r["actual"] == "Home")
    away_c_total = sum(1 for r in sc_c if r["actual"] == "Away")
    print(f"\n  Aggregate: n={total_c}")
    print(f"    LLM picks Draw → correct {llm_c_total}/{total_c} ({llm_c_total/total_c*100:.1f}%)")
    print(f"    Poi picks Home → correct {poi_c_total}/{total_c} ({poi_c_total/total_c*100:.1f}%)")
    print(f"    Actual Away (both wrong)  {away_c_total}/{total_c} ({away_c_total/total_c*100:.1f}%)")
    lo_l, hi_l = wilson_ci(llm_c_total, total_c)
    lo_p, hi_p = wilson_ci(poi_c_total, total_c)
    print(f"    LLM 95% CI: [{lo_l*100:.1f}%, {hi_l*100:.1f}%]")
    print(f"    Poi 95% CI: [{lo_p*100:.1f}%, {hi_p*100:.1f}%]")
    overlap = lo_l < hi_p and lo_p < hi_l
    print(f"    CI overlap: {'YES — insufficient evidence for override' if overlap else 'NO — significant difference'}")

    # ── Per-league overall accuracy ──
    print(f"\n\n{'─'*80}")
    print(f"  PER-LEAGUE ACCURACY (Framework B vs Poisson-only)")
    print(f"{'─'*80}\n")

    league_all = defaultdict(list)
    for r in results:
        if r["llm"] and r["llm"] != "n/a":
            league_all[r["league"]].append(r)

    print(f"  {'League':<35} {'n':>4} {'FwB':>8} {'Poisson':>8} {'Delta':>7}")
    print(f"  {'─'*65}")

    total_fwb = 0
    total_poi = 0
    total_n = 0
    for league, rows in sorted(league_all.items(), key=lambda x: -len(x[1])):
        n_lg = len(rows)
        fwb_c = sum(
            1 for r in rows
            if strategy_pick("framework_b", r["llm"], r["poisson"], r.get("_scenario", "")) == r["actual"]
        )
        poi_c = sum(1 for r in rows if r["poisson"] == r["actual"])
        delta = fwb_c - poi_c
        sign = "+" if delta > 0 else ""
        total_fwb += fwb_c
        total_poi += poi_c
        total_n += n_lg
        print(
            f"  {league:<35} {n_lg:>4} "
            f"{fwb_c:>4} ({fwb_c/n_lg*100:4.1f}%) "
            f"{poi_c:>4} ({poi_c/n_lg*100:4.1f}%) "
            f"{sign}{delta:>3} ({sign}{(fwb_c-poi_c)/n_lg*100:.1f}pp)"
        )

    delta_t = total_fwb - total_poi
    sign_t = "+" if delta_t > 0 else ""
    print(f"  {'─'*65}")
    print(
        f"  {'TOTAL':<35} {total_n:>4} "
        f"{total_fwb:>4} ({total_fwb/total_n*100:4.1f}%) "
        f"{total_poi:>4} ({total_poi/total_n*100:4.1f}%) "
        f"{sign_t}{delta_t:>3} ({sign_t}{(total_fwb-total_poi)/total_n*100:.1f}pp)"
    )

    # ── Actual result distribution ──
    print(f"\n\n{'─'*80}")
    print(f"  ACTUAL RESULT DISTRIBUTION")
    print(f"{'─'*80}\n")

    actual_dist = defaultdict(int)
    for r in results:
        actual_dist[r["actual"]] += 1
    for outcome in ["Home", "Draw", "Away"]:
        c = actual_dist[outcome]
        print(f"  {outcome:<8} {c:>4} ({c/n*100:.1f}%)")

    # LLM draw detection
    llm_draws = [r for r in results if r.get("llm") == "Draw"]
    draw_correct = sum(1 for r in llm_draws if r["actual"] == "Draw")
    print(f"\n  LLM Draw detection: {draw_correct}/{len(llm_draws)} picks correct ({draw_correct/len(llm_draws)*100:.1f}%)" if llm_draws else "")
    print(f"  Actual draws total: {actual_dist['Draw']}/{n} ({actual_dist['Draw']/n*100:.1f}%)")
    draw_recall = draw_correct / actual_dist["Draw"] * 100 if actual_dist["Draw"] else 0
    print(f"  Draw recall: {draw_correct}/{actual_dist['Draw']} ({draw_recall:.1f}%)")

    print(f"\n{'='*80}")
    print(f"  PHASE A COMPLETE")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
