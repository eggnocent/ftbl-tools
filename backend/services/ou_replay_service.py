"""Immutable O/U replay contracts; no DB/network reads are allowed during replay."""
from __future__ import annotations

import copy
from datetime import datetime
from functools import wraps
import hashlib
import inspect
import json
import logging
import math
import os
import re
from pathlib import Path

from backend.core.ou_probability import PROBABILITY_POLICY_VERSION

ROOT = Path(__file__).resolve().parents[2]
RULES = ("gap", "h2h", "xga", "dci", "pl_redirect", "cross_market", "cup_dampen", "cup_venue_blend")
SCHEMA = "ou_replay_v1"


def json_safe(value):
    def clean(v):
        if isinstance(v, float) and not math.isfinite(v):
            return {"invalid_float": str(v)}
        if isinstance(v, dict):
            return {str(k): clean(x) for k, x in v.items()}
        if isinstance(v, (tuple, list, set, frozenset)):
            return [clean(x) for x in (sorted(v) if isinstance(v, (set, frozenset)) else v)]
        return v
    return json.loads(json.dumps(clean(value), default=lambda v: v.isoformat() if isinstance(v, datetime) else sorted(v) if isinstance(v, (set, frozenset)) else str(v), allow_nan=False))


def digest(value):
    return hashlib.sha256(json.dumps(json_safe(value), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity():
    from backend.core import config
    # Explicit modelling configuration only. Credentials/URLs are never captured.
    prefixes = ("OU_", "GAP_", "SMILE_", "DC_", "DCI_", "BB_", "BEST_BET_", "BTTS_", "PLATT_", "NT_", "AH_", "UEFA_", "EDGE_", "ONE_X_TWO_")
    settings = {k: json_safe(v) for k, v in vars(config).items() if k.startswith(prefixes) and not any(s in k for s in ("KEY", "TOKEN", "SECRET", "URL", "PASSWORD")) and isinstance(v, (str, int, float, bool, tuple, list, dict, set, type(None)))}
    artifacts = {name: (ROOT / name).read_text() if (ROOT / name).exists() else None for name in (
        "platt_coefficients.json", "gap_coefficients.json", "unreliable_leagues.json", "player_glm_coeffs.json")}
    paths = sorted((ROOT / "backend/core").rglob("*.py")) + [ROOT / "backend/services" / name for name in (
        "market_service.py", "llm_service.py", "prediction_service.py", "best_bet_economics_service.py", "best_bet_aggressive_service.py", "deepseek_best_bet_service.py", "ou_replay_service.py", "odds_service.py", "ou_forward_evaluation_service.py", "match_season_service.py", "source_arbitration_service.py", "prediction_readiness_service.py")]
    code = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    env_names = set()
    for path in paths:
        env_names.update(re.findall(r'(?:getenv|environ\.get)\([\'"]([^\'"]+)', path.read_text()))
    settings["runtime_environment"] = {name: os.getenv(name) for name in sorted(env_names)
                                       if not any(part in name for part in ("KEY", "TOKEN", "SECRET", "URL", "PASSWORD", "AUTH", "HOST"))}
    return {"code_hash": digest(code), "config_hash": digest(settings), "artifact_hash": digest(artifacts),
            "config": settings, "artifacts": artifacts, "source_hashes": code}


def outcome(result):
    item = result.get("over_under") or {}
    keys = ("prediction", "line", "gated", "gate_reason", "confidence", "model_probability", "model_pct", "edge", "entry_odds", "quote_source", "execution_status", "economics_status", "best_bet_eligible", "reasoning", "settlement_probabilities", "rule_trace")
    return {"over_under": {k: item.get(k) for k in keys}, "best_bet": copy.deepcopy(result.get("best_bet")),
            "bb_excluded_markets": copy.deepcopy(result.get("bb_excluded_markets"))}


def capture_selector(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        bound = inspect.signature(function).bind(*args, **kwargs)
        bound.apply_defaults()
        inputs = copy.deepcopy(dict(bound.arguments))
        logger = logging.getLogger(__name__)
        logger.info("[OU-Run] production policy=%s", inputs.get("ou_probability_policy") or "canonical")
        result = function(*args, **kwargs)
        if inputs.get("ou_probability_policy") == "legacy_diagnostic" or inputs.get("ou_disabled_rules"):
            return result
        legacy_inputs = copy.deepcopy(inputs)
        legacy_inputs["ou_probability_policy"] = "legacy_diagnostic"
        logger.info("[OU-Run] legacy_diagnostic BEGIN — comparison only")
        legacy = function(**legacy_inputs)
        logger.info("[OU-Run] legacy_diagnostic END — returning production result")
        frozen = json_safe(inputs)
        versions = identity()
        legacy_over = {key: float(value) / 100.0 for key, value in ((inputs.get("poisson_data") or {}).get("ou_legacy_diagnostic") or {}).get("ou_table", {}).items()}
        phase_effects = (legacy_inputs.get("poisson_data") or {}).get("uefa_phase_market_effects") or {}
        if phase_effects.get("over_2_5_probability") is not None:
            legacy_over["2.5"] = phase_effects["over_2_5_probability"] / 100.0
        result["_ou_replay"] = {"legacy_over_probabilities": legacy_over,"schema": SCHEMA, "selector_inputs": frozen, "input_hash": digest(frozen),
                                "versions": versions, "control": outcome(result), "legacy": outcome(legacy)}
        return result
    return wrapped


def persist_snapshot(db, match, result, *, input_quality=None, captured_at=None):
    from backend.models.database import OuReplaySnapshot
    payload = copy.deepcopy(result.get("_ou_replay"))
    if not payload:
        return None
    payload["published"] = outcome(result)
    payload["prediction_id"] = result.get("prediction_id")
    payload["upstream_inputs"] = copy.deepcopy((result.get("poisson_probs") or {}).get("_ou_upstream_inputs"))
    payload["input_quality"] = copy.deepcopy(input_quality or {})
    row = OuReplaySnapshot(match_id=match.id, captured_at=captured_at or datetime.utcnow(), input_hash=payload["input_hash"],
                           code_hash=payload["versions"]["code_hash"], probability_policy_version=PROBABILITY_POLICY_VERSION,
                           payload=json_safe(payload))
    db.add(row)
    db.flush()
    result["ou_replay_snapshot_id"] = row.id
    return row


def baseline_matches(stored, replayed):
    a, b = stored.get("over_under") or {}, replayed.get("over_under") or {}
    for key in ("prediction", "gate_reason", "quote_source", "execution_status"):
        if a.get(key) != b.get(key):
            return False
    if bool(a.get("gated")) != bool(b.get("gated")):
        return False
    for key, tolerance in (("line", 1e-8), ("model_probability", 0.0005), ("entry_odds", 1e-8)):
        av, bv = a.get(key), b.get(key)
        if (av is None) != (bv is None) or (av is not None and abs(float(av) - float(bv)) > tolerance):
            return False
    return True


def replay(payload, rule=None):
    from backend.services.market_service import _python_select_markets
    if rule is not None and rule not in RULES:
        raise ValueError("UNKNOWN_OU_ABLATION")
    missing = [k for k in ("selector_inputs", "input_hash", "versions", "control") if not payload or not payload.get(k)]
    if missing:
        return {"status": "INSUFFICIENT_SNAPSHOT", "missing": missing}
    if digest(payload["selector_inputs"]) != payload["input_hash"]:
        return {"status": "BASELINE_MISMATCH", "reason": "INPUT_HASH_MISMATCH"}
    current = identity()
    if any(payload["versions"].get(k) != current[k] for k in ("code_hash", "config_hash", "artifact_hash")):
        return {"status": "INSUFFICIENT_SNAPSHOT", "missing": ["matching_runtime_versions"]}
    inputs = copy.deepcopy(payload["selector_inputs"])
    control = _python_select_markets.__wrapped__(**copy.deepcopy(inputs))
    if not baseline_matches(payload["control"], control):
        return {"status": "BASELINE_MISMATCH", "reason": "CONTROL_REPLAY_DIFFERS"}
    # Also catch any downstream direction/probability/gate mutation.
    if payload.get("published") and not baseline_matches(payload["published"], control):
        return {"status": "BASELINE_MISMATCH", "reason": "PUBLISHED_SELECTOR_DIFFERS"}
    if rule in ("cup_dampen", "cup_venue_blend"):
        upstream = copy.deepcopy(payload.get("upstream_inputs"))
        if not upstream:
            return {"status": "INSUFFICIENT_SNAPSHOT", "missing": ["pre_transform_lambda_inputs"]}
        from backend.services.llm_service import predict_match
        upstream.update(ou_math_only=True, use_llm_turn1=False, log_queue=None)
        baseline_math = predict_match(**copy.deepcopy(upstream))
        if digest(baseline_math["poisson_data"]["total_distribution"]) != digest(inputs["poisson_data"]["total_distribution"]):
            return {"status": "BASELINE_MISMATCH", "reason": "UPSTREAM_MATH_DIFFERS"}
        if rule == "cup_venue_blend":
            from backend.core.ou_upstream import without_venue_blend
            try:
                upstream["home_stats"], upstream["away_stats"] = without_venue_blend(upstream["home_stats"], upstream["away_stats"])
            except ValueError as exc:
                return {"status": "INSUFFICIENT_SNAPSHOT", "missing": [str(exc)]}
            # UEFA venue neutrality lives at the paired lambda boundary.
            if upstream.get("uefa_phase_policy"):
                upstream["uefa_phase_policy"]["venue_blend"] = 0.0
                if upstream["uefa_phase_policy"].get("candidate_policy"):
                    upstream["uefa_phase_policy"]["candidate_policy"]["venue_blend"] = 0.0

        else:
            upstream["ou_disabled_math_rules"] = ["cup_dampen"]
        alternate_math = predict_match(**upstream)
        alternate_pd = alternate_math["poisson_data"]
        # Carry selector-only provenance from the frozen baseline, then replace
        # the endogenous math/stats produced by the ablated upstream stage.
        inputs["poisson_data"].update(alternate_pd)
        if rule == "cup_venue_blend":
            from backend.core.prediction.selector_xga import _resolve_xga, _xga_ownership
            ownership = {}
            for side in ("home", "away"):
                stats = alternate_math[f"{side}_stats"]
                value, source = _resolve_xga(stats, f"xga_{side}_pm", inputs.get("match_league"))
                inputs[f"{side}_xga_pm"], inputs[f"{side}_xga_source"] = value, source
                inputs[f"{side}_xg_{side}_pm"] = stats.get(f"xg_{side}_pm")
                ownership[side] = _xga_ownership(stats, value, source)
            inputs["poisson_data"]["xga_signal_ownership"] = ownership
    elif rule:
        inputs["ou_disabled_rules"] = [rule]
    candidate = _python_select_markets.__wrapped__(**inputs) if rule else control
    return {"status": "REPLAYABLE", "rule": rule or "control", "control": outcome(control), "candidate": outcome(candidate), "candidate_distribution": inputs["poisson_data"].get("total_distribution") }
