"""Uji aturan pasar lewat 4 gerbang (kalibrasi → ROI → signifikansi → uji silang).

Jalankan dari root repo:

    python -m backend.tools.audit_market_rules --bookmaker 1xbet
    python -m backend.tools.audit_market_rules --rule over_when_big_fav --bookmaker 1xbet
    python -m backend.tools.audit_market_rules --bookmaker bet365 --output-json /tmp/r.json

Aturan di sini sengaja berupa TARUHAN konkret (bukan klaim korelasi), karena hanya
taruhan yang bisa diukur ROI-nya. Tambah aturan baru dengan dekorator `@rule`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable

from backend.core.eval.market_rule_backtest import (
    H2H, SPREADS, TOTALS, Bet, MarketView, backtest, build_views, render,
)

RULES: dict[str, tuple[Callable[[MarketView], Bet | None], str]] = {}


def rule(name: str, description: str):
    def deco(fn):
        RULES[name] = (fn, description)
        return fn
    return deco


def _fav_side(view: MarketView) -> str | None:
    """Sisi favorit dari tanda garis HDP (negatif = home yang ngevoor)."""
    if view.ah_line is None:
        return None
    return "home" if view.ah_line < 0 else "away"


# ── aturan dari pengalaman (untuk diuji, bukan untuk dipercaya) ──────────────

@rule("over_when_big_fav", "voor favorit > 1 gol → bet Over")
def _over_big(v):
    if v.ah_line is None or v.ou_line is None or v.ou_over_odds is None:
        return None
    return Bet(TOTALS, "over", v.ou_over_odds) if abs(v.ah_line) > 1.0 else None


@rule("under_when_big_fav", "voor favorit > 1 gol → bet Under")
def _under_big(v):
    if v.ah_line is None or v.ou_line is None or v.ou_under_odds is None:
        return None
    return Bet(TOTALS, "under", v.ou_under_odds) if abs(v.ah_line) > 1.0 else None


@rule("fav_cover_when_big_fav", "voor favorit > 1 gol → bet favorit cover HDP")
def _fav_cover_big(v):
    side = _fav_side(v)
    if side is None or abs(v.ah_line) <= 1.0 or v.ah_home_odds is None:
        return None
    return Bet(SPREADS, side, v.ah_home_odds if side == "home" else v.ah_away_odds)


@rule("dog_cover_when_big_fav", "voor favorit > 1 gol → bet UNDERDOG (+voor)")
def _dog_cover_big(v):
    side = _fav_side(v)
    if side is None or abs(v.ah_line) <= 1.0 or v.ah_home_odds is None:
        return None
    dog = "away" if side == "home" else "home"
    return Bet(SPREADS, dog, v.ah_home_odds if dog == "home" else v.ah_away_odds)


@rule("over_when_small_fav", "voor favorit < 1 gol → bet Over")
def _over_small(v):
    if v.ah_line is None or v.ou_line is None or v.ou_over_odds is None:
        return None
    return Bet(TOTALS, "over", v.ou_over_odds) if 0 < abs(v.ah_line) < 1.0 else None


@rule("over_when_market_leans_under",
      "implied Over < 50% → bet Over (anomali 1xbet; uji silang wajib)")
def _over_lean_under(v):
    if v.ou_over_prob is None or v.ou_over_odds is None:
        return None
    return Bet(TOTALS, "over", v.ou_over_odds) if v.ou_over_prob < 0.5 else None


# ── baseline (kontrol) ──────────────────────────────────────────────────────

@rule("over_always", "baseline: bet Over garis utama selalu")
def _over(v):
    return Bet(TOTALS, "over", v.ou_over_odds) if v.ou_line is not None else None


@rule("under_always", "baseline: bet Under garis utama selalu")
def _under(v):
    return Bet(TOTALS, "under", v.ou_under_odds) if v.ou_line is not None else None


@rule("fav_always", "baseline: bet favorit 1X2 selalu")
def _fav(v):
    if v.h2h_odds is None:
        return None
    return Bet(H2H, "home" if v.h2h_odds[0] < v.h2h_odds[2] else "away",
               min(v.h2h_odds[0], v.h2h_odds[2]))


@rule("dog_always", "baseline: bet underdog 1X2 selalu")
def _dog(v):
    if v.h2h_odds is None:
        return None
    return Bet(H2H, "away" if v.h2h_odds[0] < v.h2h_odds[2] else "home",
               max(v.h2h_odds[0], v.h2h_odds[2]))


@rule("draw_always", "baseline: bet Draw 1X2 selalu")
def _draw(v):
    return Bet(H2H, "draw", v.h2h_odds[1]) if v.h2h_odds else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--rule", action="append", dest="rules",
                        help="nama aturan (boleh diulang); default: semua")
    parser.add_argument("--bookmaker", default=None,
                        help="batasi ke satu bookmaker; default: semua")
    parser.add_argument("--league", action="append", dest="leagues", default=None)
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--list", action="store_true", help="daftar aturan lalu keluar")
    args = parser.parse_args()

    if args.list:
        for name, (_, desc) in RULES.items():
            print(f"  {name:32s} {desc}")
        return

    names = args.rules or list(RULES)
    unknown = [n for n in names if n not in RULES]
    if unknown:
        parser.error(f"aturan tak dikenal: {unknown}. Pakai --list.")

    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        views = build_views(db, bookmaker=args.bookmaker, leagues=args.leagues)
    finally:
        db.close()

    print(f"view dimuat: {len(views)}"
          + (f" (bookmaker={args.bookmaker})" if args.bookmaker else " (semua bookmaker)"))
    payload = {}
    for name in names:
        fn, _ = RULES[name]
        result = backtest(views, fn, label=name)
        payload[name] = result
        print("\n" + "=" * 70)
        print(render(result))

    if args.output_json:
        Path(args.output_json).write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
        print(f"\n→ {args.output_json}")


if __name__ == "__main__":
    main()
