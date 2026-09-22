"""Kalibrasi probabilitas pipeline vs pasar — gerbang kejujuran untuk `edge`.

Kenapa ada
----------
Pipeline menerbitkan `model_probability` dan `edge = model_prob − implied pasar`.
Keduanya hanya bermakna kalau probabilitas model benar-benar lebih baik daripada
pasar. Diukur 2026-09-22 pada pick produksi yang sudah settled (O/U n=386, AH n=315):

    OU: Brier model 0.2436 vs pasar 0.2247 → selisih +0.0189  CI95 [+0.0086,+0.0295]
    AH: Brier model 0.2441 vs pasar 0.2304 → selisih +0.0137  CI95 [+0.0019,+0.0254]

Selisih positif = Brier model LEBIH BURUK. Jadi pada korpus itu pasar secara
signifikan lebih terkalibrasi daripada model — artinya `edge` yang diterbitkan
sebagian besar adalah overconfidence model, bukan nilai.

Modul ini mengukurnya dengan benar
----------------------------------
Bootstrap BERPASANGAN (baris yang sama, dua prediktor) — membandingkan dua rata-rata
Brier dari sampel berbeda akan melebihkan presisi, dan itu cara termudah menipu diri
sendiri saat mengklaim "model lebih baik".

`push` DIKELUARKAN dari korpus (bukan dihitung sebagai kalah): memasukkan push akan
membuat frekuensi menang terlihat lebih rendah dari yang sebenarnya.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Iterable, Sequence

TOTALS = "totals"
SPREADS = "spreads"

# Arm selector yang benar-benar diterbitkan produksi. Arm shadow/prototipe
# (mis. `price_aware_shadow_v1`) TIDAK boleh masuk — ia bukan taruhan nyata.
PRODUCTION_ARMS: dict[str, tuple[str, ...]] = {
    SPREADS: ("target_matched_exact_v2",),
    TOTALS: ("production_exact_v1", "production_canonical_v1"),
}

DEFAULT_ITERATIONS = 10_000
DEFAULT_SEED = 20260922
OUTCOME_WIN = frozenset({"win", "half_win"})
OUTCOME_LOSS = frozenset({"loss", "half_loss"})


@dataclass(frozen=True)
class CalibrationRow:
    """Satu pick settled dengan dua prediktor: model dan pasar (keduanya devigged)."""
    match_id: int
    market: str
    selection: str
    outcome: float            # 1.0 = menang, 0.0 = kalah (push sudah dikeluarkan)
    model_prob: float
    market_prob: float
    profit: float
    odds: float
    gated: bool
    observed_at: str


@dataclass(frozen=True)
class CalibrationReport:
    market: str
    subset: str
    n: int
    brier_model: float
    brier_market: float
    brier_diff_ci: tuple[float, float]
    model_better_rows: int
    roi: float | None
    roi_ci: tuple[float, float] | None
    anchored: dict[float, float] = field(default_factory=dict)

    @property
    def brier_diff(self) -> float:
        """positif = model lebih buruk daripada pasar."""
        return self.brier_model - self.brier_market

    @property
    def market_significantly_better(self) -> bool:
        lo, _ = self.brier_diff_ci
        return lo > 0.0

    @property
    def roi_significant(self) -> bool:
        if self.roi_ci is None:
            return False
        lo, hi = self.roi_ci
        return lo > 0.0 or hi < 0.0


# ── matematika murni ─────────────────────────────────────────────────────────

def brier(rows: Sequence[CalibrationRow], *, key: str) -> float:
    if not rows:
        raise ValueError("brier butuh minimal satu baris")
    return sum((getattr(r, key) - r.outcome) ** 2 for r in rows) / len(rows)


def mean_of(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("mean_of butuh minimal satu nilai")
    return sum(values) / len(values)


def paired_bootstrap_ci(
    diffs: Sequence[float],
    *,
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
) -> tuple[float, float]:
    """CI95 dari rata-rata `diffs` lewat resample BERPASANGAN.

    Resample per baris (bukan per prediktor) supaya korelasi antar dua prediktor
    pada baris yang sama ikut terbawa. Mengembalikan (lo, hi) dengan penolakan 2,5%.
    """
    if not diffs:
        raise ValueError("paired_bootstrap_ci butuh minimal satu selisih")
    n = len(diffs)
    rng = random.Random(seed)
    means = []
    for _ in range(iterations):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    lo_idx = max(0, int(0.025 * iterations) - 1)
    hi_idx = min(iterations - 1, int(0.975 * iterations))
    return means[lo_idx], means[hi_idx]


def anchored_brier(rows: Sequence[CalibrationRow], lam: float) -> float:
    """Brier saat probabilitas model di-anchor ke pasar: p = model + λ·(pasar − model).

    λ=0 → model apa adanya; λ=1 → murni pasar. Karena anchor ini konveks, ia
    TIDAK bisa membalik tanda `edge` — yang berubah hanya besarnya.
    """
    if not 0.0 <= lam <= 1.0:
        raise ValueError("lam harus di [0,1]")
    return sum(
        ((r.model_prob + lam * (r.market_prob - r.model_prob)) - r.outcome) ** 2
        for r in rows
    ) / len(rows)


def brier_diff_diffs(rows: Sequence[CalibrationRow]) -> list[float]:
    """Selisih Brier per baris (model − pasar) — input bootstrap berpasangan."""
    return [(r.model_prob - r.outcome) ** 2 - (r.market_prob - r.outcome) ** 2
            for r in rows]


# ── pemuatan korpus ──────────────────────────────────────────────────────────

def load_calibration_rows(
    db,
    *,
    arms_by_market: dict[str, tuple[str, ...] | None] | None = None,
) -> list[CalibrationRow]:
    """Muat pick yang settled dari tabel forward-evaluation.

    Satu baris per `(market, match)` — observasi terbaru — supaya match yang
    di-observasi berkali-kali tidak membebani bobot. Baris tanpa `model_probability`
    atau tanpa `entry_devig_implied_prob` dibuang: tanpa keduanya tak ada yang
    bisa dibandingkan.

    `arms_by_market[market] = None` berarti TANPA filter arm — hanya sah untuk
    diagnostik, karena arm shadow bukan taruhan nyata.
    """
    from backend.models.database import AhForwardEvaluation, OuForwardEvaluation

    arms = PRODUCTION_ARMS if arms_by_market is None else arms_by_market
    out: list[CalibrationRow] = []
    for market, model, selection_attr in (
        (SPREADS, AhForwardEvaluation, "side"),
        (TOTALS, OuForwardEvaluation, "direction"),
    ):
        if market not in arms:
            continue
        allowed = None if arms[market] is None else set(arms[market])
        seen: dict[int, CalibrationRow] = {}
        q = db.query(model).filter(
            model.settlement_status == "SETTLED",
            model.profit_units.isnot(None),
            model.model_probability.isnot(None),
            model.entry_devig_implied_prob.isnot(None),
            model.entry_odds.isnot(None),
        )
        for r in q.all():
            if allowed is not None and r.selector_arm not in allowed:
                continue
            status = (r.settlement_result or "").lower()
            if status in OUTCOME_WIN:
                outcome = 1.0
            elif status in OUTCOME_LOSS:
                outcome = 0.0
            else:
                continue  # push/unknown — bukan bukti menang atau kalah
            row = CalibrationRow(
                match_id=r.match_id,
                market=market,
                selection=str(getattr(r, selection_attr) or ""),
                outcome=outcome,
                model_prob=float(r.model_probability),
                market_prob=float(r.entry_devig_implied_prob),
                profit=float(r.profit_units),
                odds=float(r.entry_odds),
                gated=bool(r.is_gated),
                observed_at=str(r.created_at or ""),
            )
            prev = seen.get(r.match_id)
            if prev is None or row.observed_at > prev.observed_at:
                seen[r.match_id] = row
        out.extend(seen.values())
    return out


# ── analisis ─────────────────────────────────────────────────────────────────

ANCHOR_GRID = (0.0, 0.25, 0.5, 0.75, 1.0)
LAMBDA_SWEEP = (0.25, 0.33, 0.5, 0.67, 0.75, 0.9, 1.0)


@dataclass(frozen=True)
class ExposureRow:
    """Efek satu λ terhadap berapa pick lolos dan apa hasilnya.

    Anchor konveks menjaga tanda `edge`, jadi himpunan yang lolos hanya berubah
    kalau floor-nya bukan nol: ambangnya naik jadi `floor/λ`. Untuk market ber-floor 0
    (AH: `if edge_ah < 0`) λ TIDAK mengubah exposure — hanya probabilitas yang
    dilaporkan.
    """
    lam: float
    threshold_pct: float
    n_kept: int
    roi_kept: float | None
    n_dropped: int
    roi_dropped: float | None


def edge_pct(row: CalibrationRow) -> float:
    return (row.model_prob - row.market_prob) * 100.0


def exposure_sweep(
    rows: Sequence[CalibrationRow],
    *,
    floor_pct: float,
    lambdas: Sequence[float] = LAMBDA_SWEEP,
) -> list[ExposureRow]:
    """Untuk tiap λ, pisahkan pick yang masih lolos floor dari yang terpotong."""
    out: list[ExposureRow] = []
    for lam in lambdas:
        if not 0.0 < lam <= 1.0:
            raise ValueError("lam harus di (0,1]")
        threshold = floor_pct / lam
        kept = [r for r in rows if edge_pct(r) >= threshold]
        dropped = [r for r in rows if edge_pct(r) < threshold]
        out.append(ExposureRow(
            lam=lam,
            threshold_pct=threshold,
            n_kept=len(kept),
            roi_kept=mean_of([r.profit for r in kept]) if kept else None,
            n_dropped=len(dropped),
            roi_dropped=mean_of([r.profit for r in dropped]) if dropped else None,
        ))
    return out


def render_exposure(market: str, floor_pct: float, sweep: Sequence[ExposureRow]) -> str:
    lines = [f"{market}: floor={floor_pct:.2f}%",
             f"  {'λ':>5s} {'ambang':>7s} {'n_kept':>6s} {'ROI kept':>10s} "
             f"{'n_drop':>6s} {'ROI drop':>10s}"]
    for e in sweep:
        rk = f"{e.roi_kept:+.4f}" if e.roi_kept is not None else "     —"
        rd = f"{e.roi_dropped:+.4f}" if e.roi_dropped is not None else "     —"
        lines.append(f"  {e.lam:5.2f} {e.threshold_pct:6.2f}% {e.n_kept:6d} {rk:>10s} "
                     f"{e.n_dropped:6d} {rd:>10s}")
    return "\n".join(lines)


def analyze(
    rows: Sequence[CalibrationRow],
    *,
    market: str,
    subset: str,
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
    anchor_grid: Sequence[float] = ANCHOR_GRID,
) -> CalibrationReport | None:
    if not rows:
        return None
    diffs = brier_diff_diffs(rows)
    profits = [r.profit for r in rows]
    return CalibrationReport(
        market=market,
        subset=subset,
        n=len(rows),
        brier_model=brier(rows, key="model_prob"),
        brier_market=brier(rows, key="market_prob"),
        brier_diff_ci=paired_bootstrap_ci(diffs, iterations=iterations, seed=seed),
        model_better_rows=sum(1 for d in diffs if d < 0),
        roi=mean_of(profits),
        roi_ci=paired_bootstrap_ci(profits, iterations=iterations, seed=seed),
        anchored={lam: anchored_brier(rows, lam) for lam in anchor_grid},
    )


def subsets(rows: Sequence[CalibrationRow]) -> dict[str, list[CalibrationRow]]:
    """Tiga potongan yang menjawab tiga pertanyaan berbeda."""
    return {
        "semua": list(rows),
        "diterbitkan": [r for r in rows if not r.gated],
        "gated": [r for r in rows if r.gated],
    }


def render(report: CalibrationReport) -> str:
    verdict = ("PASAR SIGNIFIKAN LEBIH BAIK" if report.market_significantly_better
               else "tak terbedakan")
    lo, hi = report.brier_diff_ci
    lines = [
        f"{report.market} / {report.subset}: n={report.n}",
        f"  Brier model={report.brier_model:.4f}  pasar={report.brier_market:.4f} "
        f"selisih={report.brier_diff:+.4f} CI95=[{lo:+.4f},{hi:+.4f}] → {verdict}",
        f"  model lebih baik di {report.model_better_rows}/{report.n} baris "
        f"({report.model_better_rows/report.n:.1%})",
    ]
    if report.roi is not None and report.roi_ci is not None:
        rlo, rhi = report.roi_ci
        tag = "SIGNIFIKAN" if report.roi_significant else "tidak signifikan (termasuk nol)"
        lines.append(f"  ROI pick={report.roi:+.4f} CI95=[{rlo:+.4f},{rhi:+.4f}] → {tag}")
    grid = "  ".join(f"λ={lam:.2f}:{b:.4f}" for lam, b in sorted(report.anchored.items()))
    lines.append(f"  Brier ter-anchor  {grid}")
    return "\n".join(lines)
