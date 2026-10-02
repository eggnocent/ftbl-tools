"""Read-only decomposition of frozen total-goals probabilities and lambda error."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "football.db"
OUT = ROOT / "reports/diagnostics/ou_lambda_decomposition_20261002.json"


def poisson_over(lam, line):
    cutoff = int(line)
    return 1 - math.exp(-lam) * sum(lam ** k / math.factorial(k) for k in range(cutoff + 1))


def implied_lambda(p_over, line):
    lo, hi = 0.0, 15.0
    for _ in range(70):
        mid = (lo + hi) / 2
        if poisson_over(mid, line) < p_over:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def avg(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def ci(values):
    values = list(values)
    if len(values) < 2:
        return None
    rng = random.Random(20261002)
    estimates = sorted(avg(rng.choices(values, k=len(values))) for _ in range(5000))
    return [estimates[124], estimates[4874]]


def instant(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def quote(odds, line, captured, kickoff):
    for item in (odds or {}).get("totals_lines") or []:
        if abs(float(item.get("line") or 0) - line) <= 1e-6:
            observed_raw = item.get("fetched_at")
            if not observed_raw:
                continue
            observed = instant(observed_raw)
            if observed > captured or observed >= kickoff or captured >= kickoff:
                continue
            if str(item.get("market_state") or "").upper() == "LIVE":
                continue
            po, pu = item.get("implied_over"), item.get("implied_under")
            if po and pu:
                return float(po), float(pu)
    return None


def metrics(rows):
    if not rows:
        return {"n": 0}
    y = [r["over"] for r in rows]
    prod = [(r["prod_p"] - outcome) ** 2 for r, outcome in zip(rows, y)]
    pure = [(r["poisson_p"] - outcome) ** 2 for r, outcome in zip(rows, y)]
    market = [(r["market_p"] - outcome) ** 2 for r, outcome in zip(rows, y)]
    lambda_sq = [(r["lambda_sum"] - r["total"]) ** 2 for r in rows]
    market_lambda_sq = [(r["market_lambda"] - r["total"]) ** 2 for r in rows]
    def loss(p, outcome):
        p = min(1 - 1e-12, max(1e-12, p))
        return -(outcome * math.log(p) + (1 - outcome) * math.log1p(-p))
    return {"n": len(rows), "actual_over_rate": avg(y),
            "production_over_rate": avg(r["prod_p"] for r in rows),
            "poisson_over_rate": avg(r["poisson_p"] for r in rows),
            "market_over_rate": avg(r["market_p"] for r in rows),
            "production_brier": avg(prod), "pure_poisson_brier": avg(pure),
            "market_brier": avg(market),
            "production_logloss": avg(loss(r["prod_p"], r["over"]) for r in rows),
            "pure_poisson_logloss": avg(loss(r["poisson_p"], r["over"]) for r in rows),
            "market_logloss": avg(loss(r["market_p"], r["over"]) for r in rows),
            "production_minus_poisson_brier_ci95": ci(a - b for a, b in zip(prod, pure)),
            "poisson_minus_market_brier_ci95": ci(a - b for a, b in zip(pure, market)),
            "production_minus_market_brier_ci95": ci(a - b for a, b in zip(prod, market)),
            "mean_lambda": avg(r["lambda_sum"] for r in rows),
            "mean_market_implied_lambda": avg(r["market_lambda"] for r in rows),
            "mean_actual_total": avg(r["total"] for r in rows),
            "lambda_goal_mse": avg(lambda_sq),
            "market_lambda_goal_mse": avg(market_lambda_sq),
            "lambda_minus_market_goal_mse_ci95": ci(a-b for a,b in zip(lambda_sq, market_lambda_sq)),
            "lambda_minus_actual": avg(r["lambda_sum"] - r["total"] for r in rows),
            "lambda_minus_market": avg(r["lambda_sum"] - r["market_lambda"] for r in rows),
            "lambda_minus_market_ci95": ci(r["lambda_sum"] - r["market_lambda"] for r in rows),
            "absolute_lambda_minus_market": avg(abs(r["lambda_sum"] - r["market_lambda"]) for r in rows)}


def main():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    metadata = list(db.execute("""SELECT s.id, s.match_id, s.captured_at,
        m.match_date, m.status, m.home_score, m.away_score, m.league
        FROM ou_replay_snapshots s JOIN matches m ON m.id=s.match_id"""))
    metadata.sort(key=lambda r: (r["captured_at"], r["id"]))
    fixture_meta = {}
    first_meta = {}
    seen = set()
    for item in metadata:
        captured = instant(item["captured_at"])
        kickoff = instant(item["match_date"]) - timedelta(hours=7)
        if item["match_id"] in seen or captured >= kickoff:
            continue
        seen.add(item["match_id"])
        first_meta[item["id"]] = dict(item)
        if item["status"] == "finished" and item["home_score"] is not None and item["away_score"] is not None:
            fixture_meta[item["id"]] = dict(item)
    capture_version_counts = Counter()
    for snapshot_id in first_meta:
        frozen = json.loads(db.execute("SELECT payload FROM ou_replay_snapshots WHERE id=?", (snapshot_id,)).fetchone()[0])
        version = frozen.get("versions") or {}
        key = ':'.join(str(version.get(k) or "")[:8] for k in
                       ("code_hash", "config_hash", "artifact_hash"))
        capture_version_counts[key] += 1
    rows = []
    source_counts = Counter()
    nb_fallback_reasons = Counter()
    lambda_sources = Counter()
    for snapshot_id, meta in fixture_meta.items():
        payload = json.loads(db.execute("SELECT payload FROM ou_replay_snapshots WHERE id=?", (snapshot_id,)).fetchone()[0])
        z = (payload.get("selector_inputs") or {}).get("poisson_data") or {}
        dist = z.get("total_distribution") or {}
        odds = (payload.get("selector_inputs") or {}).get("market_odds") or {}
        if not dist:
            continue
        total = meta["home_score"] + meta["away_score"]
        lam_sum = float(z["lambda_home"]) + float(z["lambda_away"])
        distribution_mean = sum(int(k) * float(p) for k, p in dist.items())
        source_counts[str(z.get("model_used"))] += 1
        var_h, var_a = z.get("var_home"), z.get("var_away")
        n_matches = (z.get("offeff_pit_v1") or {}).get("n_matches_for_variance")
        if var_h is None or var_a is None:
            nb_fallback_reasons["variance_missing"] += 1
        elif float(var_h) <= float(z["lambda_home"]) or float(var_a) <= float(z["lambda_away"]):
            nb_fallback_reasons["variance_not_both_above_lambda"] += 1
        elif n_matches is not None and n_matches < 10:
            nb_fallback_reasons["fewer_than_10_matches"] += 1
        else:
            nb_fallback_reasons["nb_eligible"] += 1
        upstream = z.get("_ou_upstream_inputs") or {}
        side_sources = []
        side_quality = []
        for side in ("home", "away"):
            stats = upstream.get(f"{side}_stats") or {}
            side_sources.append(next((key for key in ("adj_lambda", "_player_module_fallback_lambda",
                                                     f"xg_{side}_pm", "xg_per_match")
                                      if stats.get(key) is not None), "default"))
            blend = stats.get("seasonal_blend") or {}
            recent = blend.get("recent_xg") or {}
            side_quality.append({
                "stats_source": stats.get("stats_source"),
                "matches_played": stats.get("matches_played"),
                "current_xg_matches": stats.get("_current_xg_matches"),
                "venue_xg_matches": recent.get(f"{side}_matches"),
                "venue_xg_blend_source": (blend.get("metrics") or {}).get(f"xg_{side}_pm"),
                "prior_xg_source": (blend.get("prior_xg") or {}).get("source"),
                "prior_xg_estimated": (blend.get("prior_xg") or {}).get("estimated"),
                "goals_for_pm": stats.get("avg_goals_for"),
                "xg_pm": stats.get("xg_per_match"),
                "venue_xg_pm": stats.get(f"xg_{side}_pm"),
            })
        lambda_sources["/".join(side_sources)] += 1
        versions = payload.get("versions") or {}
        version_key = ':'.join(str(versions.get(k) or "")[:8] for k in
                               ("code_hash", "config_hash", "artifact_hash"))
        for line in (2.5, 3.5):
            q = quote(odds, line, instant(meta["captured_at"]), instant(meta["match_date"]) - timedelta(hours=7))
            if q is None:
                continue
            prod_p = sum(float(p) for k, p in dist.items() if int(k) > line)
            rows.append({"snapshot_id": snapshot_id, "match_id": meta["match_id"],
                         "date": meta["captured_at"][:10],
                         "league": meta["league"], "line": line,
                         "best_bet_ou": ((payload.get("published") or {}).get("best_bet") or {}).get("market") == "over_under",
                         "model_used": z.get("model_used"),
                         "version_key": version_key,
                         "code_hash": versions.get("code_hash"),
                         "config_hash": versions.get("config_hash"),
                         "artifact_hash": versions.get("artifact_hash"),
                         "lambda_source": "/".join(side_sources),
                         "side_quality": side_quality,
                         "lambda_sum": lam_sum, "distribution_mean": distribution_mean,
                         "market_lambda": implied_lambda(q[0], line),
                         "total": total, "over": int(total > line),
                         "prod_p": prod_p, "poisson_p": poisson_over(lam_sum, line),
                         "market_p": q[0], "market_under_p": q[1],
                         "variance_home": z.get("var_home"), "variance_away": z.get("var_away")})
    db.close()
    groups = {}
    for name, keyfn in (("line", lambda r: str(r["line"])),
                        ("model_used", lambda r: r["model_used"]),
                        ("period", lambda r: "train" if r["date"] < "2026-09-20" else "holdout"),
                        ("version", lambda r: r["version_key"]),
                        ("best_bet_ou", lambda r: str(r["best_bet_ou"])),
                        ("league", lambda r: r["league"]),
                        ("lambda_disagreement", lambda r: "model_lower_by_0.3+" if r["lambda_sum"] - r["market_lambda"] < -.3 else
                         "within_0.3" if r["lambda_sum"] - r["market_lambda"] <= .3 else "model_higher_by_0.3+")):
        buckets = defaultdict(list)
        for row in rows:
            buckets[str(keyfn(row))].append(row)
        groups[name] = {key: metrics(value) for key, value in buckets.items() if len(value) >= (10 if name == "league" else 1)}
    paired = defaultdict(dict)
    for row in rows:
        paired[row["snapshot_id"]][row["line"]] = row
    pairs = [v for v in paired.values() if 2.5 in v and 3.5 in v]
    version_monitor = {}
    by_version = defaultdict(list)
    for row in rows:
        if row["line"] == 2.5:
            by_version[row["version_key"]].append(row)
    for key, cohort in by_version.items():
        dates = sorted({r["date"] for r in cohort})
        cohort_metrics = metrics(cohort)
        version_monitor[key] = {
            "first_prematch_snapshots": capture_version_counts[key],
            "finished_exact_2_5": len(cohort), "capture_dates": dates,
            "monitor_ready_100_fixtures_8_dates": len(cohort) >= 100 and len(dates) >= 8,
            "production_minus_market_brier": cohort_metrics["production_brier"] - cohort_metrics["market_brier"],
            "absolute_lambda_minus_market": avg(abs(r["lambda_sum"] - r["market_lambda"]) for r in cohort),
            "large_lambda_disagreement_ge_0_75": sum(abs(r["lambda_sum"] - r["market_lambda"]) >= .75 for r in cohort),
            "thin_venue_xg_either_side": sum(any((q.get("venue_xg_matches") is not None and q["venue_xg_matches"] < 3
                                                   and q.get("venue_xg_blend_source") in ("current_only", "blended"))
                                               for q in r["side_quality"]) for r in cohort),
        }
    for key, count in capture_version_counts.items():
        version_monitor.setdefault(key, {"first_prematch_snapshots": count,
                                         "finished_exact_2_5": 0, "capture_dates": [],
                                         "monitor_ready_100_fixtures_8_dates": False})
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from backend.services.ou_replay_service import identity
        local = identity()
        local_key = ':'.join(local[k][:8] for k in ("code_hash", "config_hash", "artifact_hash"))
        local_runtime = {"version_key": local_key,
                         "matching_first_prematch_snapshots": capture_version_counts[local_key],
                         "matching_finished_exact_2_5": len(by_version.get(local_key, [])),
                         "status": ("HAS_SETTLED_EVIDENCE" if by_version.get(local_key) else
                                    "AWAITING_SETTLEMENT" if capture_version_counts[local_key] else
                                    "AWAITING_CAPTURE")}
    except ImportError:
        local_runtime = {"status": "RUNTIME_IDENTITY_UNAVAILABLE_IN_PYTHON_ENV"}
    result = {"method": "Frozen first prematch snapshots; selected raw total-goals distribution vs pure Poisson(lambda_home+lambda_away) vs exact de-vig market quote. Implied market lambda is a Poisson inversion for diagnostic only.",
              "source_counts": dict(source_counts),
              "nb_fallback_reasons": dict(nb_fallback_reasons),
              "lambda_input_sources": dict(lambda_sources),
              "all_quoted_lines": metrics(rows),
              "version_monitor": version_monitor, "local_runtime": local_runtime,
              "largest_lambda_disagreements_2_5": [
                  {"snapshot_id": r["snapshot_id"], "match_id": r["match_id"],
                   "date": r["date"], "league": r["league"], "version_key": r["version_key"],
                   "lambda_sum": r["lambda_sum"], "market_lambda_proxy": r["market_lambda"],
                   "actual_total": r["total"], "lambda_source": r["lambda_source"],
                   "side_quality": r["side_quality"]}
                  for r in sorted((r for r in rows if r["line"] == 2.5),
                                  key=lambda r: abs(r["lambda_sum"] - r["market_lambda"]),
                                  reverse=True)[:20]],
              "groups": groups,
              "paired_2_5_3_5": {"n": len(pairs),
                                  "production_curve_gap": avg((v[3.5]["prod_p"] - v[3.5]["market_p"]) - (v[2.5]["prod_p"] - v[2.5]["market_p"]) for v in pairs),
                                  "market_lambda_3_5_minus_2_5": avg(v[3.5]["market_lambda"] - v[2.5]["market_lambda"] for v in pairs),
                                  "production_lambda_mean_rounding_max": max(abs(v[2.5]["distribution_mean"] - v[2.5]["lambda_sum"]) for v in pairs) if pairs else None},
              "rows": rows,
              "limitations": "Pure Poisson holds the frozen lambda fixed and removes NB dispersion; this is an ablation, not a deployable counterfactual. Market-implied lambda assumes a Poisson total and is only a one-number intensity proxy. Several code/config versions are pooled."}
    OUT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"report": str(OUT), "sources": result["source_counts"],
                      "quoted_contracts": len(rows), "paired_lines": len(pairs),
                      "local_runtime": local_runtime,
                      "version_cohorts": len(version_monitor),
                      "brier": {k: result["all_quoted_lines"][k] for k in
                                ("production_brier", "pure_poisson_brier", "market_brier")}}, indent=2))


if __name__ == "__main__":
    main()
