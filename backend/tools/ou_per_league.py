"""Pola per-liga (Tier A+B), bebas-odds: share Over/Under, win% per garis & arah."""
import re
import sys

sys.path.insert(0, "/home/egnooc/Documents/footballTools")
from collections import defaultdict
from backend.models.database import SessionLocal
from sqlalchemy import text
from backend.core.tier_a_catalog import TIER_A_LEAGUES
from backend.scraper.espn import TIER_B_LEAGUES

TIERS = {n: "A" for n in [l.name for l in TIER_A_LEAGUES]}
TIERS.update({n: "B" for n in TIER_B_LEAGUES})

db = SessionLocal()
rows = [dict(r._mapping) for r in db.execute(text("""
    SELECT m.league lg, p.reasoning r, a.was_correct correct
    FROM predictions p JOIN matches m ON m.id=p.match_id
    JOIN accuracy_log a ON a.prediction_id=p.id
    WHERE p.prediction_type='over_under' AND a.was_correct IS NOT NULL""")).fetchall()]
db.close()

PK = re.compile(r"(Over|Under)\s+([0-9.]+)\s+model=([0-9.]+)%")
by = defaultdict(list)
for r in rows:
    if r["lg"] not in TIERS:
        continue
    m = PK.search(r["r"] or "")
    if not m:
        continue
    by[r["lg"]].append({"dir": m.group(1), "line": float(m.group(2)), "win": int(r["correct"])})

def w(rs):
    return (100 * sum(x["win"] for x in rs) / len(rs), len(rs)) if rs else (None, 0)

print(f"{'liga':<26} T {'n':>4} {'%Ov':>4} {'win':>5} {'2.5w':>5} {'2.5n':>4} {'3.5w':>5} {'3.5n':>4} {'Ov_w':>5} {'Un_w':>5}")
tot = defaultdict(list)
for lg, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
    tot[TIERS[lg]].extend(rs)
    ovs = 100 * sum(1 for x in rs if x["dir"] == "Over") / len(rs)
    wall, n = w(rs); w25, n25 = w([x for x in rs if x["line"] == 2.5])
    w35, n35 = w([x for x in rs if x["line"] == 3.5]); wo, _ = w([x for x in rs if x["dir"] == "Over"])
    wu, _ = w([x for x in rs if x["dir"] == "Under"])
    f = lambda v: f"{v:>5.1f}" if v is not None else "   --"
    print(f"{lg:<26} {TIERS[lg]} {n:>4} {ovs:>4.0f} {f(wall)} {f(w25)} {n25:>4} {f(w35)} {n35:>4} {f(wo)} {f(wu)}")
print()
for t in ("A", "B"):
    rs = tot[t]
    ovs = 100 * sum(1 for x in rs if x["dir"] == "Over") / len(rs)
    wall, n = w(rs); w25, n25 = w([x for x in rs if x["line"] == 2.5]); w35, n35 = w([x for x in rs if x["line"] == 3.5])
    print(f"TIER {t}: n={n} Over={ovs:.0f}% win={wall:.1f}% | 2.5={w25:.1f}%(n{n25}) 3.5={w35:.1f}%(n{n35})")
