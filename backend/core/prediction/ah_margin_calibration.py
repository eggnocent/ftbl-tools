"""Leak-safe, serialisable calibration helpers for AH margin probabilities."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable


def _clip(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _pava(points: list[tuple[float, float, float]]) -> list[dict[str, float]]:
    """Pool adjacent violators for weighted monotone calibration knots."""
    blocks: list[dict[str, float]] = []
    for probability, outcome, weight in sorted(points):
        blocks.append({"x": probability, "y": outcome, "weight": weight})
        while len(blocks) >= 2 and blocks[-2]["y"] > blocks[-1]["y"]:
            left, right = blocks[-2], blocks[-1]
            total_weight = left["weight"] + right["weight"]
            merged = {
                "x": (left["x"] * left["weight"] + right["x"] * right["weight"]) / total_weight,
                "y": (left["y"] * left["weight"] + right["y"] * right["weight"]) / total_weight,
                "weight": total_weight,
            }
            blocks[-2:] = [merged]
    return blocks


def _fit_isotonic(rows: list[dict[str, Any]]) -> dict[str, Any]:
    points = []
    for row in rows:
        try:
            probability = _clip(float(row["model_probability"]))
            outcome = _clip(float(row["outcome"]))
        except (KeyError, TypeError, ValueError):
            continue
        points.append((probability, outcome, 1.0))
    blocks = _pava(points)
    return {
        "type": "isotonic_pava",
        "knots": [{"x": round(block["x"], 8), "y": round(_clip(block["y"]), 8)} for block in blocks],
        "n": len(points),
    }


def apply_isotonic(model: dict[str, Any], probability: float) -> float:
    """Apply a fitted monotone calibrator with endpoint clamping."""
    value = _clip(probability)
    knots = model.get("knots") or []
    if not knots:
        return value
    if value <= knots[0]["x"]:
        return _clip(knots[0]["y"])
    if value >= knots[-1]["x"]:
        return _clip(knots[-1]["y"])
    for left, right in zip(knots, knots[1:]):
        if left["x"] <= value <= right["x"]:
            if right["x"] == left["x"]:
                return _clip((left["y"] + right["y"]) / 2.0)
            ratio = (value - left["x"]) / (right["x"] - left["x"])
            return _clip(left["y"] + ratio * (right["y"] - left["y"]))
    return value


def fit_margin_calibration(
    rows: Iterable[dict[str, Any]],
    *,
    min_bucket: int = 300,
    prior_strength: float = 50.0,
) -> dict[str, Any]:
    """Fit global isotonic calibration and conservative bucket summaries.

    Bucket calibrators are only eligible for use when enough samples exist.  A
    small bucket is explicitly marked as a global fallback rather than silently
    overfitting its observed hit rate.
    """
    valid = []
    for row in rows:
        try:
            p = _clip(float(row["model_probability"]))
            y = 1.0 if float(row["outcome"]) > 0.5 else 0.0
        except (KeyError, TypeError, ValueError):
            continue
        valid.append({**row, "model_probability": p, "outcome": y})
    if not valid:
        empty = {"type": "isotonic_pava", "knots": [], "n": 0}
        return {"global": empty, "buckets": {}, "metadata": {"fit_type": "isotonic_pava", "n_rows": 0}}

    global_model = _fit_isotonic(valid)
    global_rate = sum(row["outcome"] for row in valid) / len(valid)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in valid:
        grouped[str(row.get("bucket") or "global")].append(row)

    buckets: dict[str, dict[str, Any]] = {}
    for bucket, bucket_rows in sorted(grouped.items()):
        n = len(bucket_rows)
        raw_rate = sum(row["outcome"] for row in bucket_rows) / n
        shrunk_rate = (n * raw_rate + prior_strength * global_rate) / (n + prior_strength)
        if n >= min_bucket:
            buckets[bucket] = {
                "source": "bucket_isotonic",
                "n": n,
                "raw_rate": round(raw_rate, 8),
                "shrunk_rate": round(shrunk_rate, 8),
                "model": _fit_isotonic(bucket_rows),
            }
        else:
            buckets[bucket] = {
                "source": "global_fallback",
                "n": n,
                "raw_rate": round(raw_rate, 8),
                "shrunk_rate": round(shrunk_rate, 8),
            }
    return {
        "global": global_model,
        "buckets": buckets,
        "metadata": {
            "fit_type": "isotonic_pava",
            "n_rows": len(valid),
            "min_bucket": min_bucket,
            "prior_strength": prior_strength,
            "global_rate": round(global_rate, 8),
        },
    }
