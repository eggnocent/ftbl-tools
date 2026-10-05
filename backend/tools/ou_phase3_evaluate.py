#!/usr/bin/env python
"""Phase 3 — fit kalibrator O/U di train, evaluasi holdout. READ-ONLY.

Disiplin: bobot kalibrator (`model_weight` λ pada p'=λ·model+(1−λ)·pasar) dipilih
HANYA dari train (minimize Brier), lalu dibekukan dan dievaluasi di holdout tanpa
refit. Split kronologis tetap (2026-09-20) — tidak di-retune.

Kandidat basis seleksi yang ikut dilaporkan: edge terkalibrasi dan CLV (harga
entry vs closing). Kalau tak ada yang memisahkan ROI, jangan promosikan.

Artifact: reports/experiments/ou_estimate_v2.json
Pakai: venv/bin/python -m backend.tools.ou_phase3_evaluate
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from backend.tools.ou_head_to_head_replay import (
    _load_first_prematch, _run_one, _score,
)

DB = "football.db"
OUT = "reports/experiments/ou_estimate_v2.json"
CUTOFF = "2026-09-20"
WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
MIN_EDGE = 0.005


def _clv_study(db_path: str) -> dict:
    """Apakah CLV (closing_devig − entry_devig) memisahkan ROI? (ledger forward)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute("""SELECT settlement_result, profit_units,
                                 entry_devig_implied_prob, closing_devig_implied_prob
                          FROM ou_forward_evaluations
                          WHERE settlement_result IN ('WIN','LOSS')""").fetchall()
    con.close()

    def agg(sub):
        if not sub:
            return {"n": 0}
        units = sum(r[1] or 0 for r in sub)
        wins = sum(1 for r in sub if r[0] == "WIN")
        return {"n": len(sub), "win_pct": round(wins / len(sub) * 100, 1),
                "roi_pct": round(units / len(sub) * 100, 2)}

    have = [r for r in rows if r[2] is not None and r[3] is not None]
    buckets = {"<-2": [], "-2..0": [], "0..2": [], "2..5": [], ">=5": []}
    for r in have:
        clv = (r[3] - r[2]) * 100
        key = "<-2" if clv < -2 else "-2..0" if clv < 0 else "0..2" if clv < 2 else "2..5" if clv < 5 else ">=5"
        buckets[key].append(r)
    return {"n_settled": len(rows), "n_with_clv": len(have),
            "by_clv_pp": {k: agg(v) for k, v in buckets.items()},
            "clv_gt0": agg([r for r in have if (r[3] - r[2]) > 0]),
            "clv_le0": agg([r for r in have if (r[3] - r[2]) <= 0])}


def main() -> int:
    first = _load_first_prematch(DB)
    grid = {}
    for w in WEIGHTS:
        rows = [_run_one(r, w, (2.5, 3.5), MIN_EDGE) for r in first]
        train = [r for r in rows if r["date"] < CUTOFF]
        hold = [r for r in rows if r["date"] >= CUTOFF]
        grid[str(w)] = {
            "train": _score(train, "v2"), "holdout": _score(hold, "v2"),
            "holdout_legacy": _score(hold, "legacy"),
        }
    frozen = min(WEIGHTS, key=lambda w: (grid[str(w)]["train"]["brier"] or 9.9, w))
    frozen_hold = grid[str(frozen)]["holdout"]
    ref_hold = grid["0.5"]["holdout"]

    report = {
        "experiment": "ou_estimate_v2",
        "method": ("Fit `model_weight` (Brier train) di train kronologis < 2026-09-20, "
                   "bekukan, evaluasi holdout tanpa refit. Kandidat seleksi: edge, CLV."),
        "cutoff": CUTOFF, "n_snapshots": len(first),
        "frozen_weight": frozen,
        "frozen_holdout": frozen_hold,
        "reference_w0.5_holdout": ref_hold,
        "legacy_holdout": grid["0.5"]["holdout_legacy"],
        "grid": grid,
        "clv_study": _clv_study(DB),
        "market_brier_reference": {"overall_from_audit": 0.2343,
                                   "note": "reports/diagnostics/ou_market_audit_2026-10-04.md"},
        "decision": None,
    }
    # Keputusan: promosikan hanya bila holdout Brier (frozen) <= legacy DAN ROI >= legacy.
    decision = "REJECT_NOT_PROMOTED"
    if (frozen_hold["brier"] is not None and grid["0.5"]["holdout_legacy"]["brier"] is not None
            and frozen_hold["brier"] <= grid["0.5"]["holdout_legacy"]["brier"]
            and (frozen_hold["roi_pct"] or -999) >= (grid["0.5"]["holdout_legacy"]["roi_pct"] or -999)):
        decision = "CANDIDATE_PROMOTE"
    report["decision"] = decision

    Path(OUT).parent.mkdir(parents=True, exist_ok=True)
    Path(OUT).write_text(json.dumps(report, indent=2) + "\n")

    print(json.dumps({
        "frozen_weight": frozen,
        "frozen_holdout": {k: frozen_hold[k] for k in ("brier", "roi_pct", "n_eligible", "win_pct")},
        "reference_w0.5_holdout": {k: ref_hold[k] for k in ("brier", "roi_pct", "n_eligible")},
        "legacy_holdout": {k: grid["0.5"]["holdout_legacy"][k] for k in ("brier", "roi_pct", "n_eligible")},
        "clv_by_pp": report["clv_study"]["by_clv_pp"],
        "clv_gt0": report["clv_study"]["clv_gt0"], "clv_le0": report["clv_study"]["clv_le0"],
        "decision": decision,
    }, indent=2))
    print(f"\n→ {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
