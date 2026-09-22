"""Nilai pick PIPELINE sendiri lewat 5 gerbang yang sama seperti aturan manual.

Sumbernya tabel forward-evaluation yang SUDAH di-freeze pipeline: entry odds,
devigged implied, dan `profit_units` hasil settlement. Karena itu gerbang di sini
menjawab pertanyaan yang sama seperti untuk aturan manual — *apakah edge model
signifikan, atau masih di dalam noise?* — bukan penilaian terpisah yang bisa
membenarkan diri sendiri.

Jalankan dari root repo:

    python -m backend.tools.audit_pipeline_picks
    python -m backend.tools.audit_pipeline_picks --market ah
    python -m backend.tools.audit_pipeline_picks --include-gated --output-json /tmp/p.json

Pick yang `is_gated` DIKELUARKAN secara default: gated = tidak direkomendasikan
pipeline, jadi memasukkannya akan mengukur sesuatu yang bukan taruhan model.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.core.eval.market_rule_backtest import SettledPick, evaluate_picks, render

MARKETS = ("ah", "ou")


def load_pipeline_picks(db, *, include_gated: bool = False, markets=MARKETS) -> list[SettledPick]:
    """Muat pick pipeline yang sudah settled dari forward-evaluation → `SettledPick`."""
    from backend.models.database import AhForwardEvaluation, OuForwardEvaluation

    picks: list[SettledPick] = []

    def _add(rows, market: str, selection_attr: str):
        for r in rows:
            if r.is_gated and not include_gated:
                continue
            selection = str(getattr(r, selection_attr) or "").lower()
            picks.append(SettledPick(
                market=market,
                selection=selection,
                odds=float(r.entry_odds),
                profit=float(r.profit_units),
                implied=float(r.entry_devig_implied_prob) if r.entry_devig_implied_prob is not None else None,
                bookmaker=r.bookmaker,
                # `created_at` = waktu observasi pra-match (sama seperti build_views
                # memakai Match.match_date) → dipakai untuk split out-of-sample.
                match_date=r.created_at,
                is_gated=bool(r.is_gated),
            ))

    if "ah" in markets:
        _add(
            db.query(AhForwardEvaluation).filter(
                AhForwardEvaluation.settlement_status == "SETTLED",
                AhForwardEvaluation.profit_units.isnot(None),
                AhForwardEvaluation.entry_odds.isnot(None),
            ).all(),
            "spreads", "side",
        )
    if "ou" in markets:
        _add(
            db.query(OuForwardEvaluation).filter(
                OuForwardEvaluation.settlement_status == "SETTLED",
                OuForwardEvaluation.profit_units.isnot(None),
                OuForwardEvaluation.entry_odds.isnot(None),
            ).all(),
            "totals", "direction",
        )
    return picks


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--market", action="append", choices=MARKETS, dest="markets",
                        help="batasi market (boleh diulang); default: ah+ou")
    parser.add_argument("--include-gated", action="store_true",
                        help="ikutkan pick gated (default: dikeluarkan)")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        picks = load_pipeline_picks(db, include_gated=args.include_gated,
                                    markets=tuple(args.markets or MARKETS))
    finally:
        db.close()

    print(f"pick pipeline settled: {len(picks)}  (gated {'disertakan' if args.include_gated else 'dikeluarkan'})")
    payload = {}
    # per-market + gabungan
    groups = {m: [p for p in picks if p.market == m] for m in ("spreads", "totals")}
    groups["semua"] = picks
    for name, subset in groups.items():
        result = evaluate_picks(subset, label=f"pipeline:{name}")
        payload[name] = result
        print("\n" + "=" * 70)
        print(render(result))

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
        print(f"\n→ {args.output_json}")


if __name__ == "__main__":
    main()
