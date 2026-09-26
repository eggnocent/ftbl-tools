"""A/B paired replay O/U dari ou_replay_snapshots (input beku).

Menjalankan selektor mentah (`_python_select_markets.__wrapped__`) pada input yang
SAMA untuk dua konfigurasi (baseline vs arm), lalu settle vs hasil aktual → A/B
paired sejati (bukan arm berurutan).

Pakai:
  venv/bin/python -m backend.tools.ou_arm_ab_replay                 # baseline vs suppress-3.5
  venv/bin/python -m backend.tools.ou_arm_ab_replay --edge-floor -999
"""
from __future__ import annotations

import argparse
import copy
import json

from dotenv import load_dotenv

# Muat .env SEBELUM impor market_service agar konstanta *_CFG mencerminkan
# konfigurasi produksi (baseline = perilaku produksi saat ini).
load_dotenv()

from sqlalchemy import text  # noqa: E402

from backend.models.database import SessionLocal  # noqa: E402
from backend.services import market_service as ms  # noqa: E402


def _settle(direction: str, line: float, total: int) -> str | None:
    if total > line:
        return "WIN" if direction == "Over" else "LOSS"
    if total < line:
        return "WIN" if direction == "Under" else "LOSS"
    return "PUSH"


def _roi(res: str, odds: float) -> float:
    if res == "WIN":
        return odds - 1.0
    if res == "LOSS":
        return -1.0
    return 0.0


def _apply(cfg_base: set, edge_floor: float, prob_source: str, league_block: set | None = None,
           edge_ceiling: dict | None = None):
    ms._OU_SUPPRESS_LINES_CFG = set(cfg_base)
    ms._OU_EDGE_FLOOR_CFG = edge_floor
    ms._OU_PROB_SOURCE_CFG = prob_source
    ms._OU_LEAGUE_BLOCK_CFG = set(league_block or ())
    ms._OU_LEAGUE_EDGE_CEILING_CFG = dict(edge_ceiling or {})


def _run(inputs: dict) -> dict:
    return ms._python_select_markets.__wrapped__(**copy.deepcopy(inputs))["over_under"]


def _agg(label: str, rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        print(f"{label:<22} n=0")
        return {}
    wins = sum(1 for r in rows if r["res"] == "WIN")
    rois = [r["roi"] for r in rows if r["roi"] is not None]
    briers = [r["brier"] for r in rows if r["brier"] is not None]
    print(f"{label:<22} n={n:<4} win={100*wins/n:>5.1f}% "
          f"ROI={100*sum(rois)/len(rois) if rois else 0:>+6.1f}%(n{len(rois)}) "
          f"Brier={sum(briers)/len(briers) if briers else 0:.4f}")
    return {"n": n, "win": wins / n, "roi": sum(rois) / len(rois) if rois else 0,
            "brier": sum(briers) / len(briers) if briers else 0}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--edge-floor", type=float, default=None, help="arm kedua: OU_EDGE_FLOOR")
    ap.add_argument("--arm-lines", default="3.5", help="garis yang disupresi/ABSTAIN di arm (koma)/kosong")
    ap.add_argument("--abstain-lines", default=None, help="alias --arm-lines (arm abstain: gate garis tsb)")
    ap.add_argument("--prob-source", default=None, help="arm: OU_PROB_SOURCE (blend/ensemble)")
    ap.add_argument("--league-block", default=None,
                    help="arm: OU_LEAGUE_BLOCK (nama liga, koma). Cth: 'MLS,Liga 1 Peru,Russian Premier League'")
    ap.add_argument("--edge-ceiling", default=None,
                    help="arm eksperimen: OU_LEAGUE_EDGE_CEILING ('liga:max_edge', koma). Cth: 'MLS:0'")
    args = ap.parse_args()
    if args.abstain_lines is not None:
        args.arm_lines = args.abstain_lines

    db = SessionLocal()
    snaps = [(r[0], json.loads(r[1])) for r in db.execute(
        text("SELECT match_id, payload FROM ou_replay_snapshots"))]
    scores = {r[0]: (r[1], r[2]) for r in db.execute(text(
        "SELECT id, home_score, away_score FROM matches WHERE home_score IS NOT NULL"))}
    db.close()

    arm_lines = {float(x) for x in args.arm_lines.split(",") if x.strip()}
    arm_block = {x.strip().lower() for x in (args.league_block or "").replace(";", ",").split(",")
                 if x.strip()}
    arm_ceiling = ms.parse_league_edge_ceiling(args.edge_ceiling or "")
    _ORIG_FLOOR = ms._OU_EDGE_FLOOR_CFG
    _ARM_FLOOR = args.edge_floor if args.edge_floor is not None else _ORIG_FLOOR
    _ORIG_PS = ms._OU_PROB_SOURCE_CFG
    _ARM_PS = args.prob_source or _ORIG_PS

    base_rows, arm_rows, changed = [], [], 0
    baseline_ok, baseline_tot = 0, 0
    changed_pairs: list = []
    for mid, p in snaps:
        inputs = p.get("selector_inputs")
        if not inputs:
            continue
        if mid is None or mid not in scores:
            continue
        hs, as_ = scores[mid]
        total = int(hs) + int(as_)

        try:
            _apply(set(), _ORIG_FLOOR, _ORIG_PS, set(), {})
            b = _run(inputs)
            _apply(arm_lines, _ARM_FLOOR, _ARM_PS, arm_block, arm_ceiling)
            a = _run(inputs)
        except Exception:
            continue

        pub = ((p.get("published") or {}).get("over_under") or {})
        if pub:
            same = (str(pub.get("prediction")) == str(b.get("prediction"))
                    and str(pub.get("line")) == str(b.get("line")))
            baseline_ok += 1 if same else 0
            baseline_tot += 1

        b_rec = a_rec = None
        for dst, ou, tag in ((base_rows, b, "b"), (arm_rows, a, "a")):
            d, ln = ou.get("prediction"), ou.get("line")
            if not d or ln is None:
                continue
            res = _settle(d, float(ln), total)
            odds = ou.get("entry_odds")
            rec = {"res": res, "roi": _roi(res, float(odds)) if (odds and res) else None,
                   "brier": (float(ou.get("model_pct")) / 100 - (1 if res == "WIN" else 0)) ** 2
                   if (ou.get("model_pct") is not None and res) else None,
                   "line": ln, "dir": d, "gated": bool(ou.get("gated"))}
            dst.append(rec)
            if tag == "b":
                b_rec = rec
            else:
                a_rec = rec
        if (b_rec and a_rec and (b_rec["line"], b_rec["dir"]) != (a_rec["line"], a_rec["dir"])):
            changed += 1
            if b_rec["roi"] is not None and a_rec["roi"] is not None:
                changed_pairs.append((b_rec, a_rec))

    print(f"snapshot dipakai: {len(base_rows)} | pick berubah karena arm: {changed} "
          f"| baseline cocok published: {baseline_ok}/{baseline_tot}\n")
    print("=== BASELINE ===")
    _agg("baseline", base_rows)
    for ln in sorted({r["line"] for r in base_rows}, key=lambda x: float(x)):
        _agg(f"  baseline line {ln}", [r for r in base_rows if r["line"] == ln])
    print("=== ARM ===")
    _agg(f"arm(lines={sorted(arm_lines) or '∅'} floor={args.edge_floor} "
         f"block={sorted(arm_block) or '∅'} ceiling={arm_ceiling or '∅'})", arm_rows)
    print("\n=== PORTOFOLIO (hanya pick non-gated / diterbitkan) ===")
    bp = [r for r in base_rows if not r["gated"]]
    ap = [r for r in arm_rows if not r["gated"]]
    _agg("baseline portfolio", bp)
    _agg("arm portfolio", ap)
    for label, rows in (("baseline", bp), ("arm", ap)):
        print(f"\n  -- {label} per garis x arah --")
        for ln in ("2.5", "3.5"):
            for d in ("Over", "Under"):
                sub = [r for r in rows if r["line"] == ln and r["dir"] == d]
                if sub:
                    _agg(f"    line {ln} {d}", sub)
    if changed_pairs:
        b_roi = [b["roi"] for b, _ in changed_pairs]
        a_roi = [a["roi"] for _, a in changed_pairs]
        print(f"\n-- subset {len(changed_pairs)} pick berubah --")
        print(f"   baseline ROI={100*sum(b_roi)/len(b_roi):+.1f}% | arm ROI={100*sum(a_roi)/len(a_roi):+.1f}%")
        from collections import Counter
        cnt = Counter(f"{b['line']}->{a['line']}" for b, a in changed_pairs)
        print("   perubahan garis:", dict(cnt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
