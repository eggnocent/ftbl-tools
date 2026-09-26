"""Korpus: efek BERTUMPUK arm2(unfloor) + arm1(abstain-3.5) + arm4(league-block)."""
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
D = []
for r in rows:
    m = PK.search(r["r"] or "")
    if not m:
        continue
    D.append({"lg": (r["lg"] or "").strip().lower(), "line": float(m.group(2)),
              "dir": m.group(1), "model": float(m.group(3)), "win": int(r["correct"]),
              "odds": r["entry_odds"],
              "floored": ("[FLOORED]" in (r["r"] or "")) or ("[GATED:" in (r["r"] or ""))})

def stat(label, rs):
    n = len(rs)
    if not n:
        print(f"{label:<34} n=0"); return
    w = 100 * sum(r["win"] for r in rs) / n
    ro = [r for r in rs if r["odds"]]
    roi = 100 * sum(((r["odds"] - 1) if r["win"] else -1.0) for r in ro) / len(ro) if ro else 0
    br = sum(((r["model"] / 100 - r["win"]) ** 2) for r in rs) / n
    print(f"{label:<34} n={n:<5} win={w:>5.1f}% ROI={roi:>+6.1f}%(n{len(ro)}) Brier={br:.4f}")

no35 = lambda rs: [r for r in rs if r["line"] != 3.5]
noWeak = lambda rs: [r for r in rs if r["lg"] not in WEAK]

print(f"korpus {len(D)} (ber-odds {sum(1 for d in D if d['odds'])})\n")
print("== TANGGA ARM ==")
stat("S0 baseline terbit (non-gated)", [d for d in D if not d["floored"]])
stat("S1 +arm2 unfloor (semua)", D)
stat("S2 +arm2+arm1 (unfloor, no-3.5)", no35(D))
stat("S3 +arm2+arm1+arm4 (stack penuh)", noWeak(no35(D)))
print("\n== KONTRIBUSI TUNGGAL (basis: terbit non-gated) ==")
base = [d for d in D if not d["floored"]]
stat("  arm1 saja (non-gated, no-3.5)", no35(base))
stat("  arm4 saja (non-gated, no-weak)", noWeak(base))
stat("  arm1+arm4 (non-gated)", noWeak(no35(base)))
print("\n== S3 per garis x arah ==")
s3 = noWeak(no35(D))
for ln in (2.5, 3.5):
    for dr in ("Over", "Under"):
        sub = [r for r in s3 if r["line"] == ln and r["dir"] == dr]
        if sub:
            stat(f"  {ln} {dr}", sub)
