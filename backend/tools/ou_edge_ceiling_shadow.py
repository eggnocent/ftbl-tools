#!/usr/bin/env python
"""Shadow arm O/U: layar batas-edge (edge ceiling) — READ-ONLY, bukan jalur produksi.

Motivasi (audit 2026-10-04, `reports/diagnostics/ou_market_audit_2026-10-04.md`):
pada 573 kontrak O/U settled, edge yang diklaim model (model_probability −
entry_devig_implied_prob) **anti-prediktif** — edge ≥ 15pp → win 37,1% / ROI
−27,2%, sementara edge < 0 → win 67,8% / ROI −2,2%.

Arm ini menguji hipotesis itu sebagai aturan terukur:

    ou_edge_ceiling_v1: ambil kontrak O/U hanya jika edge ≤ C, selain itu NO_BET.

Prosedur (disiplin sama dengan shadow shrink-to-market):
  - Split kronologis tetap pada `CUTOFF = 2026-09-20` (TIDAK di-retune).
  - `C` dipilih HANYA dari train (memaksimalkan ROI train; seri → C terbesar).
  - `C` dibekukan, lalu dievaluasi pada holdout tanpa refit.
  - Rerun saat baris baru tersedia; angka holdout bertambah tanpa mengubah `C`.

Arm ini **bukan** bukti ROI yang dapat dipasang: kontrak yang dinilai hanya
kontrak yang sudah tampil di ledger (bias seleksi), dan train/holdout mencampur
beberapa versi kode. Ia pembanding terukur untuk dipromosikan nanti.

Pakai:
    venv/bin/python -m backend.tools.ou_edge_ceiling_shadow
    venv/bin/python -m backend.tools.ou_edge_ceiling_shadow --cutoff 2026-09-20 --json out.json
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from pathlib import Path

CUTOFF = "2026-09-20"
CEILINGS = (3.0, 5.0, 8.0, 10.0, 12.0, 15.0, 20.0, 1000.0)  # pp; 1000 = "ambil semua"
DEFAULT_DB = "football.db"
DEFAULT_OUT = "reports/diagnostics/ou_edge_ceiling_shadow_20261004.json"
SEED = 20261004


# ── Fungsi murni (diuji di tests/test_ou_edge_ceiling_shadow.py) ──────────────

def edge_pp(row: dict) -> float | None:
    model, market = row.get("model_probability"), row.get("entry_devig_implied_prob")
    if model is None or market is None:
        return None
    return (model - market) * 100.0


def select(rows, ceiling: float):
    """Kontrak yang diambil arm: edge diketahui dan ≤ ceiling."""
    return [r for r in rows if (e := edge_pp(r)) is not None and e <= ceiling]


def roi_pct(rows) -> float | None:
    if not rows:
        return None
    return sum(r["profit_units"] or 0.0 for r in rows) / len(rows) * 100.0


def win_pct(rows) -> float | None:
    if not rows:
        return None
    return sum(1 for r in rows if r["settlement_result"] == "WIN") / len(rows) * 100.0


def brier(rows, field: str) -> float | None:
    n = total = 0
    for r in rows:
        p = r.get(field)
        if p is None:
            continue
        n += 1
        total += (p - (1.0 if r["settlement_result"] == "WIN" else 0.0)) ** 2
    return total / n if n else None


def fit_ceiling(train, ceilings=CEILINGS) -> float:
    """Pilih ceiling dari train: ROI train terbesar; seri → ceiling terbesar (lebih longgar)."""
    best, best_roi = ceilings[0], -math.inf
    for c in sorted(ceilings):  # ascending → seri memenangkan ceiling terbesar
        roi = roi_pct(select(train, c))
        if roi is not None and roi >= best_roi:
            best, best_roi = c, roi
    return best


def bootstrap_ci(values, seed=SEED, rounds=5000):
    values = [v for v in values if v is not None]
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(rounds))
    return [means[int(rounds * 0.025)], means[int(rounds * 0.975)]]


def _stats(rows, label) -> dict:
    profits = [r["profit_units"] or 0.0 for r in rows]
    return {"label": label, "n": len(rows), "win_pct": win_pct(rows),
            "roi_pct": roi_pct(rows), "roi_ci95": bootstrap_ci(profits),
            "brier_model": brier(rows, "model_probability"),
            "brier_market": brier(rows, "entry_devig_implied_prob")}


def _day(row) -> str:
    return str(row.get("entry_snapshot_at") or row.get("created_at") or "")[:10]


# ── Pemuat data (read-only) ──────────────────────────────────────────────────

def load(db_path: str = DEFAULT_DB):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(
            """SELECT direction, line, settlement_result, profit_units, model_probability,
                      entry_odds, is_gated, selector_arm, entry_devig_implied_prob,
                      entry_snapshot_at, created_at
               FROM ou_forward_evaluations
               WHERE settlement_result IN ('WIN','LOSS')""")]
    finally:
        con.close()
    for r in rows:
        r["day"] = _day(r)
    return rows


def evaluate(rows, cutoff: str = CUTOFF) -> dict:
    train = [r for r in rows if r["day"] and r["day"] < cutoff]
    holdout = [r for r in rows if r["day"] and r["day"] >= cutoff]
    ceilings = {f"{c:g}": {"train": _stats(select(train, c), f"train≤{c:g}"),
                           "holdout": _stats(select(holdout, c), f"holdout≤{c:g}")}
                for c in CEILINGS}
    frozen = fit_ceiling(train)
    report = {
        "arm": "ou_edge_ceiling_v1",
        "method": ("Split kronologis tetap; C dipilih dari train (max ROI, seri→terbesar), "
                   "dibekukan, dievaluasi di holdout tanpa refit."),
        "cutoff": cutoff,
        "n_settled": len(rows),
        "take_all": {"train": _stats(train, "train_all"),
                     "holdout": _stats(holdout, "holdout_all")},
        "frozen_ceiling_pp": frozen,
        "frozen_on_holdout": _stats(select(holdout, frozen), f"holdout≤{frozen:g}"),
        "frozen_on_train": _stats(select(train, frozen), f"train≤{frozen:g}"),
        "grid": ceilings,
        "per_arm_check": {},
        "limitations": ("Kontrak = pick O/U yang sudah tampil (bias seleksi); train/holdout "
                        "mencampur versi kode; bukan bukti ROI yang dapat dipasang."),
    }
    # Robustness: fit & eval di dalam satu arm (hindari confound arm↔tanggal).
    for arm in ("production_exact_v1", "production_canonical_v1"):
        sub = [r for r in rows if r["selector_arm"] == arm]
        a_train = [r for r in sub if r["day"] and r["day"] < cutoff]
        a_hold = [r for r in sub if r["day"] and r["day"] >= cutoff]
        c_arm = fit_ceiling(a_train) if a_train else None
        report["per_arm_check"][arm] = {
            "train_n": len(a_train), "holdout_n": len(a_hold),
            "frozen_ceiling_pp": c_arm,
            "take_all_holdout": _stats(a_hold, "holdout_all"),
            "frozen_holdout": _stats(select(a_hold, c_arm), f"holdout≤{c_arm}") if c_arm is not None else {},
        }
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--cutoff", default=CUTOFF)
    ap.add_argument("--json", default=DEFAULT_OUT)
    args = ap.parse_args()

    rows = load(args.db)
    report = evaluate(rows, cutoff=args.cutoff)
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(report, indent=2) + "\n")

    print(json.dumps({
        "arm": report["arm"], "n_settled": report["n_settled"], "cutoff": report["cutoff"],
        "frozen_ceiling_pp": report["frozen_ceiling_pp"],
        "holdout_take_all": {k: report["take_all"]["holdout"][k] for k in ("n", "win_pct", "roi_pct")},
        "holdout_frozen": {k: report["frozen_on_holdout"][k] for k in ("n", "win_pct", "roi_pct", "roi_ci95")},
        "json": args.json,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
