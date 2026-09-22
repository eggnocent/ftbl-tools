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
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.core.eval.probability_calibration import (
    DEFAULT_ITERATIONS, SPREADS, TOTALS, analyze, brier, load_calibration_rows,
    render, subsets,
)

MARKETS = (SPREADS, TOTALS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--market", action="append", choices=MARKETS, dest="markets",
                        help="batasi market (boleh diulang); default: spreads+totals")
    parser.add_argument("--all-arms", action="store_true",
                        help="ikutkan arm non-produksi (shadow/prototipe) — diagnostik saja")
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS,
                        help=f"iterasi bootstrap (default {DEFAULT_ITERATIONS})")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()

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

    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False, default=str))
        print(f"\n→ {args.output_json}")


if __name__ == "__main__":
    main()
