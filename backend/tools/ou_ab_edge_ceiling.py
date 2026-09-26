"""Korpus: arm EDGE-CEILING vs HARD-BLOCK vs baseline utk MLS/Peru/Russian."""
import re
import sys

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from backend.models.database import SessionLocal
from sqlalchemy import text

WEAK = {"mls", "liga 1 peru", "russian premier league"}

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT m.league lg, p.reasoning r, p.entry_odds, a.was_correct correct
    FROM predictions p JOIN matches m ON m.id=p.match_id
    JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL""")).fetchall()]
db.close()

PK = re.compile(r"(Over|Under)\s+([0-9.]+)\s+model=([0-9.]+)%")
EG = re.compile(r"edge=([-+]?[0-9.]+)%")
D = []
for r in rows:
    m, e = PK.search(r["r"] or ""), EG.search(r["r"] or "")
    if not m or not e:
        continue
    D.append({"lg": (r["lg"] or "").strip().lower(), "line": float(m.group(2)),
              "dir": m.group(1), "edge": float(e.group(1)), "model": float(m.group(3)),
              "win": int(r["correct"]), "odds": r["entry_odds"],
              "floored": ("[FLOORED]" in (r["r"] or "")) or ("[GATED:" in (r["r"] or ""))})

def stat(label, rs):
    n = len(rs)
    if not n:
        print(f"{label:<44} n=0"); return
    w = 100 * sum(r["win"] for r in rs) / n
    ro = [r for r in rs if r["odds"]]
    roi = 100 * sum(((r["odds"] - 1) if r["win"] else -1.0) for r in ro) / len(ro) if ro else None
    br = sum(((r["model"] / 100 - r["win"]) ** 2) for r in rs) / n
    r_ = f"{roi:>+6.1f}(n{len(ro)})" if roi is not None else "   --    "
    print(f"{label:<44} n={n:<5} win={w:>5.1f}% ROI={r_} Brier={br:.4f}")

base = [d for d in D if not d["floored"]]
print(f"korpus {len(D)} | non-gated {len(base)}\n")
stat("BASELINE (published)", base)
for c in (0.0, 3.0, 5.0):
    keep = [d for d in base if not (d["lg"] in WEAK and d["edge"] > c)]
    stat(f"EDGE-CEILING {c:>3.0f}% (liga lemah, edge>{c:.0f} dibuang)", keep)
stat("HARD-BLOCK (semua pick liga lemah dibuang)",
     [d for d in base if d["lg"] not in WEAK])
print()
weak = [d for d in base if d["lg"] in WEAK]
stat("  pick liga lemah (diperlakukan)", weak)
stat("    edge ≤ 0 (disisakan ceiling-0)", [d for d in weak if d["edge"] <= 0])
stat("    edge > 0 (dibuang ceiling-0)", [d for d in weak if d["edge"] > 0])
