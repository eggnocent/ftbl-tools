"""Deterministic betting economics used by Best Bet selection.

The selector must rank executable contracts by return, not by hit-rate proxies.
This module deliberately has no database or model-service dependency so that
the same calculations can be used by production, shadow evaluation, and tests.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from math import isfinite
from typing import Iterable

__all__ = [
    "POLICY_EXCLUDED_MARKETS",
    "BettingContract",
    "RobustBetScore",
    "evaluate_contract",
    "evaluate_candidates",
]

# Market yang TIDAK PERNAH boleh jadi Best Bet, apa pun EV-nya.
#
# Ini kebijakan tingkat-MARKET, bukan penilaian per-kontrak — karena itu ia hidup
# di sini (satu sumber kebenaran) dan dibaca BAIK oleh jalur legacy `conf × prior`
# di `market_service._python_select_markets` MAUPUN oleh selektor robust-EV di
# `best_bet_economics_service`. Sebelum 2026-08-09 keduanya punya daftar sendiri:
# jalur legacy mengecualikannya secara STRUKTURAL (loop `_bb_scores` hanya
# mengiterasi 4 market), sementara selektor ekonomi membangun kandidat dari
# keenam market dan hanya menyaring `gated`. Karena `1x2` ter-`gated` cuma 0,1%
# dan `eu_handicap` 1,4% di korpus, pengecualian itu praktis lenyap begitu arm
# `robust_ev_production` aktif — terukur 3 dari 13 match upcoming menghasilkan
# `best_bet=eu_handicap`.
#
# Alasan tiap market (lihat CLAUDE.md untuk bukti lengkapnya):
#   1x2          — akurasi 49,6% (terendah dari 6 market) + *argmax collapse*:
#                  Draw hanya 6,8% dari pick vs base rate 26,2%, jadi `argmax(p)`
#                  secara sistematis membuang seri. Hvattum & Arntzen (2010)
#                  mengevaluasi 1x2 lewat RPS justru karena hit-rate menyesatkan.
#   eu_handicap  — tak punya edge terbukti (audit NT + audit kelas-2); seluruh
#                  implied EU sintetis karena 1xBet tak pernah menguotasi EU
#                  handicap, dan garis 0 sudah di-retire karena menduplikasi 1x2.
#   double_chance — lihat blok audit di bawah (2026-08-17).
#
# Semuanya TETAP dihitung dan dilaporkan sebagai analisis — yang dilarang hanya
# menjadikannya taruhan yang direkomendasikan.
#
# ── double_chance, audit 2026-08-17 ──────────────────────────────────────────
# Dikeluarkan bukan karena market-nya buruk (DC hit 70,7%; 87,8% saat pick 1x2
# kita sepakat dengan favorit pasar) melainkan karena SATU-SATUNYA aturan
# seleksi yang kita punya berjalan TERBALIK.
#
# `_DC_EDGE_FLOOR = 5.0` di `market_service` dimaksudkan menyaring DC yang
# underpriced. Terukur di 301 prediksi DC ber-kuotasi (13 Jun–16 Agu), ia justru
# meloloskan separuh yang kalah dan membuang separuh yang menang — monoton, jadi
# tak ada nilai floor yang menolong:
#
#     edge ≥ 0   n=142  hit 66,2%   EV −1,0%
#     edge ≥ 5   n= 92  hit 57,6%   EV −8,2%    ← floor lama
#     edge ≥10   n= 53  hit 43,4%   EV −23,7%
#     edge ≥15   n= 26  hit 34,6%   EV −32,7%
#
# (EV di atas dihitung di harga TANPA vig = batas ATAS profitabilitas; harga
# nyata lebih buruk.) Leak-free memperkuat, bukan melemahkan: edge ≥5 turun ke
# 50,0% / EV −20,8%, sementara edge <5 naik ke 90,7% / EV +16,9%. Di harga NYATA
# (`entry_odds`, vig terukur ~6%): edge ≥5 → ROI −22,4% (n=45); edge <5 → +4,1%
# (n=72). CI kedua kelompok tak bersinggungan di potongan mana pun.
#
# SEBABNYA, dan ini yang membuat keputusannya bukan sekadar tuning ambang:
#   * model DC kita DIKALAHKAN pasar — Brier 0,1781 vs 0,1395 (leak-free). Kalau
#     estimator kita lebih buruk, "edge besar" menandai kita menyimpang jauh
#     dari estimator yang lebih baik, jadi ia pertanda KITA salah.
#   * "edge tinggi" praktis cuma label untuk 1x2 kontrarian:
#         1x2 sepakat favorit pasar  n=181  hit 87,8%  edge rata −3,2pp
#         1x2 beda dari pasar        n= 46  hit 45,7%  edge rata +12,6pp
#     dan 1x2 kita hanya 42,6% akurat, jadi kontrarian adalah titik terlemah.
#
# Penyakit yang sama sudah tercatat untuk BTTS ("|edge| besar → hit TURUN").
#
# SENGAJA TIDAK dilakukan: membalik floor jadi ceiling (`edge < 5`). Ambangnya
# akan dipilih dari sapuan di data yang sama — persis kesalahan prior karangan
# 0.55 yang dicabut 2026-08-09 — dan semantiknya tak koheren (memasang taruhan
# justru saat model sendiri bilang tak ada value). Angka +4,1% itu n=72 ber-CI
# lebar, dan sebagiannya bisa artefak de-vig: kalibrasi menunjukkan implied
# pasar di rentang favorit (75-85%) menghasilkan aktual 89,5%, indikasi de-vig
# sum-2 kita over-correct.
#
# Killswitch `DC_BEST_BET_LEGACY=1` memulihkan DC sebagai kandidat best-bet
# (kembali digerbangi `_DC_EDGE_FLOOR`). SENGAJA tidak ditaruh di `.env`:
# `load_dotenv()` jalan saat import, jadi satu baris nyasar akan diam-diam
# mengunci produksi ke arm lama.
_DC_BEST_BET_LEGACY = os.environ.get("DC_BEST_BET_LEGACY", "0").lower() in (
    "1", "true", "yes",
)

POLICY_EXCLUDED_MARKETS: frozenset[str] = frozenset(
    {"1x2", "eu_handicap"} | (set() if _DC_BEST_BET_LEGACY else {"double_chance"})
)
BB_EXTREME_REFERENCE_EDGE_PP = 20.0


@dataclass(frozen=True)
class BettingContract:
    """A fully specified quote and its settlement profit distribution.

    ``profit_by_outcome`` is net profit per one unit stake.  A push is therefore
    represented by 0, while half-win/half-loss are represented by their exact
    Asian settlement profit (not by a boolean result).
    """

    market: str
    selection: str
    contract_key: str
    odds: float
    probabilities: tuple[float, ...]
    profit_by_outcome: tuple[float, ...]
    quote_source: str = ""
    line: float | None = None


@dataclass(frozen=True)
class RobustBetScore:
    expected_value: float
    robust_expected_value: float
    implied_probability: float
    uncertainty_radius: float
    eligible: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class _CandidateScore:
    contract: BettingContract
    score: RobustBetScore


def _validate(contract: BettingContract) -> list[str]:
    reasons: list[str] = []
    if not isfinite(contract.odds) or contract.odds <= 1.01:
        reasons.append("INVALID_EXECUTABLE_ODDS")
    if not contract.quote_source:
        reasons.append("QUOTE_SOURCE_MISSING")
    if len(contract.probabilities) != len(contract.profit_by_outcome):
        reasons.append("OUTCOME_VECTOR_LENGTH_MISMATCH")
    if not contract.probabilities:
        reasons.append("OUTCOME_VECTOR_EMPTY")
    if any((not isfinite(p) or p < 0.0 or p > 1.0) for p in contract.probabilities):
        reasons.append("INVALID_PROBABILITY_VECTOR")
    if any(not isfinite(v) for v in contract.profit_by_outcome):
        reasons.append("INVALID_SETTLEMENT_VECTOR")
    total = sum(contract.probabilities)
    if abs(total - 1.0) > 1e-6:
        reasons.append("PROBABILITY_VECTOR_NOT_NORMALIZED")
    return reasons


def evaluate_contract(
    contract: BettingContract,
    *,
    uncertainty_radius: float = 0.0,
    execution_cost_buffer: float = 0.005,
    minimum_robust_ev: float = 0.02,
) -> RobustBetScore:
    """Evaluate a contract using a conservative worst-case probability set.

    The uncertainty set is an L1 ball around the calibrated probability vector.
    For a linear payoff, its worst-case expected value is:

        p·payoff - radius/2 * (max(payoff) - min(payoff))

    This preserves AH quarter-line economics and prevents a high hit-rate,
    low-price contract from winning merely because its outcome is common.
    """

    reasons = _validate(contract)
    radius = max(0.0, min(float(uncertainty_radius), 2.0))
    if not isfinite(execution_cost_buffer) or execution_cost_buffer < 0:
        reasons.append("INVALID_EXECUTION_COST_BUFFER")
        execution_cost_buffer = 0.0
    if not isfinite(minimum_robust_ev):
        reasons.append("INVALID_MINIMUM_ROBUST_EV")
        minimum_robust_ev = 0.02

    implied = 1.0 / contract.odds if contract.odds > 1.01 else 0.0
    if reasons:
        return RobustBetScore(0.0, 0.0, implied, radius, False, tuple(reasons))

    expected = sum(p * payoff for p, payoff in zip(
        contract.probabilities, contract.profit_by_outcome
    ))
    spread = max(contract.profit_by_outcome) - min(contract.profit_by_outcome)
    robust = expected - (radius / 2.0) * spread - execution_cost_buffer
    if robust < minimum_robust_ev:
        reasons.append("ROBUST_EV_BELOW_THRESHOLD")
    return RobustBetScore(
        expected_value=expected,
        robust_expected_value=robust,
        implied_probability=implied,
        uncertainty_radius=radius,
        eligible=not reasons,
        reasons=tuple(reasons),
    )


def evaluate_candidates(
    contracts: Iterable[BettingContract],
    *,
    uncertainty_by_key: dict[str, float] | None = None,
    execution_cost_buffer: float = 0.005,
    minimum_robust_ev: float = 0.02,
) -> tuple[RobustBetScore | None, list[tuple[BettingContract, RobustBetScore]]]:
    """Score candidates and return the best eligible contract plus diagnostics.

    Equivalent contracts must share ``contract_key``.  The first candidate is
    retained deterministically; callers should construct canonical contracts
    before invoking this function.
    """

    seen: set[str] = set()
    scored: list[tuple[BettingContract, RobustBetScore]] = []
    for contract in contracts:
        if contract.contract_key in seen:
            continue
        seen.add(contract.contract_key)
        score = evaluate_contract(
            contract,
            uncertainty_radius=(uncertainty_by_key or {}).get(contract.contract_key, 0.0),
            execution_cost_buffer=execution_cost_buffer,
            minimum_robust_ev=minimum_robust_ev,
        )
        scored.append((contract, score))
    eligible = [item for item in scored if item[1].eligible]
    best = max(eligible, key=lambda item: (item[1].robust_expected_value, item[1].expected_value), default=None)
    return (best[1] if best else None), scored
