"""Metrics and promotion gate for paired Best Bet forward evidence."""

from __future__ import annotations

import os
from dataclasses import dataclass
from statistics import mean
from typing import Iterable

# Ambang bukti-minimum untuk gate promosi arm Best Bet.
#
# 1000 → 100 (2026-09-20): anggaran scrape/API tidak cukup untuk mengumpulkan
# 1000 match forward sebelum arm bisa dinilai sama sekali, sehingga gate-nya
# praktis tak pernah bisa dievaluasi — dan gate yang tak bisa dievaluasi tak
# melindungi apa pun. 100 dipilih agar sejalan dengan `minimum_picks` (yang memang
# sudah 100) dan masih cukup untuk ROI/CLV indikatif, TAPI itu berarti lantai
# buktinya jauh lebih tipis: keputusan promosi di 100 sampel jauh lebih berisik.
#
# Ditimpa lewat env (`BEST_BET_PROMOTION_MIN_MATCHES`) kalau anggaran/sampel
# berubah, tanpa perlu mengedit kode. Nilai dibaca saat import (pola sama dengan
# `_OU_EDGE_FLOOR_CFG`), jadi perubahan env butuh proses baru.
_DEFAULT_MIN_MATCHES = max(1, int(os.getenv("BEST_BET_PROMOTION_MIN_MATCHES", "100")))
_DEFAULT_MIN_PICKS = max(1, int(os.getenv("BEST_BET_PROMOTION_MIN_PICKS", "100")))


@dataclass(frozen=True)
class ForwardSummary:
    eligible_matches: int
    settled_picks: int
    coverage: float
    roi: float
    mean_clv: float | None
    brier: float | None
    execution_rate: float


@dataclass(frozen=True)
class PromotionDecision:
    eligible: bool
    reasons: tuple[str, ...]


def summarize(rows: Iterable[dict]) -> ForwardSummary:
    rows = list(rows)
    eligible = len(rows)
    settled = [r for r in rows if r.get("profit_units") is not None]
    quoted = [r for r in rows if r.get("active_odds") is not None]
    profits = [float(r["profit_units"]) for r in settled]
    clv = [float(r["clv"]) for r in settled if r.get("clv") is not None]
    brier = [float(r["brier"]) for r in settled if r.get("brier") is not None]
    return ForwardSummary(
        eligible_matches=eligible,
        settled_picks=len(settled),
        coverage=(len(settled) / eligible) if eligible else 0.0,
        roi=(sum(profits) / len(settled)) if settled else 0.0,
        mean_clv=mean(clv) if clv else None,
        brier=mean(brier) if brier else None,
        execution_rate=(len(quoted) / eligible) if eligible else 0.0,
    )


def promotion_gate(
    robust: ForwardSummary,
    legacy: ForwardSummary,
    *,
    minimum_matches: int = _DEFAULT_MIN_MATCHES,
    minimum_picks: int = _DEFAULT_MIN_PICKS,
    minimum_coverage: float = 0.05,
) -> PromotionDecision:
    reasons: list[str] = []
    if robust.eligible_matches < minimum_matches:
        reasons.append("INSUFFICIENT_FORWARD_MATCHES")
    if robust.settled_picks < minimum_picks:
        reasons.append("INSUFFICIENT_SETTLED_PICKS")
    if robust.coverage < minimum_coverage:
        reasons.append("COVERAGE_TOO_LOW")
    if robust.execution_rate < 0.95:
        reasons.append("EXECUTION_RATE_TOO_LOW")
    if robust.roi < legacy.roi - 0.02:
        reasons.append("ROI_WORSE_THAN_LEGACY")
    if robust.mean_clv is None or robust.mean_clv <= 0.0:
        reasons.append("CLV_NOT_POSITIVE")
    if robust.brier is not None and legacy.brier is not None and robust.brier > legacy.brier + 0.01:
        reasons.append("CALIBRATION_DEGRADED")
    return PromotionDecision(not reasons, tuple(reasons))
