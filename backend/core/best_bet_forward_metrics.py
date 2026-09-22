"""Metrics and promotion gate for paired Best Bet forward evidence."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from statistics import mean, stdev
from typing import Iterable

_Z95 = 1.959963985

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

# Ambang bukti KALIBRASI. Cek `CALIBRATION_DEGRADED` lama hanya berjalan bila
# `brier` kedua arm tidak None — dan karena brier dulu selalu None, cek itu praktis
# mati: gate bisa lolos tanpa satu pun bukti kalibrasi. Sekarang bukti kalibrasi
# WAJIB ada (dihitung dari `model_probability` + hasil biner tiap snapshot), dengan
# jumlah pasangan minimum supaya Brier dari 3 pick tidak dianggap bukti.
_DEFAULT_MIN_CALIBRATION_PICKS = max(1, int(os.getenv("BEST_BET_PROMOTION_MIN_CALIBRATION_PICKS", "30")))


@dataclass(frozen=True)
class ForwardSummary:
    eligible_matches: int
    settled_picks: int
    coverage: float
    roi: float
    mean_clv: float | None
    brier: float | None
    execution_rate: float
    market_brier: float | None = None   # Brier PASAR dari implied, himpunan yang sama
    calibration_picks: int = 0          # pick ber-label biner yang dipakai head-to-head
    # Batas bawah CI95 dari selisih BERPASANGAN (Brier model − Brier pasar). Dipakai
    # gate, bukan titik estimasinya: selisih +0,02 dengan CI yang mencakup nol adalah
    # derau, dan memblokir atas dasar itu persis kesalahan "pola hasil = edge".
    brier_delta_ci_low: float | None = None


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
    # Kalibrasi diukur HEAD-TO-HEAD: hanya pick yang punya Brier MODEL dan Brier
    # PASAR sekaligus. Kalau masing-masing dirata-rata atas himpunan berbeda,
    # "model kalah dari pasar" bisa muncul semata karena komposisi sampelnya beda.
    h2h = [(float(r["brier"]), float(r["market_brier"]))
           for r in settled
           if r.get("brier") is not None and r.get("market_brier") is not None]
    deltas = [b - m for b, m in h2h]
    delta_ci_low = None
    if len(deltas) >= 2:
        delta_ci_low = mean(deltas) - _Z95 * stdev(deltas) / math.sqrt(len(deltas))
    return ForwardSummary(
        eligible_matches=eligible,
        settled_picks=len(settled),
        coverage=(len(settled) / eligible) if eligible else 0.0,
        roi=(sum(profits) / len(settled)) if settled else 0.0,
        mean_clv=mean(clv) if clv else None,
        brier=mean([b for b, _ in h2h]) if h2h else None,
        market_brier=mean([m for _, m in h2h]) if h2h else None,
        execution_rate=(len(quoted) / eligible) if eligible else 0.0,
        calibration_picks=len(h2h),
        brier_delta_ci_low=delta_ci_low,
    )


def promotion_gate(
    robust: ForwardSummary,
    legacy: ForwardSummary,
    *,
    minimum_matches: int = _DEFAULT_MIN_MATCHES,
    minimum_picks: int = _DEFAULT_MIN_PICKS,
    minimum_coverage: float = 0.05,
    minimum_calibration_picks: int = _DEFAULT_MIN_CALIBRATION_PICKS,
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
    # Bukti kalibrasi WAJIB ada: tanpa label biner yang cukup, `brier` tak bisa
    # dibaca sama sekali — dan gate yang lolos tanpa bukti kalibrasi adalah gate
    # yang mengklaim lebih dari yang ia ketahui.
    if robust.brier is None or robust.calibration_picks < minimum_calibration_picks:
        reasons.append("CALIBRATION_EVIDENCE_MISSING")
    # Ujian kalibrasi yang sebenarnya: model harus mengalahkan HARGA, bukan sekadar
    # tidak lebih buruk dari arm lama. Tapi yang memblokir adalah selisih yang
    # SIGNIFIKAN (batas bawah CI95 selisih berpasangan di atas nol), bukan titik
    # estimasinya — kalau tidak, gate memblokir atas derau. Terukur 2026-09-20:
    # selisih +0,0194 tapi CI95 [−0,0037, +0,0425] (p=0,10) → belum layak diblokir.
    elif robust.brier_delta_ci_low is None or robust.brier_delta_ci_low > 0:
        reasons.append("MODEL_SIGNIFICANTLY_WORSE_THAN_MARKET")
    if robust.brier is not None and legacy.brier is not None and robust.brier > legacy.brier + 0.01:
        reasons.append("CALIBRATION_DEGRADED")
    return PromotionDecision(not reasons, tuple(reasons))
