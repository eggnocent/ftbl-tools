#!/usr/bin/env python
"""Head-to-head replay O/U: arm `ou_v2` (`estimate_ou`) vs keputusan legacy,
pada SNAPSHOT INPUT YANG SAMA — read-only, tanpa menyentuh produksi.

Untuk tiap fixture: ambil snapshot replay prematch pertama, bangun `OuEvidence`
+ `OuMarket` dari `payload.selector_inputs`, lalu jalankan `estimate_ou`. Bandingkan
dengan keputusan yang benar-benar terbit (`published.over_under`) pada bukti identik.
Karena inputnya sama, perbandingan bebas confound arm<->tanggal.

Metrik: Brier (probabilitas sisi terpilih vs hasil), ROI (quote nyata), jumlah
pick, jumlah gate, jumlah arah/garis yang berubah. Split kronologis opsional.

Pakai:
    venv/bin/python -m backend.tools.ou_head_to_head_replay
    venv/bin/python -m backend.tools.ou_head_to_head_replay --weight 0.5 --cutoff 2026-09-20
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.core.prediction.ou_decision import (
    OuCalibration,
    OuEvidence,
    OuLine,
    OuMarket,
    estimate_ou,
    settle_line_side,
)

DB = "football.db"
OUT = "reports/diagnostics/ou_head_to_head_20261004.json"
SEED = 20261004


def _instant(value) -> datetime:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _line(item) -> OuLine | None:
    try:
        line = float(item.get("line"))
        over, under = float(item.get("over")), float(item.get("under"))
        devig = float(item.get("implied_over"))
    except (TypeError, ValueError):
        return None
    if min(line, over, under, devig) <= 0 or over <= 1 or under <= 1 or not (0 < devig < 1):
        return None
    return OuLine(line=line, over_odds=over, under_odds=under, devig_over=devig)


def _evidence(si: dict) -> OuEvidence:
    pd = si.get("poisson_data") or {}
    h2h = si.get("h2h") or []
    totals = tuple((h.get("home_score") or 0) + (h.get("away_score") or 0)
                   for h in h2h if h.get("home_score") is not None and h.get("away_score") is not None)
    return OuEvidence(
        total_distribution=pd.get("total_distribution") or {},
        lambda_home=pd.get("lambda_home") or 0.0,
        lambda_away=pd.get("lambda_away") or 0.0,
        gap_ou_pct=pd.get("gap_ou_pct"),
        h2h_totals=totals,
        xga_home_pm=si.get("home_xga_pm"),
        xga_away_pm=si.get("away_xga_pm"),
        league=si.get("match_league") or "",
    )


def _market(si: dict) -> OuMarket:
    tl = (si.get("market_odds") or {}).get("totals_lines") or []
    lines = tuple(l for l in (_line(it) for it in tl) if l is not None)
    return OuMarket(lines)


def _load_first_prematch(db_path: str):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("""SELECT s.id, s.match_id, s.captured_at, s.payload,
                                 m.match_date, m.status, m.home_score, m.away_score, m.league
                          FROM ou_replay_snapshots s JOIN matches m ON m.id=s.match_id""").fetchall()
    con.close()
    rows = sorted(rows, key=lambda r: (r["captured_at"], r["id"]))
    first, seen = [], set()
    for r in rows:
        if r["match_id"] in seen:
            continue
        try:
            kickoff = _instant(r["match_date"]) - timedelta(hours=7)  # match_date WIB -> UTC
            if _instant(r["captured_at"]) >= kickoff:
                continue
        except Exception:
            continue
        seen.add(r["match_id"])
        first.append(r)
    return first


def _run_one(row, weight: float, cfg_lines: tuple, min_edge: float):
    payload = json.loads(row["payload"])
    si = payload.get("selector_inputs") or {}
    pub = ((payload.get("published") or {}).get("over_under") or {})
    ev = _evidence(si)
    mk = _market(si)
    v2 = estimate_ou(ev, mk, config=OuCalibration(model_weight=weight, abstain_edge=min_edge,
                                                  lines=cfg_lines))
    leg = {
        "side": pub.get("prediction"),
        "line": float(pub["line"]) if pub.get("line") not in (None, "") else None,
        "p": pub.get("model_probability"),
        "odds": pub.get("entry_odds"),
        "gated": bool(pub.get("gated")),
        "eligible": (not bool(pub.get("gated"))) and pub.get("prediction") is not None,
    }
    # odds untuk sisi v2 dari quote garis terpilih
    v2_odds = None
    if v2.line is not None and v2.side:
        for ln in mk.lines:
            if abs(ln.line - v2.line) < 1e-9:
                v2_odds = ln.over_odds if v2.side == "Over" else ln.under_odds
                break
    return {
        "match_id": row["match_id"], "date": str(row["captured_at"])[:10], "league": row["league"],
        "home": row["home_score"], "away": row["away_score"], "status": row["status"],
        "legacy": leg,
        "v2": {"side": v2.side, "line": v2.line, "p": v2.p_calibrated, "edge": v2.edge,
               "odds": v2_odds, "eligible": v2.eligible, "reason": v2.abstain_reason},
        "changed": (v2.side != leg["side"]) or (v2.line != leg["line"]),
    }


def _score(rows, arm: str):
    """Brier (semua keputusan berhasil), ROI (hanya eligible) untuk satu arm."""
    briers, profits, n_elig, wins = [], [], 0, 0
    for r in rows:
        if r["status"] != "finished" or r["home"] is None:
            continue
        a = r[arm]
        side, line, p, odds = a["side"], a["line"], a["p"], a["odds"]
        if not side or line is None or p is None:
            continue
        won = settle_line_side(side, line, r["home"], r["away"])
        briers.append((p - won) ** 2)
        if a.get("eligible") and odds and odds > 1:
            n_elig += 1
            wins += won
            profits.append((odds - 1.0) if won else -1.0)
    return {
        "n_decisions": len(briers),
        "brier": round(sum(briers) / len(briers), 4) if briers else None,
        "n_eligible": n_elig,
        "win_pct": round(wins / n_elig * 100, 1) if n_elig else None,
        "roi_pct": round(sum(profits) / len(profits) * 100, 2) if profits else None,
        "roi_ci95": _ci(profits),
    }


def _ci(values, rounds=5000):
    values = list(values)
    if len(values) < 2:
        return None
    rng = random.Random(SEED)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(rounds))
    return [round(means[int(rounds * 0.025)] * 100, 2), round(means[int(rounds * 0.975)] * 100, 2)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--weight", type=float, default=0.5,
                    help="bobot model pada kalibrasi p'=w·model+(1−w)·pasar (default 0.5)")
    ap.add_argument("--cutoff", default="2026-09-20")
    ap.add_argument("--min-edge", type=float, default=0.005,
                    help="ambang abstain edge terkalibrasi (fraksi)")
    ap.add_argument("--json", default=OUT)
    args = ap.parse_args()

    first = _load_first_prematch(args.db)
    rows = [_run_one(r, args.weight, (2.5, 3.5), args.min_edge) for r in first]
    report = {
        "arm": "ou_v2_estimate_ou", "weight": args.weight, "min_edge": args.min_edge,
        "cutoff": args.cutoff,
        "n_snapshots": len(rows),
        "overall": {"legacy": _score(rows, "legacy"), "v2": _score(rows, "v2")},
        "train": {"legacy": _score([r for r in rows if r["date"] < args.cutoff], "legacy"),
                  "v2": _score([r for r in rows if r["date"] < args.cutoff], "v2")},
        "holdout": {"legacy": _score([r for r in rows if r["date"] >= args.cutoff], "legacy"),
                    "v2": _score([r for r in rows if r["date"] >= args.cutoff], "v2")},
        "per_league": {
            lg: {"legacy": _score([r for r in rows if r["league"] == lg], "legacy"),
                 "v2": _score([r for r in rows if r["league"] == lg], "v2")}
            for lg in sorted({r["league"] for r in rows if r["league"]})
        },
        # Apple-to-apple: batasi ke universe yang sama agar perbedaan gate tidak
        # mendominasi. `matched` = kedua arm eligible; `legacy_univ` = yang legacy ambil.
        "matched_both_eligible": {
            "n_fixtures": sum(1 for r in rows if r["legacy"].get("eligible") and r["v2"].get("eligible")),
            "legacy": _score([r for r in rows if r["legacy"].get("eligible") and r["v2"].get("eligible")], "legacy"),
            "v2": _score([r for r in rows if r["legacy"].get("eligible") and r["v2"].get("eligible")], "v2"),
        },
        "legacy_eligible_universe": {
            "n_fixtures": sum(1 for r in rows if r["legacy"].get("eligible")),
            "legacy": _score([r for r in rows if r["legacy"].get("eligible")], "legacy"),
            "v2": _score([r for r in rows if r["legacy"].get("eligible")], "v2"),
        },
        "changed_direction_or_line": sum(1 for r in rows if r["changed"]),
        "gate_counts": {
            "legacy_gated": sum(1 for r in rows if r["legacy"]["gated"]),
            "v2_gated": sum(1 for r in rows if r["v2"]["side"] is not None and not r["v2"]["eligible"]),
        },
    }
    Path(args.json).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json).write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: report[k] for k in ("arm", "weight", "min_edge", "n_snapshots", "overall",
                                             "matched_both_eligible", "legacy_eligible_universe",
                                             "changed_direction_or_line", "gate_counts")},
                     indent=2))

    def _f(m):
        roi = f"{m['roi_pct']:+.1f}%" if m["roi_pct"] is not None else "  —  "
        win = f"{m['win_pct']:.0f}%" if m["win_pct"] is not None else " — "
        return f"{roi} win {win} n{m['n_eligible']}"

    print(f"\n{'liga':<24}{'snap':>5} | {'LEGACY':<24} | {'ou_v2':<24} | Δroi")
    for lg, d in sorted(report["per_league"].items(),
                        key=lambda kv: -((kv[1]["legacy"]["n_eligible"] or 0) + (kv[1]["v2"]["n_eligible"] or 0))):
        l, v = d["legacy"], d["v2"]
        if (l["n_eligible"] or 0) + (v["n_eligible"] or 0) < 3:
            continue
        dr = (v["roi_pct"] or 0.0) - (l["roi_pct"] or 0.0)
        print(f"{lg[:23]:<24}{l['n_decisions']:>5} | {_f(l):<24} | {_f(v):<24} | {dr:+.1f}")
    print(f"\n→ {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
