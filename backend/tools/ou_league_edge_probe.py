"""Probe: apakah EDGE memisahkan pemenang di liga tertentu (uji dasar soft-gate).

Menampilkan win/ROI per bucket edge + kumulatif ambang (edge >= t), sehingga terlihat
apakah menaikkan ambang edge menolong. Temuan 2026-09-26: di MLS/Liga 1 Peru/Russian
edge TERBALIK (edge makin tinggi → win makin rendah) → soft-gate by edge DITOLAK data.

Pakai:
  venv/bin/python -m backend.tools.ou_league_edge_probe
  venv/bin/python -m backend.tools.ou_league_edge_probe --leagues "MLS,Serie A"
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from backend.models.database import SessionLocal  # noqa: E402

_OU = re.compile(r"(Over|Under)\s+([0-9.]+)\s+model=([0-9.]+)%")
_EG = re.compile(r"edge=([-+]?[0-9.]+)%")


def _load(leagues: set[str]) -> dict[str, list[dict]]:
    db = SessionLocal()
    rows = [dict(r._mapping) for r in db.execute(text("""
        SELECT m.league lg, p.reasoning r, p.entry_odds, a.was_correct correct
        FROM predictions p JOIN matches m ON m.id=p.match_id
        JOIN accuracy_log a ON a.prediction_id=p.id
        WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL""")).fetchall()]
    db.close()
    out: dict[str, list[dict]] = {}
    for r in rows:
        lg = (r["lg"] or "").strip().lower()
        if leagues and lg not in leagues:
            continue
        m, e = _OU.search(r["r"] or ""), _EG.search(r["r"] or "")
        if not m or not e:
            continue
        out.setdefault(lg, []).append({
            "line": float(m.group(2)), "dir": m.group(1), "edge": float(e.group(1)),
            "win": int(r["correct"]), "odds": r["entry_odds"],
        })
    return out


def _stat(rs: list[dict]) -> str:
    n = len(rs)
    if not n:
        return "n=0"
    w = 100 * sum(r["win"] for r in rs) / n
    ro = [r for r in rs if r["odds"]]
    roi = (100 * sum(((r["odds"] - 1) if r["win"] else -1.0) for r in ro) / len(ro)) if ro else None
    r_ = f"{roi:>+6.1f}(n{len(ro)})" if roi is not None else "   --    "
    return f"n={n:<4} win={w:>5.1f}% ROI={r_}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--leagues", default="MLS,Liga 1 Peru,Russian Premier League",
                    help="liga (koma, nama seperti di DB)")
    ap.add_argument("--thresholds", default="0,5,8,10,12,15", help="ambang kumulatif edge (%)")
    args = ap.parse_args()

    leagues = {x.strip().lower() for x in args.leagues.split(",") if x.strip()}
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    data = _load(leagues)
    for lg in sorted(data):
        rs = data[lg]
        print(f"== {lg} (n={len(rs)}) ==")
        print("  bucket edge : " + " | ".join(
            f"{lo:>4.0f}-{lo + 5:.0f}: {_stat([d for d in rs if lo <= d['edge'] < lo + 5])}"
            for lo in range(-15, 25, 5)))
        print("  kumulatif ≥ : " + " | ".join(
            f"≥{t:>3.0f}: {_stat([d for d in rs if d['edge'] >= t])}" for t in thresholds))
        for t in thresholds:
            print(f"    soft-gate ambang {t:>3.0f}% → disisakan: {_stat([d for d in rs if d['edge'] >= t])}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
