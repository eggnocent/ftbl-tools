"""Read-only, point-in-time audit of frozen O/U production transitions."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import random
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "football.db"
OUT = ROOT / "reports" / "ou_transition_audit_2026-10-02.json"
STAGES = ("gap", "h2h", "xga", "dci")


def instant(value):
    if not value:
        return None
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def quote(odds, line, direction, captured, kickoff):
    for item in (odds or {}).get("totals_lines") or []:
        if abs(float(item.get("line", -99)) - line) >= 0.01:
            continue
        observed = instant(item.get("fetched_at"))
        if not observed or observed >= kickoff or captured >= kickoff or observed > captured:
            continue
        if str(item.get("market_state") or "").upper() == "LIVE":
            continue
        price = item.get("over" if direction == "Over" else "under")
        implied = item.get("implied_over" if direction == "Over" else "implied_under")
        if price is not None and implied is not None and float(price) > 1 and 0 < float(implied) < 1:
            return float(price), float(implied)
    return None


def pnl(total, line, direction, price):
    if total is None:
        return None
    win = total > line if direction == "Over" else total < line
    return price - 1 if win else -1


def summarize(values):
    vals = [x for x in values if x is not None]
    return {"n": len(vals), "sum_units": round(sum(vals), 4),
            "roi": round(sum(vals) / len(vals), 4) if vals else None,
            "mean_ci95": bootstrap_mean(vals)}


def bootstrap_mean(values):
    if len(values) < 2:
        return None
    rng = random.Random(20261002)
    means = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(5000))
    return [round(means[124], 4), round(means[4874], 4)]


def bootstrap_days(values, days):
    blocks = defaultdict(list)
    for value, day in zip(values, days):
        blocks[day].append(value)
    keys = list(blocks)
    if len(keys) < 2:
        return None
    rng = random.Random(20261002)
    means = []
    for _ in range(5000):
        sample = [value for _ in keys for value in blocks[rng.choice(keys)]]
        means.append(sum(sample) / len(sample))
    means.sort()
    return [round(means[124], 4), round(means[4874], 4)]


def main():
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    # Sort only narrow metadata; sorting multi-MB JSON payloads spills to disk.
    metadata = list(db.execute("""
        SELECT s.id, s.match_id, s.captured_at, m.match_date, m.status,
               m.home_score, m.away_score, m.league
        FROM ou_replay_snapshots s JOIN matches m ON m.id=s.match_id
    """))
    metadata.sort(key=lambda r: (r["captured_at"], r["id"]))
    counts = Counter()
    first = []
    seen = set()
    for row in metadata:
        captured = instant(row["captured_at"])
        kickoff = instant(row["match_date"]) - timedelta(hours=7)
        if captured >= kickoff:
            counts["post_kickoff_snapshots"] += 1
        elif row["match_id"] in seen:
            counts["later_prematch_snapshots"] += 1
        else:
            seen.add(row["match_id"])
            first.append((row, captured, kickoff))
    counts["first_prematch_fixtures"] = len(first)
    evidence = {r["replay_snapshot_id"]: dict(r) for r in db.execute("""
        SELECT replay_snapshot_id, entry_status, evidence_status, settlement_status,
               profit_units, entry_odds, direction, line, is_gated
        FROM ou_forward_evaluations WHERE replay_snapshot_id IS NOT NULL
    """)}
    decision_meta = defaultdict(list)
    for decision in db.execute("""
        SELECT id, match_id, computed_at, selector_arm, policy_version, selection_status
        FROM best_bet_decision_snapshots
    """):
        decision_meta[decision["match_id"]].append(dict(decision))

    flips = Counter()
    stage_pairs = defaultdict(list)
    direction_base = []
    direction_market = []
    direction_base_bias = []
    direction_days = []
    base_direction_check = Counter()
    line_pairs = defaultdict(list)
    selected_pnl = defaultdict(list)
    settled_counts = Counter()
    quotes = Counter()
    gates = Counter()
    gate_pnl = defaultdict(list)
    bb = Counter()
    bb_pnl = defaultdict(list)
    bb_ev = defaultdict(list)
    odds_availability = Counter()
    versions = Counter()
    policy_periods = defaultdict(Counter)
    candidate_funnel = Counter()
    candidate_reasons = Counter()
    recent = Counter()
    recent_pnl = defaultdict(list)
    recent_brier = defaultdict(list)
    rows = []

    for meta, captured, kickoff in first:
        payload = json.loads(db.execute("SELECT payload FROM ou_replay_snapshots WHERE id=?", (meta["id"],)).fetchone()[0])
        inputs = payload.get("selector_inputs") or {}
        odds = inputs.get("market_odds") or {}
        production = (payload.get("published") or {}).get("over_under") or {}
        control = (payload.get("control") or {}).get("over_under") or {}
        trace = control.get("rule_trace") or []
        dist = (inputs.get("poisson_data") or {}).get("total_distribution") or {}
        total = (int(meta["home_score"]) + int(meta["away_score"])
                 if meta["status"] == "finished" and meta["home_score"] is not None and meta["away_score"] is not None else None)
        settled_counts["finished" if total is not None else "pending"] += 1
        versions[(payload.get("versions") or {}).get("code_hash", "")[:8]] += 1
        code_hash = (payload.get("versions") or {}).get("code_hash", "")[:8]
        is_recent = meta["captured_at"] >= "2026-09-26"
        if is_recent:
            recent["fixtures"] += 1
            recent["finished" if total is not None else "pending"] += 1
        stage = {item.get("rule"): item for item in trace}
        base_direction = (stage.get("lambda_direction") or {}).get("direction")
        if dist and base_direction in ("Over", "Under"):
            base_p_over = sum(float(prob) for goals, prob in dist.items() if int(goals) > 2.5)
            base_direction_check["fixtures_with_distribution"] += 1
            if (base_p_over >= 0.5) != (base_direction == "Over"):
                base_direction_check["lambda_direction_opposes_distribution_majority"] += 1
        prior = base_direction
        line = float(production.get("line") or 0)
        direction = production.get("prediction")
        selected_quote = quote(odds, line, direction, captured, kickoff) if direction else None
        q25_over = quote(odds, 2.5, "Over", captured, kickoff)
        q25_under = quote(odds, 2.5, "Under", captured, kickoff)
        exact = bool(selected_quote)
        quotes["selected_valid_exact" if exact else "selected_no_valid_exact"] += 1
        quotes[f"source_{production.get('quote_source')}"] += 1
        if not exact and any(quote(odds, candidate, direction, captured, kickoff)
                             for candidate in (2.5, 3.5) if candidate != line):
            odds_availability["selected_unquoted_alternative_quoted"] += 1
        if selected_quote and total is not None:
            selected_pnl[f"{direction} {line:g}"].append(pnl(total, line, direction, selected_quote[0]))
        if total is not None and q25_over and q25_under and dist:
            p_over = sum(float(prob) for goals, prob in dist.items() if int(goals) > 2.5)
            actual = int(total > 2.5)
            direction_base.append((p_over - actual) ** 2)
            direction_market.append((q25_over[1] - actual) ** 2)
            direction_base_bias.append(p_over - actual)
            direction_days.append(meta["match_date"][:10])
            if is_recent:
                recent_brier["canonical"].append((p_over - actual) ** 2)
                recent_brier["market"].append((q25_over[1] - actual) ** 2)
            if base_direction:
                odds_availability["lambda_direction_quoted_settled"] += 1
                base_direction_check["lambda_direction_quoted_settled"] += 1
                base_direction_check["lambda_direction_correct_at_2_5"] += int((total > 2.5) == (base_direction == "Over"))

        for name in STAGES:
            item = stage.get(name)
            if not item or not item.get("enabled"):
                continue
            current = item.get("direction")
            if current in ("Over", "Under") and prior in ("Over", "Under") and current != prior:
                flips[name] += 1
                if total is not None and q25_over and q25_under:
                    before = pnl(total, 2.5, prior, (q25_over if prior == "Over" else q25_under)[0])
                    after = pnl(total, 2.5, current, (q25_over if current == "Over" else q25_under)[0])
                    stage_pairs[name].append(after - before)
            prior = current or prior
        for name in ("pl_redirect", "direction_probability_consistency", "cross_market"):
            item = stage.get(name)
            if item and (item.get("direction") and item.get("direction") != prior or item.get("flip")):
                flips[name] += 1
                prior = item.get("direction") or prior

        scanned = stage.get("line_scan") or {}
        if scanned.get("line") == "3.5":
            odds_availability["line_scan_3_5"] += 1
        if line == 3.5:
            odds_availability["published_3_5"] += 1
            baseline_quote = quote(odds, 2.5, direction, captured, kickoff)
            if total is not None and baseline_quote and selected_quote:
                delta = pnl(total, 3.5, direction, selected_quote[0]) - pnl(total, 2.5, direction, baseline_quote[0])
                line_pairs["all"].append(delta)
                line_pairs[direction].append(delta)
                line_pairs["gated" if production.get("gated") else "open"].append(delta)

        control_gated = bool(control.get("gated"))
        published_gated = bool(production.get("gated"))
        gates["control_gated" if control_gated else "control_open"] += 1
        gates["published_gated" if published_gated else "published_open"] += 1
        if control_gated != published_gated:
            gates["changed_after_selector"] += 1
        if production.get("gate_reason"):
            gates[str(production["gate_reason"]).split(":", 1)[0]] += 1
        if selected_quote and total is not None:
            gate_pnl["gated" if published_gated else "open"].append(pnl(total, line, direction, selected_quote[0]))

        bet = (payload.get("published") or {}).get("best_bet") or {}
        market = bet.get("market") or "NO_BET"
        bb[market] += 1
        if is_recent:
            recent[f"bb_{market}"] += 1
        policy = bet.get("policy_version") or bet.get("selector_arm") or "none"
        policy_periods[meta["captured_at"][:10]][f"bb_{market}"] += 1
        policy_periods[meta["captured_at"][:10]][f"policy_{policy}"] += 1
        policy_periods[meta["captured_at"][:10]]["fixtures"] += 1
        decision_choices = [
            (abs((instant(item["computed_at"]) - captured).total_seconds()), item)
            for item in decision_meta[meta["match_id"]]
            if item["selector_arm"] == ("deepseek" if market != "NO_BET" else "robust_ev_production")
        ]
        nearest = min(decision_choices, key=lambda item: item[0]) if decision_choices else None
        if nearest and nearest[0] <= 60:
            dm = nearest[1]
            candidate_funnel["decision_snapshot_matched"] += 1
            candidate_funnel[f"decision_arm_{dm['selector_arm']}"] += 1
            detail_row = db.execute("SELECT candidate_payload FROM best_bet_decision_snapshots WHERE id=?", (dm["id"],)).fetchone()
            detail = json.loads(detail_row[0]) if detail_row and detail_row[0] else {}
            candidates = detail.get("candidates") or []
            eligible = [item for item in candidates if item.get("eligible")]
            ou_candidates = [item for item in candidates if item.get("market") == "over_under"]
            ou_eligible = [item for item in ou_candidates if item.get("eligible")]
            candidate_funnel["any_candidate" if candidates else "no_candidate"] += 1
            candidate_funnel["any_eligible" if eligible else "no_eligible"] += 1
            candidate_funnel["ou_candidate" if ou_candidates else "no_ou_candidate"] += 1
            candidate_funnel["ou_eligible" if ou_eligible else "no_ou_eligible"] += 1
            if ou_eligible:
                candidate_funnel["ou_eligible_published" if market == "over_under" else "ou_eligible_not_published"] += 1
            for item in ou_candidates:
                if not item.get("eligible"):
                    candidate_reasons.update(item.get("reasons") or ["UNSPECIFIED"])
            if eligible and market != "NO_BET":
                top = max(eligible, key=lambda item: (item.get("ranking_score") or float("-inf"), item.get("net_expected_value") or float("-inf")))
                if top.get("market") != market or top.get("selection") != bet.get("selection"):
                    candidate_funnel["deepseek_differs_from_top_rank"] += 1
                else:
                    candidate_funnel["deepseek_matches_top_rank"] += 1
        else:
            candidate_funnel["no_decision_snapshot_within_60s"] += 1
        ev = evidence.get(meta["id"])
        if ev:
            bb[f"ou_evidence_{ev['entry_status']}"] += 1
            if ev["settlement_status"] == "SETTLED" and ev["entry_status"] == "VALID" and ev["evidence_status"] == "ELIGIBLE":
                bb["ou_evidence_valid_settled"] += 1
                if ev["profit_units"] is not None:
                    bb_pnl["ou_best_bet" if market == "over_under" else "not_ou_best_bet"].append(float(ev["profit_units"]))
                    if market == "over_under" and bet.get("expected_value") is not None:
                        bb_ev["expected_gross"].append(float(bet["expected_value"]))
                        bb_ev["realized_minus_expected"].append(float(ev["profit_units"]) - float(bet["expected_value"]))
                    if is_recent:
                        recent_pnl["ou_best_bet" if market == "over_under" else "not_ou_best_bet"].append(float(ev["profit_units"]))
                        if market == "over_under" and bet.get("expected_value") is not None:
                            recent_pnl["expected_gross"].append(float(bet["expected_value"]))
        rows.append({"snapshot_id": meta["id"], "match_id": meta["match_id"], "league": meta["league"],
                     "finished": total is not None, "captured_at": meta["captured_at"],
                     "code_hash": code_hash, "best_bet_policy": policy,
                     "base_direction": base_direction,
                     "after_gap": (stage.get("gap") or {}).get("direction"),
                     "after_h2h": (stage.get("h2h") or {}).get("direction"),
                     "after_xga": (stage.get("xga") or {}).get("direction"),
                     "after_dci": (stage.get("dci") or {}).get("direction"),
                     "line_scan": scanned.get("line"), "published_pick": f"{direction} {line:g}",
                     "exact_quote": exact, "gated": published_gated,
                     "gate_reason": production.get("gate_reason"), "best_bet_market": market,
                     "evidence_entry_status": ev["entry_status"] if ev else None})

    report = {
        "method": "First prematch O/U replay snapshot per match; kickoff WIB converted to UTC; finished scores as currently stored. Same-fixture 2.5 quote comparisons are descriptive counterfactuals, not randomized causal estimates.",
        "counts": dict(counts), "outcomes": dict(settled_counts), "code_versions": dict(versions),
        "base_over_2_5": {"n": len(direction_base),
            "canonical_brier": round(sum(direction_base) / len(direction_base), 5) if direction_base else None,
            "market_brier": round(sum(direction_market) / len(direction_market), 5) if direction_market else None,
            "paired_brier_delta_ci95": bootstrap_mean([a-b for a,b in zip(direction_base, direction_market)]),
            "paired_brier_delta_day_block_ci95": bootstrap_days(
                [a-b for a,b in zip(direction_base, direction_market)], direction_days),
            "canonical_bias_pp": round(100 * sum(direction_base_bias) / len(direction_base_bias), 2) if direction_base_bias else None},
        "base_direction_check": dict(base_direction_check), "direction_flips": dict(flips),
        "direction_flip_paired_delta_units_at_2_5": {k: summarize(v) for k, v in stage_pairs.items()},
        "line_selection": {**dict(odds_availability), "published_3_5_minus_same_direction_2_5": {k: summarize(v) for k,v in line_pairs.items()}},
        "selected_quote": dict(quotes), "gates": dict(gates),
        "gated_selected_contract_pnl": {k: summarize(v) for k, v in gate_pnl.items()},
        "best_bet": dict(bb), "ou_evidence_pnl": {k: summarize(v) for k, v in bb_pnl.items()},
        "ou_best_bet_ev_calibration": {k: summarize(v) for k,v in bb_ev.items()},
        "candidate_funnel": dict(candidate_funnel), "ou_candidate_rejection_reasons": dict(candidate_reasons),
        "policy_periods": {k: dict(v) for k,v in sorted(policy_periods.items())},
        "recent_from_2026_09_26": {"counts": dict(recent),
            "base_over_2_5_n": len(recent_brier["canonical"]),
            "base_over_2_5_brier": {k: round(sum(v)/len(v), 5) if v else None for k,v in recent_brier.items()},
            "ou_evidence_pnl": {k: summarize(v) for k,v in recent_pnl.items()}},
        "selected_contract_pnl": {k: summarize(v) for k, v in selected_pnl.items()},
        "fixtures": rows,
    }
    OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps({k: v for k, v in report.items() if k != "fixtures"}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
