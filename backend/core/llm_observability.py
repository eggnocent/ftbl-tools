"""Case 6 provider-cost observability primitives.

Pure functions only: recording is observational and cannot alter prediction,
market economics, eligibility, stake, or Case 5 promotion state.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Any, Iterable, Mapping


PURPOSES = frozenset({
    "canonical_turn1", "1x2_context", "ah_candidate_assessment", "ou_candidate_assessment",
    "context_brief", "consensus_probe", "schema_repair", "legacy_fallback", "single_shot_fallback",
    "ai_analysis", "v32_shadow_mirror", "deepseek_best_bet_selection",
})
ERROR_TAXONOMY = frozenset({
    "PROVIDER_TIMEOUT", "PROVIDER_RATE_LIMIT", "PROVIDER_5XX", "PROVIDER_AUTH", "PROVIDER_CONNECTION",
    "SCHEMA_INVALID", "EVIDENCE_INVALID", "CANDIDATE_MISMATCH", "DEADLINE_EXCEEDED", "BUDGET_EXHAUSTED",
    "CIRCUIT_OPEN", "CANCELLED", "SUPERSEDED", "UNKNOWN",
})
_SECRET_KEY = re.compile(r"(?:api[_-]?key|authorization|secret|token|password)", re.I)


def normalize_purpose(value: str) -> str:
    aliases = {
        "canonical": "canonical_turn1", "canonical_reasoning": "canonical_turn1",
        "1x2_context_assessment": "1x2_context", "ah_candidate": "ah_candidate_assessment",
        "ou_candidate": "ou_candidate_assessment", "schema_fallback": "schema_repair",
    }
    return aliases.get(value, value if value in PURPOSES else "legacy_fallback")


def normalize_error(error: Any) -> str:
    text = str(error or "").lower()
    if "schema" in text or "json" in text or "contract" in text: return "SCHEMA_INVALID"
    if "evidence" in text: return "EVIDENCE_INVALID"
    if "candidate" in text and "mismatch" in text: return "CANDIDATE_MISMATCH"
    if "circuit" in text: return "CIRCUIT_OPEN"
    if "deadline" in text: return "DEADLINE_EXCEEDED"
    if "budget" in text or "global_budget" in text: return "BUDGET_EXHAUSTED"
    if "supersed" in text: return "SUPERSEDED"
    if "cancel" in text: return "CANCELLED"
    if "429" in text or "rate limit" in text: return "PROVIDER_RATE_LIMIT"
    if "401" in text or "403" in text or "auth" in text: return "PROVIDER_AUTH"
    if any(token in text for token in ("502", "503", "504", "5xx", "server error")): return "PROVIDER_5XX"
    if "timeout" in text or "timed out" in text: return "PROVIDER_TIMEOUT"
    if "connection" in text or "connect" in text or "dns" in text: return "PROVIDER_CONNECTION"
    return "UNKNOWN"


def safe_metadata(value: Any) -> Any:
    """Drop secrets recursively; raw prompts are intentionally never admitted."""
    if isinstance(value, Mapping):
        return {str(key): safe_metadata(item) for key, item in value.items()
                if not _SECRET_KEY.search(str(key)) and str(key).lower() not in {"prompt", "messages", "authorization_header"}}
    if isinstance(value, list): return [safe_metadata(item) for item in value]
    return value


def prompt_metadata(messages: list[Mapping[str, Any]] | None) -> dict[str, int]:
    """Hash/size only; caller must never persist prompt content here."""
    raw = json.dumps(messages or [], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"prompt_chars": len(raw), "prompt_bytes": len(raw.encode("utf-8"))}


class PricingRegistry:
    """Versioned explicit price lookup.  No cross-model fallback is permitted."""
    def __init__(self, payload: Mapping[str, Any]):
        self.version = str(payload.get("pricing_version") or "unknown")
        self.entries = list(payload.get("entries") or [])

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PricingRegistry":
        path = Path(path or os.getenv("LLM_PRICING_REGISTRY", "config/llm_pricing.json"))
        if not path.exists(): return cls({"pricing_version": "missing", "entries": []})
        return cls(json.loads(path.read_text()))

    def lookup(self, *, provider: str | None, model: str | None, at: str | None = None) -> dict[str, Any] | None:
        candidates = [entry for entry in self.entries if entry.get("provider") == provider and entry.get("model") == model]
        if at:
            candidates = [entry for entry in candidates if str(entry.get("effective_from") or "") <= at]
        return max(candidates, key=lambda entry: str(entry.get("effective_from") or ""), default=None)

    def estimate(self, *, provider: str | None, model: str | None, input_tokens: int | None,
                 output_tokens: int | None, reasoning_tokens: int | None, cached_input_tokens: int | None,
                 at: str | None = None) -> dict[str, Any]:
        entry = self.lookup(provider=provider, model=model, at=at)
        if entry is None:
            return {"estimated_cost": None, "currency": "USD", "pricing_version": self.version,
                    "pricing_status": "COST_PRICING_UNKNOWN"}
        if entry.get("input_cost_per_million") is None or entry.get("output_cost_per_million") is None:
            return {"estimated_cost": None, "currency": entry.get("currency", "USD"), "pricing_version": self.version,
                    "pricing_status": "COST_PRICING_UNKNOWN", "price_snapshot": safe_metadata(entry)}
        # Missing usage is never silently guessed.  Cache is priced separately
        # only when the provider exposed cached tokens and registry specifies it.
        if input_tokens is None or output_tokens is None:
            return {"estimated_cost": None, "currency": entry.get("currency", "USD"), "pricing_version": self.version,
                    "pricing_status": "USAGE_UNAVAILABLE", "price_snapshot": safe_metadata(entry)}
        cached = cached_input_tokens if cached_input_tokens is not None else 0
        non_cached = max(0, input_tokens - cached)
        cost = non_cached * float(entry["input_cost_per_million"]) / 1_000_000
        if cached:
            if entry.get("cached_input_cost_per_million") is None:
                # Cache usage is known but its distinct price is not: retain the
                # standard input price, explicitly labelled rather than invented.
                cost += cached * float(entry["input_cost_per_million"]) / 1_000_000
            else:
                cost += cached * float(entry["cached_input_cost_per_million"]) / 1_000_000
        cost += output_tokens * float(entry["output_cost_per_million"]) / 1_000_000
        if reasoning_tokens is not None and entry.get("reasoning_billed_separately"):
            rate = entry.get("reasoning_cost_per_million")
            if rate is None:
                return {"estimated_cost": None, "currency": entry.get("currency", "USD"), "pricing_version": self.version,
                        "pricing_status": "REASONING_PRICE_UNKNOWN", "price_snapshot": safe_metadata(entry)}
            cost += reasoning_tokens * float(rate) / 1_000_000
        return {"estimated_cost": round(cost, 10), "currency": entry.get("currency", "USD"),
                "pricing_version": self.version, "pricing_status": "PRICED", "price_snapshot": safe_metadata(entry)}


def percentile(values: Iterable[float | int], q: float) -> float | None:
    ordered = sorted(float(value) for value in values if value is not None)
    if not ordered: return None
    return round(ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * q) - 1))], 6)


def distribution(values: Iterable[float | int]) -> dict[str, Any]:
    values = [float(value) for value in values if value is not None]
    return {"n": len(values), "mean": round(sum(values) / len(values), 8) if values else None,
            "median": round(float(median(values)), 8) if values else None, "p50": percentile(values, .50),
            "p90": percentile(values, .90), "p95": percentile(values, .95),
            "p99": percentile(values, .99) if len(values) >= 100 else None,
            "max": max(values) if values else None}


def aggregate_attempts(attempts: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    attempts = list(attempts); n = len(attempts)
    costs = [float(row["estimated_cost"]) for row in attempts if isinstance(row.get("estimated_cost"), (int, float))]
    def total(key: str) -> int | None:
        values = [row.get(key) for row in attempts if isinstance(row.get(key), int)]
        return sum(values) if values else None
    statuses = Counter(str(row.get("status") or "UNKNOWN") for row in attempts)
    errors = Counter(row.get("error_class") for row in attempts if row.get("error_class"))
    def error_rate(code: str) -> float | None:
        return round(errors.get(code, 0) / n, 8) if n else None
    input_total, output_total, reasoning_total, cached_total = total("input_tokens"), total("output_tokens"), total("reasoning_tokens"), total("cached_input_tokens")
    return {"provider_attempts": n, "provider_success_rate": round(statuses.get("SUCCESS", 0) / n, 8) if n else None,
            "total_input_tokens": input_total, "total_output_tokens": output_total,
            "total_reasoning_tokens": reasoning_total, "total_cached_input_tokens": cached_total,
            "reasoning_to_output_ratio": round(reasoning_total / output_total, 8) if reasoning_total is not None and output_total else None,
            "cached_to_input_ratio": round(cached_total / input_total, 8) if cached_total is not None and input_total else None,
            "total_estimated_cost": round(sum(costs), 10) if costs and len(costs) == n else None,
            "attempt_latency": distribution(row.get("latency_ms") for row in attempts), "error_breakdown": dict(errors),
            "quality_metrics": {"retry_rate": round(sum(max(0, int(row.get("retry_index") or 0)) > 0 or row.get("status") == "RETRIED" for row in attempts) / n, 8) if n else None,
                                "schema_invalid_rate": error_rate("SCHEMA_INVALID"), "unsupported_claim_rate": None,
                                "invalid_evidence_rate": error_rate("EVIDENCE_INVALID"), "lookahead_violation_rate": None,
                                "candidate_mismatch_rate": error_rate("CANDIDATE_MISMATCH"), "deadline_exceeded_rate": error_rate("DEADLINE_EXCEEDED"),
                                "budget_exhausted_rate": error_rate("BUDGET_EXHAUSTED"), "circuit_open_rate": error_rate("CIRCUIT_OPEN"),
                                "stale_or_superseded_rate": error_rate("SUPERSEDED"),
                                "unavailable_assessment_rate": round(statuses.get("UNAVAILABLE", 0) / n, 8) if n else None},}


def operational_report(attempts: Iterable[Mapping[str, Any]], logical_calls: Iterable[Mapping[str, Any]],
                       predictions: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Dashboard-ready descriptive report; intentionally no composite score."""
    attempts, logical_calls, predictions = list(attempts), list(logical_calls), list(predictions)
    def by(rows, key, summarize):
        groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for row in rows: groups[str(row.get(key) or "unavailable")].append(row)
        return {name: summarize(values) for name, values in sorted(groups.items())}
    return {
        "overall": {"predictions": len(predictions), "logical_calls": len(logical_calls), **aggregate_attempts(attempts),
                    "prediction_llm_contribution": distribution(row.get("llm_wall_clock_ms") for row in predictions),
                    "average_cost_per_prediction": (round(sum(float(row.get("total_estimated_cost") or 0) for row in predictions) / len(predictions), 10) if predictions else None)},
        "by_treatment": by(attempts, "treatment_id", aggregate_attempts),
        "by_purpose": by(attempts, "purpose", aggregate_attempts),
        "by_provider_model": by(attempts, "provider_model", aggregate_attempts),
        "note": "Descriptive cost/latency/quality observability only; no prediction or promotion change.",
    }
