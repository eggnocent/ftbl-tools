"""Read-only integrity and scientific-signal evaluation for bounded DeepSeek 1X2."""
from __future__ import annotations
import argparse, json, math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from backend.core.eval.deepseek_case5 import treatment_material_identity
from backend.models.database import LLMPolicyCounterfactualSnapshot, Match, SessionLocal

OUTCOMES = ("Home", "Draw", "Away")

def _outcome(match: Match) -> str | None:
    if match.status != "finished" or match.home_score is None or match.away_score is None: return None
    return "Home" if match.home_score > match.away_score else ("Away" if match.home_score < match.away_score else "Draw")

def _pnl(d: dict, actual: str) -> float | None:
    try: odds = float(d.get("entry_odds"))
    except (TypeError, ValueError): return None
    return (odds - 1.0 if d.get("prediction") == actual else -1.0) if odds > 1 and d.get("prediction") in OUTCOMES else None

def _probs(d: dict[str, Any]) -> dict[str, float] | None:
    try: p = {"Home":float(d["home_prob"]), "Draw":float(d["draw_prob"]), "Away":float(d["away_prob"])}
    except (KeyError, TypeError, ValueError): return None
    return p if all(0 <= x <= 1 for x in p.values()) and abs(sum(p.values()) - 1) <= .002 else None

def _brier_1x2(d: dict, actual: str) -> float | None:
    p = _probs(d)
    return None if p is None else sum((p[o] - float(o == actual)) ** 2 for o in OUTCOMES) / 3

def _log_loss_1x2(d: dict, actual: str) -> float | None:
    p = _probs(d)
    return None if p is None else -math.log(max(1e-12, p[actual]))

def _mean(xs): return round(sum(xs) / len(xs), 8) if xs else None
def _bucket(p: float) -> str: return f"{math.floor(p/.05)*.05:.2f}-{math.floor(p/.05)*.05+.05:.2f}"

def evaluate(days=365, policy_version=None, min_settled=200, treatment_id=None) -> dict:
    db = SessionLocal()
    try:
        q = db.query(LLMPolicyCounterfactualSnapshot, Match).join(Match, Match.id == LLMPolicyCounterfactualSnapshot.match_id).filter(LLMPolicyCounterfactualSnapshot.generated_at >= datetime.utcnow()-timedelta(days=days))
        if policy_version: q = q.filter(LLMPolicyCounterfactualSnapshot.policy_version == policy_version)
        pairs = q.all()
        known_treatments = set()
        for snap, _match in pairs:
            try:
                identity = treatment_material_identity(snap.treatment_identity_json or {})
                known_treatments.add(str((snap.treatment_identity_json or {}).get("treatment_id")))
            except ValueError:
                continue
        # The old policy evaluator predates canonical identity.  Refuse an
        # aggregate report rather than quietly mixing prompt/model/evidence
        # variants; Case 5's evaluator is the promotion-capable path.
        if not treatment_id:
            return {"status": "TREATMENT_ID_REQUIRED", "available_treatment_ids": sorted(known_treatments),
                    "reason": "canonical treatment isolation is required; use --treatment-id or evaluate_deepseek_treatments"}
        pairs = [
            (snap, match) for snap, match in pairs
            if isinstance(snap.treatment_identity_json, dict)
            and snap.treatment_identity_json.get("treatment_id") == treatment_id
        ]
        integrity = {"rows":0, "violations":0, "reasons":defaultdict(int), "settled_pairs":0}
        base_pnl=[]; bounded_pnl=[]; base_brier=[]; bounded_brier=[]; base_ll=[]; bounded_ll=[]; base_hit=[]; bounded_hit=[]
        cohorts=defaultdict(lambda:{"n":0,"p":[],"hit":[]})
        for snap, match in pairs:
            integrity["rows"] += 1
            audit = snap.integrity_json or {}
            if audit.get("status") != "VALID":
                integrity["violations"] += 1; integrity["reasons"][audit.get("status") or "MISSING_INTEGRITY_AUDIT"] += 1
            base, bounded = snap.baseline_json or {}, snap.bounded_json or snap.deepseek_json or {}
            actual = _outcome(match)
            if actual is None: continue
            # Strict 1X2 fields are repeated here; whole-market contract hashes live in integrity_json.
            if base.get("prediction") != bounded.get("prediction") or _probs(base) != _probs(bounded):
                integrity["violations"] += 1; integrity["reasons"]["BOUNDED_MUTATION_VIOLATION"] += 1; continue
            bp, xp = _pnl(base, actual), _pnl(bounded, actual)
            if bp is not None and xp is not None:
                integrity["settled_pairs"] += 1; base_pnl.append(bp); bounded_pnl.append(xp)
            for values, fn, left, right in ((base_brier,_brier_1x2,base,bounded),(base_ll,_log_loss_1x2,base,bounded)):
                lv, rv = fn(left,actual), fn(right,actual)
                if lv is not None and rv is not None:
                    values.append(lv); (bounded_brier if fn is _brier_1x2 else bounded_ll).append(rv)
            base_hit.append(float(base.get("prediction") == actual)); bounded_hit.append(float(bounded.get("prediction") == actual))
            signal=bounded.get("llm_signal", "unavailable"); p=float(base.get("model_probability",0)); cohorts[(base.get("prediction"),_bucket(p),signal)]["n"]+=1; cohorts[(base.get("prediction"),_bucket(p),signal)]["p"].append(p); cohorts[(base.get("prediction"),_bucket(p),signal)]["hit"].append(float(base.get("prediction")==actual))
        metrics={"brier_python_base":_mean(base_brier),"brier_bounded":_mean(bounded_brier),"log_loss_python_base":_mean(base_ll),"log_loss_bounded":_mean(bounded_ll),"hit_rate_python_base":_mean(base_hit),"hit_rate_bounded":_mean(bounded_hit),"roi_python_base":_mean(base_pnl),"roi_bounded":_mean(bounded_pnl)}
        if any(metrics[a] != metrics[b] for a,b in (("brier_python_base","brier_bounded"),("log_loss_python_base","log_loss_bounded"),("hit_rate_python_base","hit_rate_bounded"),("roi_python_base","roi_bounded"))): integrity["violations"] += 1; integrity["reasons"]["BOUNDED_MUTATION_VIOLATION"] += 1
        incremental=[{"predicted_side":k[0],"python_probability_bucket":k[1],"llm_signal":k[2],"n":v["n"],"python_probability_mean":_mean(v["p"]),"actual_pick_rate":_mean(v["hit"]),"uncertainty":"descriptive_only; no significance claim"} for k,v in sorted(cohorts.items())]
        blockers=[]
        if integrity["violations"]: blockers.append("BOUNDED_MUTATION_VIOLATION")
        if integrity["settled_pairs"] < min_settled: blockers.append("MIN_SETTLED_PAIRS_NOT_MET")
        return {"treatment_id":treatment_id,"policy_version":policy_version or "ALL","integrity_check":{**integrity,"reasons":dict(integrity["reasons"]),"metrics":metrics,"status":"VALID" if not integrity["violations"] else "BOUNDED_MUTATION_VIOLATION"},"incremental_value_analysis":{"unit":"raw_llm_signal conditional on Python pick/probability bucket","cohorts":incremental},"promotion_status":"READY_FOR_MANUAL_REVIEW" if not blockers else "BLOCKED","blockers":blockers,"minimum_settled_pairs":min_settled}
    finally: db.close()

if __name__ == "__main__":
    p=argparse.ArgumentParser(); p.add_argument("--days",type=int,default=365); p.add_argument("--policy-version"); p.add_argument("--min-settled",type=int,default=200); p.add_argument("--treatment-id", required=True); a=p.parse_args(); print(json.dumps(evaluate(a.days,a.policy_version,a.min_settled,a.treatment_id),indent=2))
