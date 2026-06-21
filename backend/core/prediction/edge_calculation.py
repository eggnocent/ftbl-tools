"""
Shared market-edge calculation — Phase 20.5.

Single source of truth for "edge" across every shadow/audit tool. Before this,
each tool computed edge slightly differently (pure-Poisson vs NB engine, raw
implied vs selector devig), which made cross-tool case studies inconsistent.

  edge                  = model_prob - devig_implied_prob
  required_prob_to_pass = devig_implied_prob + required_edge
  passes_threshold      = model_prob >= required_prob_to_pass

No alternate formula. No market-specific shortcut. Pure arithmetic.
"""
from __future__ import annotations

# Default selector edge floor for TOTALS (kept in sync with shadow selector).
DEFAULT_REQUIRED_EDGE = 0.05


def calculate_market_edge(
    model_prob: float | None,
    devig_implied_prob: float | None,
    required_edge: float = DEFAULT_REQUIRED_EDGE,
) -> dict:
    """Canonical edge + pass decision. None inputs → available=False, no fabrication."""
    if model_prob is None or devig_implied_prob is None:
        return {
            "available": False,
            "reason": "MODEL_PROB_OR_IMPLIED_MISSING",
            "model_prob": model_prob,
            "devig_implied_prob": devig_implied_prob,
            "edge": None,
            "required_edge": required_edge,
            "required_prob_to_pass": None,
            "passes_threshold": False,
        }
    mp = float(model_prob)
    imp = float(devig_implied_prob)
    edge = round(mp - imp, 4)
    required_prob = round(imp + required_edge, 4)
    return {
        "available": True,
        "model_prob": round(mp, 4),
        "devig_implied_prob": round(imp, 4),
        "edge": edge,
        "required_edge": required_edge,
        "required_prob_to_pass": required_prob,
        "passes_threshold": mp >= required_prob,
    }
