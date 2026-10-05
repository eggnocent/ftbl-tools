#!/usr/bin/env python3
"""Audit read-only market Over/Under — 4 Oktober 2026.

Sumber tunggal: tabel `ou_forward_evaluations` (ledger forward O/U yang sudah
dibekukan saat keputusan) di `football.db`. Tidak menulis apa pun ke database.

Hipotesis yang diuji: klaim edge model-vs-pasar (model_probability −
entry_devig_implied_prob) memprediksi hasil. Temuan: TIDAK — ia anti-prediktif.
Semakin besar edge yang diklaim, semakin buruk hasilnya (selection bias +
overconfidence). Jalankan: `venv/bin/python reports/diagnostics/ou_audit_20261004.py`.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

DB = "football.db"
OUT = "reports/diagnostics/ou_audit_20261004.json"

COLS = ("direction, line, settlement_result, profit_units, model_probability, "
        "entry_odds, is_gated, selector_arm, entry_devig_implied_prob, "
        "closing_devig_implied_prob, entry_snapshot_at")


def _rate(sub):
    n = len(sub)
    if not n:
        return {"n": 0}
    wins = sum(1 for r in sub if r["res"] == "WIN")
    units = sum(r["profit_units"] or 0.0 for r in sub)
    return {"n": n, "win_pct": round(wins / n * 100, 1),
            "roi_pct": round(units / n * 100, 2), "units": round(units, 2)}


def _brier(sub, field):
    n = b = 0
    for r in sub:
        p = r[field]
        if p is None:
            continue
        n += 1
        b += (p - (1.0 if r["res"] == "WIN" else 0.0)) ** 2
    return {"n": n, "brier": round(b / n, 4)} if n else {"n": 0}


def load():
    con = sqlite3.connect(DB)
    con.execute("PRAGMA query_only=1")
    raw = con.execute(f"SELECT {COLS} FROM ou_forward_evaluations").fetchall()
    con.close()
    rows = []
    for (direction, line, res, pu, mp, eo, gated, arm, devig, cdevig, snap) in raw:
        if res not in ("WIN", "LOSS"):
            continue
        rows.append({"direction": direction, "line": line, "res": res,
                     "profit_units": pu, "model_probability": mp, "entry_odds": eo,
                     "is_gated": bool(gated), "selector_arm": arm,
                     "entry_devig_implied_prob": devig,
                     "closing_devig_implied_prob": cdevig,
                     "snapshot_at": str(snap)[:10] if snap else None})
    return rows


def edge_pp(r):
    m, e = r["model_probability"], r["entry_devig_implied_prob"]
    return None if m is None or e is None else (m - e) * 100.0


def by(rows, keyf):
    d = defaultdict(list)
    for r in rows:
        d[str(keyf(r))].append(r)
    return {k: _rate(v) for k, v in d.items()}


def main():
    rows = load()
    exact = [r for r in rows if r["selector_arm"] == "production_exact_v1"]
    canon = [r for r in rows if r["selector_arm"] == "production_canonical_v1"]
    with_edge = [r for r in rows if edge_pp(r) is not None]

    report = {
        "n_settled": len(rows),
        "overall": _rate(rows),
        "brier": {
            "all": {"model": _brier(rows, "model_probability"),
                    "market": _brier(rows, "entry_devig_implied_prob")},
            "production_exact_v1": {"model": _brier(exact, "model_probability"),
                                    "market": _brier(exact, "entry_devig_implied_prob")},
            "production_canonical_v1": {"model": _brier(canon, "model_probability"),
                                        "market": _brier(canon, "entry_devig_implied_prob")},
        },
        "edge_bins": by(with_edge, lambda r: (
            ">=15" if edge_pp(r) >= 15 else "10-15" if edge_pp(r) >= 10 else
            "6-10" if edge_pp(r) >= 6 else "3-6" if edge_pp(r) >= 3 else
            "0-3" if edge_pp(r) >= 0 else "<0")),
        "edge_sign_by_arm": {
            arm: {
                "edge>=0": _rate([r for r in sub if edge_pp(r) is not None and edge_pp(r) >= 0]),
                "edge<0": _rate([r for r in sub if edge_pp(r) is not None and edge_pp(r) < 0]),
            } for arm, sub in (("production_exact_v1", exact),
                               ("production_canonical_v1", canon))
        },
        "calibration": by(rows, lambda r: (
            "NA" if r["model_probability"] is None else
            "<50" if r["model_probability"] < 0.50 else
            "50-55" if r["model_probability"] < 0.55 else
            "55-60" if r["model_probability"] < 0.60 else
            "60-65" if r["model_probability"] < 0.65 else
            "65-70" if r["model_probability"] < 0.70 else
            "70-75" if r["model_probability"] < 0.75 else ">=75")),
        "by_line_arm": by(exact + canon, lambda r: (r["selector_arm"], r["line"])),
        "by_line": by(rows, lambda r: f"line={r['line']}"),
        "by_entry_odds": by(rows, lambda r: (
            "no" if not r["entry_odds"] else
            "<1.5" if r["entry_odds"] < 1.5 else
            "1.5-1.8" if r["entry_odds"] < 1.8 else
            "1.8-2.1" if r["entry_odds"] < 2.1 else
            "2.1-2.5" if r["entry_odds"] < 2.5 else ">=2.5")),
        "gated_split": {"gated=1": _rate([r for r in rows if r["is_gated"]]),
                        "gated=0": _rate([r for r in rows if not r["is_gated"]])},
    }

    roi = lambda sub: _rate(sub)["roi_pct"]
    report["headline"] = {
        "edge>=10pp_roi": roi([r for r in with_edge if edge_pp(r) >= 10]),
        "edge<0_roi": roi([r for r in with_edge if edge_pp(r) < 0]),
        "exact_2.5_roi": roi([r for r in exact if r["line"] == 2.5]),
        "exact_3.5_roi": roi([r for r in exact if r["line"] == 3.5]),
        "open(gated=0)_roi": roi([r for r in rows if not r["is_gated"]]),
        "gated_roi": roi([r for r in rows if r["is_gated"]]),
    }

    print(json.dumps(report, indent=2))
    with open(OUT, "w") as fh:
        json.dump(report, fh, indent=2)
    print(f"\n→ {OUT}")


if __name__ == "__main__":
    main()
