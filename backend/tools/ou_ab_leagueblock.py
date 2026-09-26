"""A/B korpus untuk arm LEAGUE-BLOCK: baseline (non-gated) vs minus liga lemah."""
import re
import sys

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from backend.models.database import SessionLocal
from sqlalchemy import text

BLOCK = {"mls", "liga 1 peru", "russian premier league", "scottish premiership"}

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT m.league lg, p.reasoning r, p.entry_odds, a.was_correct correct
    FROM predictions p JOIN matches m ON m.id=p.match_id
    JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL""")).fetchall()]
db.close()

PK = re.compile(r"(Over|Under)\s+([0-9.]+)\s+model=([0-9.]+)%")
D = []
for r in rows:
    m = PK.search(r["r"] or "")
    if not m:
        continue
    D.append({"lg": r["lg"], "line": float(m.group(2)), "model": float(m.group(3)),
              "win": int(r["correct"]), "odds": r["entry_odds"],
              "gated": ("[FLOORED]" in (r["r"] or "")) or ("[GATED:" in (r["r"] or ""))})

def stat(label, rs):
    n = len(rs)
    if not n:
        print(f"{label:<28} n=0"); return
    w = 100 * sum(r["win"] for r in rs) / n
    ro = [r for r in rs if r["odds"]]
    roi = 100 * sum(((r["odds"] - 1) if r["win"] else -1.0) for r in ro) / len(ro) if ro else 0
    br = sum(((r["model"] / 100 - r["win"]) ** 2) for r in rs) / n
    print(f"{label:<28} n={n:<5} win={w:>5.1f}% ROI={roi:>+6.1f}%(n{len(ro)}) Brier={br:.4f}")

base = [d for d in D if not d["gated"]]
arm = [d for d in base if d["lg"].strip().lower() not in BLOCK]
print(f"korpus {len(D)} | non-gated {len(base)} | arm (blokir 4 liga) {len(arm)}\n")
stat("BASELINE portfolio", base)
stat("ARM block portfolio", arm)
print()
kept = [d for d in base if d["lg"].strip().lower() in BLOCK]
stat("  (pick yg DIBLOKIR)", kept)
for lg in sorted({d["lg"] for d in kept}):
    stat(f"    {lg}", [d for d in kept if d["lg"] == lg])
