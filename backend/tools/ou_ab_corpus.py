"""A/B korpus MAKSIMAL: semua arm yang bisa disimulasikan, n besar.
- baseline  : portofolio terbit (non-gated)
- arm unfloor: semua pick (edge-floor dimatikan)
- arm abstain3.5: non-gated minus garis 3.5
Metrik: win%/Brier di n penuh; ROI di baris ber-odds (entry_odds)."""
import sys, re
sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from collections import defaultdict
from backend.models.database import SessionLocal
from sqlalchemy import text

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT p.reasoning r, p.entry_odds, a.was_correct correct
    FROM predictions p JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL""")).fetchall()]
db.close()

PK = re.compile(r"(Over|Under)\s+([0-9.]+)\s+model=([0-9.]+)%")
D = []
for r in rows:
    m = PK.search(r["r"] or "")
    if not m:
        continue
    gated = ("[FLOORED]" in (r["r"] or "")) or ("[GATED:" in (r["r"] or ""))
    D.append({"dir": m.group(1), "line": float(m.group(2)), "model": float(m.group(3)),
              "win": int(r["correct"]), "gated": gated, "odds": r["entry_odds"]})

def stat(label, rs):
    n = len(rs)
    if not n:
        print(f"{label:<30} n=0"); return
    w = 100*sum(r["win"] for r in rs)/n
    ro = [r for r in rs if r["odds"]]
    roi = 100*sum(((r["odds"]-1) if r["win"] else -1.0) for r in ro)/len(ro) if ro else 0
    br = sum(((r["model"]/100 - r["win"])**2) for r in rs)/n
    print(f"{label:<30} n={n:<5} win={w:>5.1f}% ROI={roi:>+6.1f}%(n{len(ro)}) Brier={br:.4f}")

print(f"korpus: {len(D)} (ber-odds {sum(1 for d in D if d['odds'])}) | gated {sum(1 for d in D if d['gated'])}\n")
for tag, keep in (("baseline terbit", lambda d: not d["gated"]),
                  ("arm unfloor (semua)", lambda d: True),
                  ("arm abstain 3.5", lambda d: (not d["gated"]) and d["line"] != 3.5)):
    print(f"== {tag} ==")
    stat("  ALL", [d for d in D if keep(d)])
    for ln in (2.5, 3.5):
        for dr in ("Over", "Under"):
            stat(f"    {ln} {dr}", [d for d in D if keep(d) and d["line"] == ln and d["dir"] == dr])
    print()
