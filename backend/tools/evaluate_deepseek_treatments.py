"""Run the Case 5 DeepSeek treatment evaluator (read-only by default)."""
from __future__ import annotations

import argparse
import json
from typing import Any

from backend.core.eval.deepseek_case5 import (
    Case5GovernanceConfig, EvaluationThresholds, build_evaluation_report,
    economic_metrics, multiclass_metrics, promotion_gate, treatment_material_identity,
)
from backend.core.bet_candidate import realized_candidate_settlement
from backend.models.database import (
    EvaluationTreatment, LLMMarketCandidateSnapshot, LLMPolicyCounterfactualSnapshot, LLMProviderAttemptAudit,
    LLMRuntimeAuditSnapshot,
    LLMProductionCanarySnapshot, PaperTradingExperimentSnapshot,
    Match, SessionLocal,
)


def _outcome(match: Match) -> str | None:
    if match.status != "finished" or match.home_score is None or match.away_score is None:
        return None
    return "Home" if match.home_score > match.away_score else "Away" if match.home_score < match.away_score else "Draw"


def _identity(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict): return None
    try:
        treatment_material_identity(value)
    except ValueError:
        return None
    return value


def _prediction_rows(db, treatment_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    identity, rows = None, []
    for snapshot, match in db.query(LLMPolicyCounterfactualSnapshot, Match).join(Match, Match.id == LLMPolicyCounterfactualSnapshot.match_id):
        current = _identity(snapshot.treatment_identity_json)
        if not current or current.get("treatment_id") != treatment_id: continue
        identity = identity or current
        base, bounded, audit = snapshot.baseline_json or {}, snapshot.bounded_json or snapshot.deepseek_json or {}, snapshot.integrity_json or {}
        # Raw Turn-1 has a legacy free-form prompt whose inputs do not vary by
        # evidence/odds treatment.  It is deliberately excluded from modern
        # full/context_only/odds_blinded inference.  Only the separately
        # persisted, evidence-bound 1X2 context assessment is a treatment
        # signal for Case 5.
        context_bundle = (snapshot.evidence_context_json or {}).get("assessment") or {}
        context_raw = context_bundle.get("raw") or {}
        context_valid = context_bundle.get("validation_status") == "VALID"
        rows.append({
            "match_id": snapshot.match_id, "generated_at": snapshot.generated_at, "kickoff_at": snapshot.kickoff_at,
            "treatment_identity": current, "snapshot_point_in_time_valid": audit.get("snapshot_point_in_time_valid") is True,
            "lookahead_violation": audit.get("lookahead_violation") is True,
            "evaluation_eligible": bool(snapshot.eligible) and audit.get("status") == "VALID" and audit.get("evaluation_eligible") is not False,
            "outcome": _outcome(match), "python_probabilities": base,
            "llm_signal": context_raw.get("assessment", "unavailable") if context_valid else "unavailable",
            "signal_source": "EVIDENCE_GROUNDED_1X2_CONTEXT",
            "raw_turn1_status": "LEGACY_UNGROUNDED_TURN1",
            # The collection layer freezes the cohort identity while retaining
            # the observed runtime identity for contamination detection.  A
            # mismatch is already made ineligible at write time; retaining it
            # here also makes accidental pooling visible in a read-only report.
            "observed_treatment_identity": (audit.get("shadow_collection") or {}).get("observed_treatment_identity"),
            "league": match.league, "season": match.season,
            "competition_scope": "international" if "world cup" in (match.league or "").lower() or "uefa" in (match.league or "").lower() else "domestic",
        })
    return identity, rows


def _candidate_rows(db, treatment_id: str) -> list[dict[str, Any]]:
    rows = []
    for snapshot, match in db.query(LLMMarketCandidateSnapshot, Match).join(Match, Match.id == LLMMarketCandidateSnapshot.match_id):
        identity = _identity(snapshot.treatment_identity_json)
        if not identity or identity.get("treatment_id") != treatment_id: continue
        candidate, assessment = snapshot.candidate_json or {}, snapshot.assessment_json or {}
        # Settlement-aware realized return is already the contract's natural unit;
        # legacy/incomplete candidate payloads are left out rather than guessed.
        outcome = (
            realized_candidate_settlement(
                candidate, home_score=int(match.home_score), away_score=int(match.away_score),
            )
            if match.status == "finished" and match.home_score is not None and match.away_score is not None
            else None
        )
        odds = candidate.get("odds")
        payout = {"win": float(odds) - 1 if odds else None, "half_win": .5 * (float(odds) - 1) if odds else None,
                  "push": 0., "half_loss": -.5, "loss": -1.}.get(outcome)
        rows.append({
            "match_id": snapshot.match_id, "treatment_identity": identity,
            "evaluation_eligible": snapshot.validation_status == "VALID" and snapshot.created_at < match.match_date if match.match_date else False,
            "lookahead_violation": snapshot.validation_status == "EVIDENCE_LOOKAHEAD_VIOLATION",
            "market": candidate.get("market"), "settlement_class": candidate.get("settlement_class"),
            "canonical_ev": candidate.get("python_expected_return"), "price_edge": candidate.get("python_price_edge"),
            "line": candidate.get("line"), "line_group": candidate.get("compatible_line_group"),
            "llm_assessment": assessment.get("assessment", "neutral"), "settlement": outcome,
            "realized_net_return": payout, "quoted_odds": odds, "stake": 1.0,
            "clv_closing_odds": assessment.get("clv_closing_odds"), "clv_closing_line": assessment.get("clv_closing_line"),
        })
    return rows


def _runtime_rows(db, treatment_id: str) -> list[dict[str, Any]]:
    rows = []
    for snapshot in db.query(LLMRuntimeAuditSnapshot):
        identity = _identity(snapshot.treatment_identity_json)
        if not identity or identity.get("treatment_id") != treatment_id: continue
        runtime = snapshot.runtime_json or {}; status = str(snapshot.status or "")
        rows.append({"treatment_identity": identity, "latency_ms": snapshot.latency_ms,
                     "provider_attempts": snapshot.attempt, "schema_failure": "SCHEMA" in status,
                     "evidence_invalid": "EVIDENCE" in status and "VALID" not in status,
                     "lookahead_violation": "LOOKAHEAD" in status, "provider_failure": "FAIL" in status or "ERROR" in status,
                     "deferred": "DEFER" in status, "budget_exhausted": "BUDGET" in status,
                     "token_cost": runtime.get("token_cost")})
    # One evidence call may feed both the frozen shadow observer and the
    # production canary downstream policy.  Join by immutable prediction_id
    # instead of relabelling the physical attempt's source treatment.
    prediction_ids = {
        value for (value,) in db.query(LLMProductionCanarySnapshot.prediction_id).filter_by(
            treatment_id=treatment_id,
        ).all() if value
    }
    if prediction_ids:
        registry = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
        identity = _identity(registry.identity_json) if registry else None
        for attempt in db.query(LLMProviderAttemptAudit).filter(
            LLMProviderAttemptAudit.prediction_id.in_(prediction_ids),
        ):
            rows.append({
                "treatment_identity": identity, "latency_ms": attempt.latency_ms,
                "provider_attempts": 1, "schema_failure": attempt.error_class == "SCHEMA_INVALID",
                "evidence_invalid": attempt.error_class == "EVIDENCE_INVALID",
                "lookahead_violation": attempt.error_class == "LOOKAHEAD_VIOLATION",
                "provider_failure": str(attempt.error_class or "").startswith("PROVIDER_"),
                "deferred": attempt.error_class == "DEADLINE_EXCEEDED",
                "budget_exhausted": attempt.error_class == "BUDGET_EXHAUSTED",
                "token_cost": attempt.estimated_cost,
            })
    return rows


def _paper_rows(db, treatment_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Read paper-only side-by-side snapshots without pooling shadow cohorts."""
    registry = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
    identity = _identity(registry.identity_json) if registry else None
    if not identity:
        return None, [], [], []
    predictive, treatment_economic, control_economic = [], [], []
    found = False
    for snapshot, match in db.query(PaperTradingExperimentSnapshot, Match).join(
        Match, Match.id == PaperTradingExperimentSnapshot.match_id
    ):
        if snapshot.treatment_id != treatment_id or snapshot.real_money_execution:
            continue
        found = True
        control, treatment, integrity = snapshot.control_json or {}, snapshot.treatment_json or {}, snapshot.integrity_json or {}
        settled = snapshot.settlement_json or {}
        predictive.append({
            "match_id": snapshot.match_id, "generated_at": snapshot.created_at, "kickoff_at": snapshot.kickoff_at,
            "treatment_identity": identity, "snapshot_point_in_time_valid": bool(snapshot.kickoff_at and snapshot.created_at < snapshot.kickoff_at),
            "lookahead_violation": False, "evaluation_eligible": snapshot.status == "PAPER_EXPERIMENTAL_AVAILABLE",
            "outcome": _outcome(match), "python_probabilities": treatment.get("probabilities"),
            "llm_signal": integrity.get("llm_signal", "unavailable"), "signal_source": "EVIDENCE_GROUNDED_1X2_CONTEXT",
            "league": match.league, "season": match.season,
            "competition_scope": "international" if "world cup" in (match.league or "").lower() or "uefa" in (match.league or "").lower() else "domestic",
        })
        for arm_name, arm, destination in (("llm_adjusted", treatment, treatment_economic), ("python_base", control, control_economic)):
            best = arm.get("best_bet") or {}
            settlement = settled.get(arm_name) or {}
            if not best:
                continue
            destination.append({
                "match_id": snapshot.match_id, "treatment_identity": identity,
                "evaluation_eligible": snapshot.status == "PAPER_EXPERIMENTAL_AVAILABLE",
                "lookahead_violation": False, "market": best.get("market"), "settlement_class": "canonical_selector_contract",
                "canonical_ev": best.get("expected_value"), "price_edge": None, "line": best.get("line"), "line_group": best.get("contract_key"),
                "llm_assessment": integrity.get("llm_signal", "unavailable"), "settlement": settlement.get("settlement"),
                "realized_net_return": settlement.get("realized_return_per_unit"), "quoted_odds": best.get("odds"),
                "stake": arm.get("stake", 0.0),
            })
    if not found:
        return None, [], [], []
    return identity, predictive, treatment_economic, control_economic


def _production_canary_rows(db, treatment_id: str):
    """Read exact paired canary snapshots; never pool the 95% control cohort."""
    registry = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
    identity = _identity(registry.identity_json) if registry else None
    if not identity:
        return None, [], [], [], []
    predictive, control_predictive, treatment_economic, control_economic = [], [], [], []
    found = False
    for snapshot, match in db.query(LLMProductionCanarySnapshot, Match).join(
        Match, Match.id == LLMProductionCanarySnapshot.match_id
    ):
        if (snapshot.treatment_id != treatment_id or snapshot.real_money_execution
                or snapshot.assigned_arm != "CANARY"):
            continue
        found = True
        control, treatment = snapshot.control_json or {}, snapshot.treatment_json or {}
        integrity, settled = snapshot.integrity_json or {}, snapshot.settlement_json or {}
        pit_valid = bool(snapshot.kickoff_at and snapshot.created_at < snapshot.kickoff_at)
        treatment_eligible = integrity.get("treatment_eligible", True) is True
        base = {
            "match_id": snapshot.match_id, "generated_at": snapshot.created_at,
            "kickoff_at": snapshot.kickoff_at, "treatment_identity": identity,
            "snapshot_point_in_time_valid": pit_valid,
            "lookahead_violation": not pit_valid,
            "evaluation_eligible": snapshot.status == "CANARY_APPLIED" and pit_valid and treatment_eligible,
            "outcome": _outcome(match),
            "llm_signal": integrity.get("llm_signal", "unavailable"),
            "evidence_regime": integrity.get("evidence_regime", "unavailable"),
            "mutation_cap_basis": integrity.get("mutation_cap_basis"),
            "signal_source": "EVIDENCE_GROUNDED_1X2_CONTEXT",
            "league": match.league, "season": match.season,
            "competition_scope": "international" if "world cup" in (match.league or "").lower() or "uefa" in (match.league or "").lower() else "domestic",
        }
        predictive.append({**base, "python_probabilities": treatment.get("probabilities")})
        control_predictive.append({**base, "python_probabilities": control.get("probabilities")})
        for arm_name, arm, destination in (
            ("treatment", treatment, treatment_economic),
            ("control", control, control_economic),
        ):
            best = arm.get("best_bet") or {}
            settlement = settled.get(arm_name) or {}
            if not best:
                continue
            destination.append({
                "match_id": snapshot.match_id, "treatment_identity": identity,
                "evaluation_eligible": snapshot.status == "CANARY_APPLIED" and pit_valid and treatment_eligible,
                "lookahead_violation": not pit_valid, "market": best.get("market"),
                "settlement_class": "canonical_selector_contract",
                "canonical_ev": best.get("expected_value"), "price_edge": best.get("price_edge"),
                "line": best.get("line"), "line_group": best.get("contract_key"),
                "llm_assessment": integrity.get("llm_signal", "unavailable"),
                "settlement": settlement.get("settlement"),
                "realized_net_return": settlement.get("realized_return_per_unit"),
                "quoted_odds": best.get("odds"), "stake": arm.get("stake", 0.0),
            })
    if not found:
        return None, [], [], [], []
    return identity, predictive, control_predictive, treatment_economic, control_economic


def evaluate(treatment_id: str, *, thresholds: EvaluationThresholds | None = None,
             governance: Case5GovernanceConfig | None = None) -> dict[str, Any]:
    thresholds = thresholds or EvaluationThresholds.from_env()
    governance = governance or Case5GovernanceConfig.from_env()
    db = SessionLocal()
    try:
        # A production-canary observation is the canonical paired treatment
        # ledger.  A prediction may also have a legacy shadow counterfactual,
        # but that row must never mask or pool with the exact canary cohort.
        identity, predictions, canary_control_predictions, canary_economics, canary_control = _production_canary_rows(
            db, treatment_id,
        )
        if identity:
            report = build_evaluation_report(
                treatment=identity, prediction_rows=predictions,
                economic_rows=canary_economics, runtime_rows=_runtime_rows(db, treatment_id),
                thresholds=thresholds,
            )
            report["production_canary_side_by_side"] = {
                "status": "OBSERVED_OUT_OF_SAMPLE_EARLY_CANARY",
                "control_predictive": multiclass_metrics(canary_control_predictions),
                "treatment_predictive": report["predictive"],
                "control_economic": economic_metrics(canary_control),
                "treatment_economic": economic_metrics(canary_economics),
                "real_money_execution": False,
                "claim": "Observed canary performance; not a causal profit or promotion claim.",
            }
            report["promotion_gate"] = promotion_gate(report, thresholds=thresholds, governance=governance)
            return report

        identity, predictions = _prediction_rows(db, treatment_id)
        if not identity:
            identity, predictions, paper_economics, paper_control = _paper_rows(db, treatment_id)
            if not identity:
                registry = db.query(EvaluationTreatment).filter_by(treatment_id=treatment_id).one_or_none()
                identity = _identity(registry.identity_json) if registry else None
                if not identity:
                    return {"status": "TREATMENT_NOT_FOUND_OR_LEGACY_IDENTITY_INCOMPLETE", "treatment_id": treatment_id}
                report = build_evaluation_report(
                    treatment=identity, prediction_rows=[], economic_rows=[],
                    runtime_rows=_runtime_rows(db, treatment_id), thresholds=thresholds,
                )
                report["promotion_gate"] = promotion_gate(report, thresholds=thresholds, governance=governance)
                return report
            report = build_evaluation_report(treatment=identity, prediction_rows=predictions,
                                             economic_rows=paper_economics, runtime_rows=_runtime_rows(db, treatment_id),
                                             thresholds=thresholds)
            report["paper_trading_side_by_side"] = {
                "status": "EXPERIMENTAL_HYPOTHETICAL_ONLY",
                "control_economic": economic_metrics(paper_control),
                "treatment_economic": economic_metrics(paper_economics),
                "real_money_execution": False,
                "claim": "Observed hypothetical paper-trading performance; not a profit or promotion claim.",
            }
            report["promotion_gate"] = promotion_gate(report, thresholds=thresholds, governance=governance)
            report["promotion_gate"]["deployment_restriction"] = "PAPER_TRADING_EXPERIMENT_NEVER_AUTO_PROMOTES"
            return report
        report = build_evaluation_report(treatment=identity, prediction_rows=predictions,
                                         economic_rows=_candidate_rows(db, treatment_id), runtime_rows=_runtime_rows(db, treatment_id),
                                         thresholds=thresholds)
        report["promotion_gate"] = promotion_gate(report, thresholds=thresholds, governance=governance)
        return report
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Case 5 DeepSeek scientific evaluator; never promotes a treatment")
    parser.add_argument("--treatment-id", required=True)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.treatment_id), indent=2, default=str))
