"""Deep module keputusan Over/Under.

Satu interface kecil (`estimate_ou`) di atas implementasi yang dalam: model
distribution -> probabilitas terkalibrasi (anchor pasar) -> arah -> garis ->
keputusan. Arah **selalu** sisi dengan `p_calibrated >= 0.5`, jadi kelas bug
"arah vs probabilitas" hilang by construction. Pure: dependency di-argumen,
hasil di-return, tanpa DB/I-O.

Ini modul baru (`ou_v2`), BUKAN pengganti produksi sampai lolos holdout forward.
Lihat plan: ~/.commandcode/plans/ou-market-consolidation.md
"""
from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_LINES = (2.5, 3.5)


@dataclass(frozen=True)
class OuLine:
    line: float
    over_odds: float
    under_odds: float
    devig_over: float  # implied P(Over) yang sudah di-devig, 0..1


@dataclass(frozen=True)
class OuMarket:
    lines: tuple[OuLine, ...]


@dataclass(frozen=True)
class OuEvidence:
    """Semua in-process: fitur yang sudah dihitung di hulu."""
    total_distribution: dict  # {gol: prob} (kunci boleh str)
    lambda_home: float = 0.0
    lambda_away: float = 0.0
    gap_ou_pct: float | None = None
    h2h_totals: tuple = ()
    xga_home_pm: float | None = None
    xga_away_pm: float | None = None
    dci_score: float | None = None
    league: str = ""


@dataclass(frozen=True)
class OuCalibration:
    """Bobot beku (lihat Phase 3 plan). `model_weight` = λ pada p'=λ·model+(1−λ)·pasar."""
    model_weight: float = 0.5
    abstain_edge: float = 0.005    # edge minimum (fraksi) agar `eligible`
    lines: tuple = DEFAULT_LINES


@dataclass(frozen=True)
class OuDecision:
    side: str | None
    line: float | None
    p_calibrated: float | None    # probabilitas sisi terpilih
    edge: float | None
    eligible: bool
    abstain_reason: str | None
    trace: dict = field(default_factory=dict)


def _p_over(distribution: dict, line: float) -> float:
    return sum(float(p) for g, p in (distribution or {}).items() if int(g) > line)


def _calibrate_over(p_model_over: float, devig_over: float, config: OuCalibration) -> float:
    w = config.model_weight
    return w * p_model_over + (1.0 - w) * devig_over


def estimate_ou(
    evidence: OuEvidence,
    market: OuMarket,
    *,
    config: OuCalibration = OuCalibration(),
) -> OuDecision:
    """Pilih (side, line) lewat satu kebijakan: probabilitas terkalibrasi + argmax edge.

    Invariants:
      1. `side` = sisi dengan `p_calibrated >= 0.5` (tak ada jalur lain).
      2. `edge` diturunkan dari `p_calibrated` dan `devig` garis terpilih.
      3. Tanpa quote -> eligible=False, reason="NO_EXACT_QUOTE".
      4. eligible=False bila `edge < config.abstain_edge`.
    """
    trace: dict = {"config": {"model_weight": config.model_weight,
                              "abstain_edge": config.abstain_edge,
                              "lines": list(config.lines)}, "lines": []}
    if not (evidence.total_distribution or {}):
        return OuDecision(None, None, None, None, False, "NO_DISTRIBUTION", trace)
    if not market.lines:
        return OuDecision(None, None, None, None, False, "NO_EXACT_QUOTE", trace)

    best = None  # (edge, line, side, p_side)
    for ln in market.lines:
        if ln.line not in config.lines:
            continue
        p_model_over = _p_over(evidence.total_distribution, ln.line)
        p_cal_over = _calibrate_over(p_model_over, ln.devig_over, config)
        is_over = p_cal_over >= 0.5
        side = "Over" if is_over else "Under"
        p_side = p_cal_over if is_over else (1.0 - p_cal_over)
        implied_side = ln.devig_over if is_over else (1.0 - ln.devig_over)
        edge = p_side - implied_side
        trace["lines"].append({
            "line": ln.line, "p_model_over": round(p_model_over, 4),
            "p_cal_over": round(p_cal_over, 4), "side": side,
            "p_side": round(p_side, 4), "implied_side": round(implied_side, 4),
            "edge": round(edge, 4),
        })
        if best is None or edge > best[0]:
            best = (edge, ln, side, p_side)

    if best is None:
        return OuDecision(None, None, None, None, False, "NO_ELIGIBLE_LINE", trace)

    edge, ln, side, p_side = best
    eligible = edge >= config.abstain_edge
    return OuDecision(
        side=side, line=ln.line, p_calibrated=round(p_side, 6), edge=round(edge, 6),
        eligible=eligible, abstain_reason=None if eligible else "EDGE_BELOW_ABSTAIN",
        trace=trace,
    )


def settle_line_side(side: str, line: float, home: int, away: int) -> int:
    """1 menang, 0 kalah. O/U .5/whole dari selector selalu biner (tanpa push)."""
    total = home + away
    if side == "Over":
        return 1 if total > line else 0
    return 1 if total < line else 0
