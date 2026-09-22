"""Apakah probabilitas model lebih baik daripada pasar pada pick pipeline sendiri?

Menjawab pertanyaan yang mendasari seluruh `edge` yang diterbitkan pipeline: kalau
pasar secara signifikan lebih terkalibrasi daripada model, maka `edge = model − pasar`
bukan nilai, melainkan overconfidence. Tool ini mengukurnya pada pick yang sudah
settled — memakai odds entry dan hasil akhir yang SUDAH tersimpan, tanpa
mengumpulkan data baru.

Jalankan dari root repo:

    python -m backend.tools.audit_probability_calibration
    python -m backend.tools.audit_probability_calibration --market totals
    python -m backend.tools.audit_probability_calibration --all-arms --output-json /tmp/k.json

`--all-arms` menyertakan arm non-produksi (shadow/prototipe) — diagnostik saja;
angka dari arm shadow BUKAN taruhan nyata.

Batas penting: `is_gated=0` berarti "TIDAK di-gate", bukan "diterbitkan sebagai best
bet". Pada arm AH produksi, hanya 12 dari 138 baris `is_gated=0` yang benar-benar
`best_bet_selected`; jadi ROI di sini mengukur populasi pick yang lolos gate, dan
itu BUKAN klaim tentang best bet yang dipublikasikan.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.core.eval.probability_calibration import (
    DEFAULT_ITERATIONS, SPREADS, TOTALS, analyze, brier, exposure_sweep,
    load_calibration_rows, render, render_exposure, subsets,
)

MARKETS = (SPREADS, TOTALS)
# Floor edge yang dipakai pipeline (market_service.py): OU 1.5%, AH 0%.
DEFAULT_EDGE_FLOORS = {TOTALS: 1.5, SPREADS: 0.0}


def _parse_floors(items):
    floors = dict(DEFAULT_EDGE_FLOORS)
    for item in items or ():
        market, _, value = item.partition("=")
        if market not in MARKETS or not value:
            raise SystemExit(f"--edge-floor harus MARKET=NILAI dengan market di {MARKETS}")
        floors[market] = float(value)
    return floors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--market", action="append", choices=MARKETS, dest="markets",
                        help="batasi market (boleh diulang); default: spreads+totals")
    parser.add_argument("--all-arms", action="store_true",
                        help="ikutkan arm non-produksi (shadow/prototipe) — diagnostik saja")
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS,
                        help=f"iterasi bootstrap (default {DEFAULT_ITERATIONS})")
    parser.add_argument("--lambda-sweep", action="store_true",
                        help="tampilkan efek tiap λ terhadap exposure dan ROI")
    parser.add_argument("--edge-floor", action="append", dest="edge_floors",
                        metavar="MARKET=NILAI",
                        help="floor edge pipeline dalam persen (mis. totals=1.5); "
                             f"default {DEFAULT_EDGE_FLOORS}")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    floors = _parse_floors(args.edge_floors)

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        if args.all_arms:
            rows = load_calibration_rows(db, arms_by_market={m: None for m in MARKETS})
        else:
            rows = load_calibration_rows(db)
    finally:
        db.close()

    if not rows:
        print("tak ada pick settled dengan model_probability + implied pasar")
        return

    wanted = args.markets or list(MARKETS)
    payload: dict[str, dict] = {}
    for market in wanted:
        market_rows = [r for r in rows if r.market == market]
        if not market_rows:
            print(f"\n{market}: tak ada baris")
            continue
        payload[market] = {}
        print(f"\n{'=' * 70}\nmarket={market}  baris={len(market_rows)}"
              f"{'  (SEMUA ARM — diagnostik)' if args.all_arms else ''}")
        for subset_name, subset_rows in subsets(market_rows).items():
            report = analyze(subset_rows, market=market, subset=subset_name,
                             iterations=args.iterations)
            if report is None:
                continue
            print("\n" + render(report))
            payload[market][subset_name] = {
                "n": report.n,
                "brier_model": brier(subset_rows, key="model_prob"),
                "brier_market": brier(subset_rows, key="market_prob"),
                "brier_diff": report.brier_diff,
                "brier_diff_ci95": list(report.brier_diff_ci),
                "market_significantly_better": report.market_significantly_better,
                "model_better_rows": report.model_better_rows,
                "roi": report.roi,
                "roi_ci95": list(report.roi_ci) if report.roi_ci else None,
                "roi_significant": report.roi_significant,
                "anchored_brier": {str(k): v for k, v in report.anchored.items()},
            }

        if args.lambda_sweep:
            live = [r for r in market_rows if not r.gated]
            sweep = exposure_sweep(live, floor_pct=floors[market])
            print(f"\n{'-' * 70}\n" + render_exposure(market, floors[market], sweep))
            payload[market]["lambda_sweep"] = {
                "floor_pct": floors[market],
                "rows": [
                    {"lam": e.lam, "threshold_pct": e.threshold_pct,
                     "n_kept": e.n_kept, "roi_kept": e.roi_kept,
                     "n_dropped": e.n_dropped, "roi_dropped": e.roi_dropped}
                    for e in sweep
                ],
            }

    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str))
        print(f"\n→ {args.output_json}")


if __name__ == "__main__":
    main()
