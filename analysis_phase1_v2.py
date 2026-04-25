"""
Re-investigate Phase 1 FLIP logic dengan dataset gabungan.

Data:
  - Sprint 2 OOS final (100 match, latest Sprint 2 code)
  - Sprint 4 fresh 200 match (latest code state)
  → Dedup by match_id, total ~280-300 unique matches

Pertanyaan:
  1. Di DISAGREE edge 5-8%, margin direction acc di sample besar (vs Phase 1 24%)?
  2. FLIP acc sekarang (dedup combined)?
  3. Per-edge bucket calibration — apakah pattern masih sama?
  4. Per-liga DISAGREE behavior?
  5. Apakah LLM direction di DISAGREE better/worse than Phase 1 claimed?
"""
import json, re
from collections import Counter, defaultdict
from math import sqrt

# Load both datasets
try:
    oos100 = json.load(open("logs/backtest_tier1_oos_sprint2_final.json"))["results"]
except Exception:
    oos100 = json.load(open("logs/backtest_tier1_oos.json"))["results"]

sprint4 = json.load(open("logs/backtest_sprint4_fresh200.json"))["results"]

# Dedupe by match_id + match+score signature (DB has duplicates)
seen = set()
combined = []
for src_lbl, src in [("OOS100", oos100), ("S4", sprint4)]:
    for r in src:
        sig = f"{r['league']}|{r['match']}|{r['score']}"
        if sig not in seen:
            seen.add(sig)
            combined.append({**r, "_src": src_lbl})

print("=" * 80)
print(f"  PHASE 1 RE-INVESTIGATION  |  {len(combined)} unique matches (OOS100 + Sprint4 dedup)")
print("=" * 80)

def tag_of(r):
    for _mk in ("asian_handicap","1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in ("SCENARIO_D","DISAGREE","LLM_OFF","AGREE"):
            if f"[{t}]" in _r: return t
    return "NO_TAG"

def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k/n; denom = 1+z*z/n
    c = (p + z*z/(2*n))/denom
    b = (z*sqrt(p*(1-p)/n + z*z/(4*n*n)))/denom
    return (max(0,c-b), min(1,c+b))


# ─── Q1: DISAGREE edge bucket analysis (core Phase 1 validation) ─────────────
print("\n─── Q1: AH DISAGREE — margin direction vs LLM direction ───")
# Note: di Sprint 2 onward, FLIP sudah aktif → edge_ah di reasoning adalah POST-flip
# Untuk analisis benar, perlu identifikasi: matches yang FLIP vs matches yang didn't flip
# Flipped matches di reasoning punya "FwB-FLIP"

disagree_ah = []
for r in combined:
    if tag_of(r) != "DISAGREE": continue
    ah = r["markets"].get("asian_handicap") or {}
    if ah.get("correct") is None: continue
    reason = ah.get("reasoning") or ""
    is_flipped = "FwB-FLIP" in reason
    edge = parse_edge(reason)
    disagree_ah.append({
        "match": r["match"], "score": r["score"], "league": r["league"],
        "ah_correct": ah["correct"], "edge": edge, "is_flipped": is_flipped,
        "src": r["_src"],
    })

print(f"  Total AH DISAGREE evaluable: {len(disagree_ah)}")
flipped = [x for x in disagree_ah if x["is_flipped"]]
not_flipped = [x for x in disagree_ah if not x["is_flipped"]]
print(f"    FLIP triggered: {len(flipped)}")
print(f"    Not flipped (margin kept): {len(not_flipped)}")

# FLIP accuracy
flip_w = sum(1 for x in flipped if x["ah_correct"])
lo, hi = wilson(flip_w, len(flipped))
print(f"\n  FLIP accuracy: {flip_w}/{len(flipped)} = {round(flip_w/len(flipped)*100) if flipped else 0}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]")

# Margin accuracy (not-flipped matches) per edge bucket
print(f"\n  Margin (not-flipped) accuracy per edge bucket (sample besar vs Phase 1):")
buckets = [("<3%",-99,3), ("3-5%",3,5), ("5-8%",5,8), ("8-12%",8,12), ("≥12%",12,99)]
for label, lo_e, hi_e in buckets:
    sub = [x for x in not_flipped if x["edge"] is not None and lo_e <= x["edge"] < hi_e]
    if not sub: continue
    w = sum(1 for x in sub if x["ah_correct"])
    lo_ci, hi_ci = wilson(w, len(sub))
    phase1 = {"<3%":"80%","3-5%":"40%","5-8%":"24%","8-12%":"50%","≥12%":"50%"}.get(label,"?")
    print(f"    edge {label:<6}  n={len(sub):3d}  margin {w}/{len(sub)} = {round(w/len(sub)*100)}%  CI=[{round(lo_ci*100)}%-{round(hi_ci*100)}%]  (Phase 1: {phase1})")

# ─── Q2: Per-source comparison (OOS100 vs S4) ───────────────────────────────
print("\n─── Q2: Per-dataset FLIP behavior ───")
for src in ("OOS100", "S4"):
    subset = [x for x in flipped if x["src"] == src]
    w = sum(1 for x in subset if x["ah_correct"])
    ev = len(subset)
    ac = round(w/ev*100) if ev else 0
    lo, hi = wilson(w, ev)
    print(f"  {src}: FLIP {w}/{ev} = {ac}%  CI=[{round(lo*100)}%-{round(hi*100)}%]")

# ─── Q3: AH BB per-tag in combined ──────────────────────────────────────────
print("\n─── Q3: AH BB per tag (combined) ───")
for tag in ("AGREE", "DISAGREE"):
    w,l = 0,0
    for r in combined:
        if tag_of(r) != tag: continue
        if r["best_bet_market"] != "asian_handicap": continue
        if r["bb_correct"] is True: w += 1
        elif r["bb_correct"] is False: l += 1
    ev = w+l
    lo, hi = wilson(w, ev)
    print(f"  AH-{tag:<10} {w}/{ev} = {round(w/ev*100) if ev else 0}%  CI=[{round(lo*100)}%-{round(hi*100)}%]")

# ─── Q4: 1X2 LLM vs Poi per scenario (combined) ───────────────────────────
print("\n─── Q4: 1X2 scenario analysis (combined) ───")
agree_w, agree_e = 0, 0
llm_w, llm_e = 0, 0
poi_w, poi_e = 0, 0
for r in combined:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    m = re.search(r"LLM=(\w+)\s+Poi=(\w+)\s*\[(\w+)\].*?final=(\w+)", _r)
    if not m: continue
    llm, poi, tag, fin = m.group(1), m.group(2), m.group(3), m.group(4)
    c = (r["markets"].get("1x2") or {}).get("correct")
    if c is None: continue
    if llm == poi:
        agree_e += 1
        if c: agree_w += 1
    elif fin == llm:
        llm_e += 1
        if c: llm_w += 1
    elif fin == poi:
        poi_e += 1
        if c: poi_w += 1

for lbl, w, e in [("AGREE", agree_w, agree_e), ("DISAGREE → LLM", llm_w, llm_e), ("DISAGREE → Poi", poi_w, poi_e)]:
    ev = e
    ac = round(w/ev*100) if ev else 0
    lo, hi = wilson(w, ev)
    print(f"  {lbl:<22}  {w}/{ev} = {ac}%  CI=[{round(lo*100)}%-{round(hi*100)}%]")

# ─── Q5: Conclusion ──────────────────────────────────────────────────────────
print("\n─── Q5: Data-based conclusion ───")
print("  Phase 1 hypothesis (100-match): FLIP bucket edge 5-8% → LLM 76% correct")
flip_5to8 = [x for x in flipped if x["edge"] is not None and 5 <= x["edge"] < 8]
flip_lo, flip_hi = wilson(sum(1 for x in flip_5to8 if x["ah_correct"]), len(flip_5to8))
flip_5to8_w = sum(1 for x in flip_5to8 if x["ah_correct"])
print(f"  Current sample (combined): FLIP edge 5-8% {flip_5to8_w}/{len(flip_5to8)} = {round(flip_5to8_w/len(flip_5to8)*100) if flip_5to8 else 0}%  CI=[{round(flip_lo*100)}%-{round(flip_hi*100)}%]")

# Non-flipped bucket 5-8% — where FLIP DIDN'T fire
nf_5to8 = [x for x in not_flipped if x["edge"] is not None and 5 <= x["edge"] < 8]
nf_5to8_w = sum(1 for x in nf_5to8 if x["ah_correct"])
nf_lo, nf_hi = wilson(nf_5to8_w, len(nf_5to8))
print(f"  Comparison: Not-flipped edge 5-8% (margin kept) = {nf_5to8_w}/{len(nf_5to8)} = {round(nf_5to8_w/len(nf_5to8)*100) if nf_5to8 else 0}%  CI=[{round(nf_lo*100)}%-{round(nf_hi*100)}%]")

print("\n" + "=" * 80)
