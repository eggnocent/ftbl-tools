"""Stage-local read-only audit of captured O/U goal-intensity adjustments."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import random
import sqlite3

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "football.db"
INPUT = ROOT / "reports/diagnostics/ou_lambda_decomposition_20261002.json"
OUT = ROOT / "reports/diagnostics/ou_lambda_stages_20261002.json"


def number(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def pair(source, home, away):
    if not isinstance(source, dict):
        return None
    h, a = number(source.get(home)), number(source.get(away))
    return (h, a) if h is not None and a is not None else None


def over25(pair_):
    lam = sum(pair_)
    return 1 - math.exp(-lam) * (1 + lam + lam * lam / 2)


def avg(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def ci(values):
    values = list(values)
    if len(values) < 2:
        return None
    rng = random.Random(20261002)
    samples = sorted(avg(rng.choices(values, k=len(values))) for _ in range(5000))
    return [samples[124], samples[4874]]


def summarize(rows):
    if not rows:
        return {"n": 0}
    before = [(r["p_before"] - r["actual"]) ** 2 for r in rows]
    after = [(r["p_after"] - r["actual"]) ** 2 for r in rows]
    diffs = [a - b for a, b in zip(after, before)]
    return {"n": len(rows), "before_brier": avg(before), "after_brier": avg(after),
            "after_minus_before_brier": avg(diffs),
            "after_minus_before_brier_ci95": ci(diffs),
            "mean_lambda_delta": avg(r["lambda_after"] - r["lambda_before"] for r in rows),
            "mean_abs_lambda_delta": avg(abs(r["lambda_after"] - r["lambda_before"]) for r in rows),
            "before_market_abs_gap": avg(abs(r["lambda_before"] - r["market_lambda"]) for r in rows),
            "after_market_abs_gap": avg(abs(r["lambda_after"] - r["market_lambda"]) for r in rows)}


def main():
    refs = {r["snapshot_id"]: r for r in json.loads(INPUT.read_text())["rows"] if r["line"] == 2.5}
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    stages = defaultdict(list)
    integrity = Counter()
    facts = []
    for sid, ref in refs.items():
        payload = json.loads(db.execute("SELECT payload FROM ou_replay_snapshots WHERE id=?", (sid,)).fetchone()[0])
        z = (payload.get("selector_inputs") or {}).get("poisson_data") or {}
        off = z.get("offeff_pit_v1") or {}
        l5def = z.get("l5_def") or {}
        raw = pair(off, "pre_offeff_lambda_home", "pre_offeff_lambda_away")
        post_off = pair(off, "post_offeff_lambda_home", "post_offeff_lambda_away")
        pre_def = pair(l5def, "lam_home_before", "lam_away_before")
        post_def = pair(l5def, "lam_home_after", "lam_away_after")
        pre_match = pair(z.get("pre_match_state_lambda"), "home", "away")
        final = pair(z, "lambda_home", "lambda_away")
        route = (("offeff", raw, post_off),
                 ("l5_attack", post_off, pre_def),
                 ("l5_defense", pre_def, post_def),
                 ("ratings_nt", post_def, pre_match),
                 ("published_lambda_rounding", pre_match, final))
        if pre_def and post_def and abs(sum(post_def) - sum(pre_match or post_def)) > 1.0:
            integrity["large_ratings_step"] += 1
        if final and abs(sum(final) - ref["lambda_sum"]) > 0.011:
            integrity["final_lambda_mismatch"] += 1
        for name, before, after in route:
            if before is None or after is None:
                integrity[f"{name}_missing"] += 1
                continue
            delta = sum(after) - sum(before)
            if abs(delta) <= .005:
                continue
            item = {"id": sid, "date": ref["date"], "league": ref["league"],
                    "stage": name, "model_used": ref["model_used"],
                    "actual": ref["over"], "market_lambda": ref["market_lambda"],
                    "lambda_before": sum(before), "lambda_after": sum(after),
                    "p_before": over25(before), "p_after": over25(after),
                    "bb_ou": ref["best_bet_ou"]}
            stages[name].append(item)
        facts.append({"id": sid, "date": ref["date"], "league": ref["league"],
                      "offeff_home_applied": bool((off.get("home") or {}).get("current_factor_applied")),
                      "offeff_away_applied": bool((off.get("away") or {}).get("current_factor_applied")),
                      "dc_guard_mode": (z.get("dc_guard") or {}).get("mode"),
                      "dc_guard_used": bool((z.get("dc_guard") or {}).get("used_guarded")),
                      "model_used": ref["model_used"]})
    db.close()
    results = {}
    for name, rows in stages.items():
        results[name] = {"all_changed": summarize(rows),
                         "train": summarize([r for r in rows if r["date"] < "2026-09-20"]),
                         "holdout": summarize([r for r in rows if r["date"] >= "2026-09-20"]),
                         "bb_ou": summarize([r for r in rows if r["bb_ou"]]),
                         "rows": rows}
    result = {"method": "Stage-local pure-Poisson O2.5 Brier on frozen captured lambda pairs. Only snapshots where stage changes lambda_sum by >0.005. This does not replay downstream transformations or selection.",
              "fixtures": len(refs), "integrity": dict(integrity),
              "facts": {"offeff_any_applied": sum(f["offeff_home_applied"] or f["offeff_away_applied"] for f in facts),
                        "dc_guard_used": sum(f["dc_guard_used"] for f in facts),
                        "model_used": dict(Counter(f["model_used"] for f in facts))},
              "stages": results,
              "caveat": "Exploratory multiple stage comparisons across mixed versions; confidence intervals are unadjusted. A step's local score change is not its causal effect on final policy."}
    OUT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"report": str(OUT), "fixtures": len(refs), "integrity": dict(integrity),
                      "stages": {name: {k: value["all_changed"][k] for k in
                                        ("n", "after_minus_before_brier", "mean_lambda_delta")}
                                 for name, value in results.items()}}, indent=2))


if __name__ == "__main__":
    main()
