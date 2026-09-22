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

from backend.core.best_bet_surface import bb_surface_from_debug
from backend.core.eval.market_rule_backtest import SettledPick, evaluate_picks, render

MARKETS = ("ah", "ou")
# Permukaan mana yang ikut dimuat. `all` = perilaku lama (semua pick settled);
# `recommendable` = hanya yang TIDAK di-exclude dari best-bet.
SURFACES = ("all", "recommendable", "excluded", "unrecorded")


def _best_bet_surface(row) -> tuple[bool | None, bool | None]:
    """(bb_excluded, bb_selected) dari `entry_debug_json`.

    Sumber utama adalah `bb_excluded` dari kanal gate `bb_excluded_markets`.
    Untuk baris LAMA yang belum punya kanal itu, AH merekam telemetri
    `best_bet_hard_eligible` — dibaca di sini untuk ANALISIS, bukan sebagai gate
    (kontrak di market_service melarang pemakaian sebagai gate).
    """
    debug = row.entry_debug_json or {}
    excluded = bb_surface_from_debug(debug)
    if excluded is None:
        eligible = debug.get("best_bet_hard_eligible")
        if eligible is not None:
            excluded = not bool(eligible)
    selected = debug.get("best_bet_selected")
    return excluded, (bool(selected) if selected is not None else None)


def load_pipeline_picks(db, *, include_gated: bool = False, markets=MARKETS,
                        surface: str = "all") -> list[SettledPick]:
    """Muat pick pipeline yang sudah settled dari forward-evaluation → `SettledPick`."""
    from backend.models.database import AhForwardEvaluation, OuForwardEvaluation

    if surface not in SURFACES:
        raise ValueError(f"UNKNOWN_SURFACE:{surface}")

    picks: list[SettledPick] = []

    def _add(rows, market: str, selection_attr: str):
        for r in rows:
            if r.is_gated and not include_gated:
                continue
            bb_excluded, bb_selected = _best_bet_surface(r)
            if surface == "recommendable" and bb_excluded is not False:
                continue
            if surface == "excluded" and bb_excluded is not True:
                continue
            if surface == "unrecorded" and bb_excluded is not None:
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
                bb_excluded=bb_excluded,
                bb_selected=bb_selected,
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
    parser.add_argument("--surface", choices=SURFACES, default="all",
                        help="batasi ke satu permukaan best-bet. `recommendable` = "
                             "hanya pick yang TIDAK di-exclude dari best-bet — inilah "
                             "populasi yang benar-benar direkomendasikan pipeline. "
                             "`unrecorded` = baris lama yang belum merekam permukaannya "
                             "(jangan dianggap rekomendasi).")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        picks = load_pipeline_picks(db, include_gated=args.include_gated,
                                    markets=tuple(args.markets or MARKETS),
                                    surface=args.surface)
    finally:
        db.close()

    print(f"pick pipeline settled: {len(picks)}  (gated "
          f"{'disertakan' if args.include_gated else 'dikeluarkan'}; surface={args.surface})")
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
