"""Read-only O/U EV diagnosis and chronological market-shrink shadow replay.

Usage: python3 reports/diagnostics/audit_ou_ev_shadow_20261002.py
Uses the first prematch replay per fixture and the exact frozen 1xBet quote.
The holdout is fixed at 2026-09-20; reruns never refit it on later results.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
import sqlite3

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "football.db"
OUT = ROOT / "reports/diagnostics/ou_ev_shadow_20261002.json"
CUTOFF = "2026-09-20"
WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
SHADOW_WEIGHT = 0.0  # frozen after train fit; never refit from holdout or future results


def instant(value):
    value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def avg(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def ci(values, seed=20261002):
    values = list(values)
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    estimates = sorted(avg(rng.choices(values, k=len(values))) for _ in range(5000))
    return [estimates[124], estimates[4874]]


def day_ci(rows, values, seed=20261002):
    blocks = defaultdict(list)
    for row, value in zip(rows, values):
        blocks[row["date"]].append(value)
    if len(blocks) < 2:
        return None
    rng = random.Random(seed)
    days = list(blocks)
    estimates = []
    for _ in range(5000):
        sample = [v for day in rng.choices(days, k=len(days)) for v in blocks[day]]
        estimates.append(avg(sample))
    estimates.sort()
    return [estimates[124], estimates[4874]]


def market_quote(odds, line, direction, captured, kickoff):
    for item in (odds or {}).get("totals_lines") or []:
        if abs(float(item.get("line") or 0) - line) > 1e-6:
            continue
        stamp = item.get("fetched_at")
        if not stamp:
            continue
        observed = instant(stamp)
        if observed > captured or observed >= kickoff or captured >= kickoff:
            continue
        if str(item.get("market_state") or "").upper() == "LIVE":
            continue
        odds_key = "over" if direction == "Over" else "under"
        implied_key = "implied_over" if direction == "Over" else "implied_under"
        if item.get(odds_key) and item.get(implied_key):
            return float(item[odds_key]), float(item[implied_key])
    return None


def score(prob, actual):
    prob = min(1 - 1e-12, max(1e-12, prob))
    return {"brier": (prob - actual) ** 2,
            "logloss": -(actual * math.log(prob) + (1 - actual) * math.log1p(-prob))}


def summary(rows):
    if not rows:
        return {"n": 0}
    gaps = [r["pnl"] - r["expected_ev"] for r in rows]
    brier_delta = [r["model_brier"] - r["market_brier"] for r in rows]
    return {"n": len(rows), "roi": avg(r["pnl"] for r in rows),
            "roi_ci95": ci(r["pnl"] for r in rows),
            "roi_day_ci95": day_ci(rows, [r["pnl"] for r in rows]),
            "expected_ev": avg(r["expected_ev"] for r in rows),
            "realized_minus_expected": avg(gaps),
            "gap_ci95": ci(gaps),
            "model_brier": avg(r["model_brier"] for r in rows),
            "market_brier": avg(r["market_brier"] for r in rows),
            "model_minus_market_brier_ci95": ci(brier_delta),
            "model_minus_market_brier_day_ci95": day_ci(rows, brier_delta),
            "model_logloss": avg(r["model_logloss"] for r in rows),
            "market_logloss": avg(r["market_logloss"] for r in rows),
            "mean_model_minus_market_pp": 100 * avg(r["model_p"] - r["market_p"] for r in rows)}


def main():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    metadata = list(db.execute("""SELECT s.id, s.match_id, s.captured_at,
        m.match_date, m.status, m.home_score, m.away_score, m.league
        FROM ou_replay_snapshots s JOIN matches m ON s.match_id=m.id"""))
    metadata.sort(key=lambda r: (r["captured_at"], r["id"]))
    first = []
    seen = set()
    for item in metadata:
        kickoff = instant(item["match_date"]) - timedelta(hours=7)
        captured = instant(item["captured_at"])
        if item["match_id"] in seen or captured >= kickoff:
            continue
        seen.add(item["match_id"])
        first.append((item, captured, kickoff))
    evidence = {r["replay_snapshot_id"]: dict(r) for r in db.execute("""
        SELECT replay_snapshot_id, direction, line, entry_odds, entry_status,
        evidence_status, settlement_status, profit_units, settlement_result
        FROM ou_forward_evaluations WHERE replay_snapshot_id IS NOT NULL""")}
    decisions = defaultdict(list)
    for r in db.execute("""SELECT id, match_id, computed_at, selector_arm,
        candidate_payload FROM best_bet_decision_snapshots"""):
        decisions[r["match_id"]].append(dict(r))

    rows = []
    pending_shadow = []
    validation = Counter()
    mismatch_examples = []
    max_rounding = {"ev": 0.0, "probability": 0.0}
    replay = []
    for meta, captured, kickoff in first:
        payload = json.loads(db.execute("SELECT payload FROM ou_replay_snapshots WHERE id=?", (meta["id"],)).fetchone()[0])
        published = payload.get("published") or {}
        bb = published.get("best_bet") or {}
        ou = published.get("over_under") or {}
        odds = (payload.get("selector_inputs") or {}).get("market_odds") or {}
        direction = ou.get("prediction")
        line = float(ou.get("line") or 0)
        quote = market_quote(odds, line, direction, captured, kickoff) if direction else None
        total = (meta["home_score"] + meta["away_score"] if meta["status"] == "finished" and
                 meta["home_score"] is not None and meta["away_score"] is not None else None)
        if not quote or line not in (2.5, 3.5):
            continue
        distribution = ((payload.get("selector_inputs") or {}).get("poisson_data") or {}).get("total_distribution") or {}
        if not distribution:
            validation["missing_distribution"] += 1
            continue
        p_over = sum(float(p) for goals, p in distribution.items() if int(goals) > line)
        model_p = p_over if direction == "Over" else 1 - p_over
        market_p = quote[1]
        if total is None:
            shadow_p = market_p + SHADOW_WEIGHT * (model_p - market_p)
            pending_shadow.append({"id": meta["id"], "match_id": meta["match_id"],
                                   "date": meta["captured_at"][:10], "kickoff_wib": meta["match_date"],
                                   "match_status": meta["status"], "published_best_bet": bb.get("market") or "NO_BET",
                                   "direction": direction, "line": line, "odds": quote[0],
                                   "model_p": model_p, "market_p": market_p,
                                   "shadow_ev": shadow_p * quote[0] - 1,
                                   "shadow_ou_eligible": not ou.get("gated") and shadow_p * quote[0] - 1 > .005})
            continue
        actual = int(total > line) if direction == "Over" else int(total < line)
        pnl = quote[0] - 1 if actual else -1.0
        expected_ev = model_p * quote[0] - 1
        s_model, s_market = score(model_p, actual), score(market_p, actual)
        row = {"id": meta["id"], "date": meta["captured_at"][:10], "league": meta["league"],
               "line": line, "direction": direction, "odds": quote[0], "model_p": model_p,
               "market_p": market_p, "actual": actual, "pnl": pnl, "expected_ev": expected_ev,
               "model_brier": s_model["brier"], "market_brier": s_market["brier"],
               "model_logloss": s_model["logloss"], "market_logloss": s_market["logloss"],
               "best_bet": bb.get("market") == "over_under", "gated": bool(ou.get("gated")),
               "code_hash": ((payload.get("versions") or {}).get("code_hash") or "")[:8]}
        rows.append(row)
        ev = evidence.get(meta["id"])
        if ev and ev["entry_status"] == "VALID" and ev["settlement_status"] == "SETTLED":
            validation["settled_entries"] += 1
            if (ev["direction"] != direction or abs(ev["line"] - line) > 1e-6 or
                    abs(ev["entry_odds"] - quote[0]) > 0.002 or abs(ev["profit_units"] - pnl) > 1e-6):
                validation["evidence_contract_mismatch"] += 1
        if row["best_bet"]:
            validation["bb_finished_quoted"] += 1
            contract = bb.get("settlement_contract") or {}
            probs = contract.get("probabilities") or []
            payouts = contract.get("profit_by_outcome") or []
            stored_ev = bb.get("expected_value")
            if stored_ev is not None:
                max_rounding["ev"] = max(max_rounding["ev"], abs(expected_ev - stored_ev))
            if bb.get("model_probability") is not None:
                max_rounding["probability"] = max(max_rounding["probability"], abs(bb["model_probability"] - model_p))
            checks = {
                "vector_ev": len(probs) == len(payouts) and stored_ev is not None and abs(sum(p * payoff for p, payoff in zip(probs, payouts)) - stored_ev) <= 1e-6,
                "input_distribution_ev": stored_ev is not None and abs(expected_ev - stored_ev) <= 1e-6,
                "quote": abs(bb.get("entry_odds", 0) - quote[0]) <= 0.002,
                "input_distribution_p": abs(bb.get("model_probability", -1) - model_p) <= 1e-6,
            }
            if not all(checks.values()):
                validation["bb_accounting_mismatch"] += 1
                for key, passed in checks.items():
                    if not passed:
                        validation[f"bb_mismatch_{key}"] += 1
                if len(mismatch_examples) < 8:
                    published_dist = (published.get("poisson_probs") or {}).get("total_distribution") or {}
                    pub_over = sum(float(p) for goals, p in published_dist.items() if int(goals) > line)
                    pub_p = pub_over if direction == "Over" else 1 - pub_over
                    mismatch_examples.append({"id": meta["id"], "date": meta["captured_at"][:10],
                                              "line": line, "direction": direction, "input_p": model_p,
                                              "published_p": pub_p, "bb_p": bb.get("model_probability"),
                                              "stored_ev": stored_ev, "recomputed_ev": expected_ev,
                                              "checks": checks})
        # Same frozen candidate pool; only O/U probabilities/EV/ranking change.
        arm = "deepseek" if bb.get("market") else "robust_ev_production"
        matches = [(abs((instant(d["computed_at"]) - captured).total_seconds()), d)
                   for d in decisions[meta["match_id"]] if d["selector_arm"] == arm]
        nearest = min(matches, key=lambda x: x[0]) if matches else None
        if nearest and nearest[0] <= 60:
            candidates = (json.loads(nearest[1]["candidate_payload"] or "{}") .get("candidates") or [])
            replay.append((row, candidates, bb))

    train = [r for r in rows if r["date"] < CUTOFF]
    holdout = [r for r in rows if r["date"] >= CUTOFF]
    def metrics(cohort, weight):
        probabilities = [r["market_p"] + weight * (r["model_p"] - r["market_p"]) for r in cohort]
        return {"n": len(cohort), "brier": avg(score(p, r["actual"])["brier"] for p, r in zip(probabilities, cohort)),
                "logloss": avg(score(p, r["actual"])["logloss"] for p, r in zip(probabilities, cohort)),
                "expected_ev": avg(p * r["odds"] - 1 for p, r in zip(probabilities, cohort))}
    grid = {str(w): {"train": metrics(train, w), "holdout": metrics(holdout, w)} for w in WEIGHTS}
    chosen = min(WEIGHTS, key=lambda w: (grid[str(w)]["train"]["logloss"], w))
    # A fixed shadow policy selects positive net EV on the already displayed O/U
    # contract. This is a same-fixture counterfactual, not proof of deployable ROI.
    shadow = {}
    for weight in (SHADOW_WEIGHT, 1.0):
        key = str(weight)
        per_period = {}
        for name, cohort in (("train", train), ("holdout", holdout),
                             ("recent_2026_09_26", [r for r in rows if r["date"] >= "2026-09-26"])):
            selected = [r for r in cohort if not r["gated"] and
                        (r["market_p"] + weight * (r["model_p"] - r["market_p"])) * r["odds"] - 1 > .005]
            per_period[name] = {"n": len(selected), "roi": avg(r["pnl"] for r in selected),
                                "roi_ci95": ci(r["pnl"] for r in selected),
                                "mean_shadow_ev": avg((r["market_p"] + weight * (r["model_p"] - r["market_p"])) * r["odds"] - 1 for r in selected)}
        shadow[key] = per_period
    # Replay the historical candidate ranking, changing only the O/U candidate's
    # binary total probability and holding all other market candidates fixed.
    ranking = Counter()
    ranking_pairs = []
    for row, candidates, bb in replay:
        top_by_weight = {}
        for weight in (SHADOW_WEIGHT, 1.0):
            ranked = []
            for c in candidates:
                if not c.get("eligible"):
                    continue
                score_value = c.get("ranking_score")
                if c.get("market") == "over_under" and c.get("selection") == f'{row["direction"]} {row["line"]:g}':
                    price = float(c.get("odds") or 0)
                    if abs(price - row["odds"]) > .002:
                        ranking["ou_candidate_price_mismatch"] += 1
                        continue
                    ev = (row["market_p"] + weight * (row["model_p"] - row["market_p"])) * price - 1
                    if ev <= .005:
                        continue
                    score_value = ev - .05 * price - .005
                ranked.append((float(score_value or -math.inf), c))
            top = max(ranked, key=lambda pair: pair[0])[1] if ranked else None
            top_by_weight[weight] = top
            key = f"weight_{weight:g}"
            ranking[f"{key}_replayed"] += 1
            ranking[f"{key}_ou_top"] += bool(top and top.get("market") == "over_under")
            ranking[f"{key}_same_as_published"] += bool(top and top.get("market") == bb.get("market") and top.get("selection") == bb.get("selection"))
        baseline = top_by_weight[1.0]
        if baseline and baseline.get("market") == bb.get("market") and baseline.get("selection") == bb.get("selection"):
            ranking["baseline_matched"] += 1
            proposed = top_by_weight[SHADOW_WEIGHT]
            if bb.get("market") == "over_under":
                ranking["matched_ou_best_bets"] += 1
                ranking[f"matched_ou_to_{proposed.get('market') if proposed else 'NO_BET'}"] += 1
            if row["date"] >= CUTOFF:
                ranking["baseline_matched_holdout"] += 1
                if bb.get("market") == "over_under":
                    ranking["matched_ou_best_bets_holdout"] += 1
            ranking_pairs.append({"id": row["id"], "date": row["date"],
                                  "published": bb.get("market") or "NO_BET",
                                  "shadow": proposed.get("market") if proposed else "NO_BET"})
    group = {}
    for dimension, keyfn in (("direction", lambda r: r["direction"]),
                             ("line", lambda r: str(r["line"])),
                             ("odds", lambda r: "<1.7" if r["odds"] < 1.7 else "1.7-2.0" if r["odds"] < 2 else ">=2"),
                             ("model_minus_market", lambda r: "<5pp" if r["model_p"] - r["market_p"] < .05 else "5-10pp" if r["model_p"] - r["market_p"] < .10 else ">=10pp"),
                             ("date", lambda r: r["date"]),
                             ("code_hash", lambda r: r["code_hash"]),
                             ("league", lambda r: r["league"])):
        buckets = defaultdict(list)
        for r in rows:
            if r["best_bet"]:
                buckets[str(keyfn(r))].append(r)
        group[dimension] = {key: summary(value) for key, value in buckets.items() if len(value) >= (5 if dimension == "league" else 1)}
    result = {"method": "First prematch frozen snapshot; exact line/quote, finished 2.5/3.5; fixed Sep 20 chronological holdout; market shrink fit by train logloss only.",
              "validation": dict(validation), "max_replay_rounding_difference": max_rounding,
              "mismatch_examples": mismatch_examples,
              "all_selected": summary(rows),
              "best_bet": summary([r for r in rows if r["best_bet"]]),
              "selected_train": summary(train), "selected_holdout": summary(holdout),
              "best_bet_train": summary([r for r in train if r["best_bet"]]),
              "best_bet_holdout": summary([r for r in holdout if r["best_bet"]]),
              "recent": summary([r for r in rows if r["date"] >= "2026-09-26"]),
              "recent_best_bet": summary([r for r in rows if r["best_bet"] and r["date"] >= "2026-09-26"]),
              "groups": group, "grid": grid, "fit_best_weight": chosen,
              "shadow_weight_frozen": SHADOW_WEIGHT,
              "pending_shadow": pending_shadow,
              "shadow": shadow, "candidate_ranking": dict(ranking),
              "ranking_pairs": ranking_pairs,
              "limitations": "Selected contracts only; no full bookmaker market universe. Historical code/config mixes across train and holdout. Holdout n and especially BB n may be small. Shadow ranking holds other market probabilities/eligibility fixed."}
    OUT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    db.close()
    print(json.dumps({"report": str(OUT), "validation": result["validation"],
                      "settled_ou": result["all_selected"]["n"],
                      "settled_ou_best_bet": result["best_bet"]["n"],
                      "best_bet_roi": result["best_bet"]["roi"],
                      "best_bet_ev": result["best_bet"]["expected_ev"],
                      "fit_best_weight": chosen, "shadow_weight_frozen": SHADOW_WEIGHT,
                      "holdout_n": result["selected_holdout"]["n"],
                      "pending_quote_valid": len(pending_shadow)}, indent=2))


if __name__ == "__main__":
    main()
