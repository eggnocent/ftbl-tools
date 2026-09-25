"""Monitor akumulasi arm O/U forward.

Pakai:
  venv/bin/python -m backend.tools.ou_arm_monitor                 # ringkas + marker Arm 1
  venv/bin/python -m backend.tools.ou_arm_monitor --since 2026-09-25T18:00:00

Sumber: ou_forward_evaluations (row forward: entry odds tercatat, settle saat laga usai).
Target akumulasi arm: n>=300 settled ber-odds.
"""
from __future__ import annotations

import argparse

from sqlalchemy import text

from backend.models.database import SessionLocal

TARGET = 300


def _win(res: str | None) -> int:
    return 1 if (res or "").upper() == "WIN" else 0


def _stats(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0}
    wins = sum(_win(r["res"]) for r in rows)
    pp = [r["profit_units"] for r in rows if r["profit_units"] is not None and r["entry_odds"]]
    brier = [r["mp"] for r in rows if r["mp"] is not None]
    b = sum((p - _win(r["res"])) ** 2 for r, p in zip(rows, brier)) / len(brier) if brier else None
    return {
        "n": n,
        "win_pct": 100 * wins / n,
        "roi": 100 * sum(pp) / len(pp) if pp else 0.0,
        "n_roi": len(pp),
        "brier": b,
    }


def _print(label: str, s: dict) -> None:
    if not s.get("n"):
        print(f"{label:<28} n=0")
        return
    br = f"{s['brier']:.4f}" if s.get("brier") is not None else "n/a"
    print(f"{label:<28} n={s['n']:<4} win={s['win_pct']:>5.1f}% ROI={s['roi']:>+6.1f}%(n{s['n_roi']}) Brier={br}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default=None, help="ISO; tandai awal window Arm 1")
    ap.add_argument("--db", default=None)
    args = ap.parse_args()

    db = SessionLocal()
    q = """SELECT line, direction, model_probability mp, entry_odds, profit_units,
                  settlement_result res, entry_snapshot_at at
           FROM ou_forward_evaluations
           WHERE settlement_status='SETTLED' AND entry_odds IS NOT NULL"""
    rows = [dict(r._mapping) for r in db.execute(text(q)).fetchall()]
    db.close()

    print(f"OU forward settled+odds — total {len(rows)}")
    _print("ALL", _stats(rows))
    for ln in (2.5, 3.5):
        _print(f"line {ln}", _stats([r for r in rows if r["line"] == ln]))

    if args.since:
        since = args.since
        sub = [r for r in rows if str(r["at"] or "") >= since]
        print(f"\n-- sejak Arm 1 ({since}) --")
        _print("Arm 1 (since)", _stats(sub))
        _print("  line 2.5", _stats([r for r in sub if r["line"] == 2.5]))
        _print("  line 3.5", _stats([r for r in sub if r["line"] == 3.5]))
        pct = min(100.0, 100.0 * len(sub) / TARGET)
        print(f"\nProgres arm: {len(sub)}/{TARGET} ({pct:.0f}%) settled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
