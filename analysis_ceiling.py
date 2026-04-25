"""
Researcher deep-dive: Kenapa BB stuck di 68-71% ceiling?

Hipotesis yang diuji empiris (data: OOS100 + Sprint4 = 279 unique matches):

  H1. Conf calibration broken — high-conf tidak lebih akurat
  H2. Home-bias accidental — BB win rate mirrored oleh naive home pick
  H3. Correlation trap — AH+O/U dari match sama, 1 loss = multi-market loss
  H4. Lost-match clustering — 1 fixture pattern dominan (draws)
  H5. Poisson calibration bias — model_pct vs actual hit rate mismatched
  H6. Line selection suboptimal — shallow vs deep pada edge sama
  H7. EU HDP untapped signal — bisa convert BB-None wins
  H8. Draw under-picking vs bookmaker implied
  H9. Market efficiency ceiling — implied_prob sendiri sudah 68-70%?
  H10. LLM value-add audit — LLM selective kinerja
"""
import json, re
from collections import Counter, defaultdict
from math import sqrt

# Load combined dataset
oos100 = json.load(open("logs/backtest_tier1_oos_sprint2_final.json"))["results"]
sprint4 = json.load(open("logs/backtest_sprint4_fresh200.json"))["results"]
seen = set(); combined = []
for src_lbl, src in [("OOS100", oos100), ("S4", sprint4)]:
    for r in src:
        sig = f"{r['league']}|{r['match']}|{r['score']}"
        if sig not in seen:
            seen.add(sig); combined.append({**r, "_src": src_lbl})

N = len(combined)

def tag_of(r):
    for _mk in ("asian_handicap","1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in ("SCENARIO_D","DISAGREE","LLM_OFF","AGREE"):
            if f"[{t}]" in _r: return t
    return "NO_TAG"

def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def parse_model_pct(s):
    m = re.search(r"model=([\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def parse_implied(s):
    m = re.search(r"implied=([\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def parse_pois(s):
    m = re.search(r"Poisson:\s*H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%", s or "")
    if m: return float(m.group(1)), float(m.group(2)), float(m.group(3))
    return None, None, None

def actual_outcome(r):
    try:
        h,a = r["score"].split("-")
        h,a = int(h), int(a)
        return "Home" if h>a else ("Away" if h<a else "Draw")
    except: return "?"

def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k/n; d_ = 1+z*z/n
    c = (p + z*z/(2*n))/d_
    b = (z*sqrt(p*(1-p)/n + z*z/(4*n*n)))/d_
    return (max(0,c-b), min(1,c+b))

print("=" * 80)
print(f"  CEILING ANALYSIS  |  {N} unique matches")
print("=" * 80)

# Baseline BB
bb_w = sum(1 for r in combined if r["bb_correct"] is True)
bb_l = sum(1 for r in combined if r["bb_correct"] is False)
bb_p = sum(1 for r in combined if r["bb_correct"] is None)
bb_e = bb_w + bb_l
print(f"\nBaseline: BB {bb_w}/{bb_e} = {round(bb_w/bb_e*100)}%  ({bb_p} push)")

# ═══════════════════════════════════════════════════════════════════════════
# H1: Conf calibration — apakah conf predictive?
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H1: Confidence calibration — apakah conf tinggi = akurasi tinggi?")
print("─" * 80)
conf_buckets = [("0.52-0.57", 0.52, 0.57), ("0.58-0.62", 0.58, 0.62),
                ("0.63-0.67", 0.63, 0.67), ("0.68-0.72", 0.68, 0.72), ("≥0.73", 0.73, 1.0)]
for label, lo, hi in conf_buckets:
    subset = []
    for r in combined:
        mkt = r["best_bet_market"]
        if not mkt or r["bb_correct"] is None: continue
        conf = (r["markets"].get(mkt) or {}).get("confidence") or 0
        if lo <= conf <= hi:
            subset.append(r["bb_correct"])
    w = sum(1 for x in subset if x)
    n = len(subset)
    if n == 0: continue
    ac = round(w/n*100)
    lo_ci, hi_ci = wilson(w, n)
    expected = int((lo+hi)/2*100)
    print(f"  conf {label:<11}  n={n:3d}  acc={w}/{n}={ac}%  CI=[{round(lo_ci*100)}%-{round(hi_ci*100)}%]  expected~{expected}%  delta={ac-expected:+d}")

# ═══════════════════════════════════════════════════════════════════════════
# H2: Home-bias — naive "always home" comparison
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H2: Home-bias — apakah BB cuma follow home advantage?")
print("─" * 80)
home_actual = sum(1 for r in combined if actual_outcome(r) == "Home")
print(f"  Actual Home win rate: {home_actual}/{N} = {round(home_actual/N*100)}%")
# BB picks yang "biased towards home" (AH Home fav, O/U Over, etc.)
bb_home_pick = 0
bb_home_correct = 0
for r in combined:
    mkt = r["best_bet_market"]
    md = r["markets"].get(mkt) or {}
    pred = str(md.get("predicted","")).lower()
    if mkt == "asian_handicap" and "home" in str(md.get("side","")).lower():
        bb_home_pick += 1
        if r["bb_correct"] is True: bb_home_correct += 1
    elif mkt == "1x2" and "home" in pred:
        bb_home_pick += 1
        if r["bb_correct"] is True: bb_home_correct += 1
print(f"  BB picks yang Home-side: {bb_home_pick}")
print(f"  BB Home-side correct: {bb_home_correct}/{bb_home_pick} = {round(bb_home_correct/bb_home_pick*100) if bb_home_pick else 0}%")

# ═══════════════════════════════════════════════════════════════════════════
# H3: Correlation trap — AH+O/U sama match kalah bareng?
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H3: Market correlation — matches yang LOSS multi-market")
print("─" * 80)
double_loss = 0
for r in combined:
    ah_c = (r["markets"].get("asian_handicap") or {}).get("correct")
    ou_c = (r["markets"].get("over_under") or {}).get("correct")
    if ah_c is False and ou_c is False: double_loss += 1
print(f"  AH dan O/U DUA-DUANYA salah (di 1 match): {double_loss}")
print(f"  → Implikasi: sinyal AH+O/U di match tertentu saling reinforce kesalahan")

# ═══════════════════════════════════════════════════════════════════════════
# H4: Lost-match clustering — pattern di BB losses
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H4: Lost-match pattern")
print("─" * 80)
losses = [r for r in combined if r["bb_correct"] is False]
# Score distribution
score_c = Counter(r["score"] for r in losses)
print(f"  Total BB losses: {len(losses)}")
print(f"  Top loss scores:")
for s,n in score_c.most_common(8):
    print(f"    {s}: {n}  ({round(n/len(losses)*100)}%)")
# Outcome distribution
out_c = Counter(actual_outcome(r) for r in losses)
print(f"  Outcome di losses: {dict(out_c)}")
draws_in_losses = out_c["Draw"]
print(f"  → Draws = {draws_in_losses}/{len(losses)} = {round(draws_in_losses/len(losses)*100)}% of all BB losses")
# Compare actual Draw rate overall
print(f"  → Actual Draw rate overall: {sum(1 for r in combined if actual_outcome(r)=='Draw')}/{N} = {round(sum(1 for r in combined if actual_outcome(r)=='Draw')/N*100)}%")

# ═══════════════════════════════════════════════════════════════════════════
# H5: Poisson calibration bucket analysis
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H5: Poisson model_pct calibration (AH BB only)")
print("─" * 80)
ah_bb = [r for r in combined if r["best_bet_market"] == "asian_handicap"]
calib = defaultdict(lambda: {"w":0,"l":0})
for r in ah_bb:
    ah = r["markets"].get("asian_handicap") or {}
    pct = parse_model_pct(ah.get("reasoning"))
    if pct is None: continue
    bucket = int(pct // 5) * 5
    if r["bb_correct"] is True: calib[bucket]["w"] += 1
    elif r["bb_correct"] is False: calib[bucket]["l"] += 1
for b in sorted(calib):
    d_ = calib[b]
    ev = d_["w"] + d_["l"]
    if ev < 3: continue
    ac = round(d_["w"]/ev*100)
    expected = b + 2  # midpoint
    lo, hi = wilson(d_["w"], ev)
    status = "✓" if ac >= expected - 5 else ("LOW" if ac < expected - 10 else "OK")
    print(f"  model_pct {b}-{b+5}%:  {d_['w']:2d}/{ev:<3d}  actual={ac}%  expected~{expected}%  delta={ac-expected:+3d}  [{status}]  CI=[{round(lo*100)}%-{round(hi*100)}%]")

# ═══════════════════════════════════════════════════════════════════════════
# H6: Line selection — apakah deep line kalah sama shallow di edge sama?
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H6: AH Line depth analysis — shallow vs deep")
print("─" * 80)
line_perf = defaultdict(lambda: {"w":0,"l":0})
for r in ah_bb:
    ah = r["markets"].get("asian_handicap") or {}
    pred = ah.get("predicted","")
    m = re.search(r"([+\-]\d+\.\d+)", pred)
    if not m: continue
    line = m.group(1)
    frac = abs(float(line)) % 1
    depth_lbl = "shallow(.25)" if abs(float(line)) <= 0.25 else ("mid(.50)" if abs(float(line)) <= 0.50 else "deep(.75+)")
    if r["bb_correct"] is True: line_perf[depth_lbl]["w"] += 1
    elif r["bb_correct"] is False: line_perf[depth_lbl]["l"] += 1
for k, d_ in sorted(line_perf.items()):
    ev = d_["w"]+d_["l"]
    ac = round(d_["w"]/ev*100) if ev else 0
    lo, hi = wilson(d_["w"], ev)
    print(f"  Line {k:<14}  {d_['w']}/{ev} = {ac}%  CI=[{round(lo*100)}%-{round(hi*100)}%]")

# ═══════════════════════════════════════════════════════════════════════════
# H7: EU HDP untapped signal
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H7: EU HDP audit — should it be in BB pool?")
print("─" * 80)
eu_all = [r for r in combined if (r["markets"].get("eu_handicap") or {}).get("correct") is not None]
eu_w = sum(1 for r in eu_all if (r["markets"].get("eu_handicap") or {}).get("correct") is True)
print(f"  EU HDP market acc (all): {eu_w}/{len(eu_all)} = {round(eu_w/len(eu_all)*100)}%")
# BB-None cases
bb_none = [r for r in combined if r["best_bet_market"] is None]
eu_in_none = [r for r in bb_none if (r["markets"].get("eu_handicap") or {}).get("correct") is True]
print(f"  EU HDP wins in BB-None ({len(bb_none)} matches): {len(eu_in_none)} ({round(len(eu_in_none)/len(bb_none)*100) if bb_none else 0}%)")
# If we swapped BB-None for EU HDP, hypothetical gain
hypo_new_wins = bb_w + len(eu_in_none)
print(f"  Hypothetical BB if EU-fallback aktif di BB-None: {hypo_new_wins}/{bb_e + len(eu_in_none)} = {round(hypo_new_wins/(bb_e+len(eu_in_none))*100)}%")

# ═══════════════════════════════════════════════════════════════════════════
# H8: Draw under-picking forensic
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H8: Draw pick forensic")
print("─" * 80)
draw_picks = [r for r in combined if (r["markets"].get("1x2") or {}).get("predicted") == "Draw"]
actual_draws = [r for r in combined if actual_outcome(r) == "Draw"]
draw_pick_correct = sum(1 for r in draw_picks if (r["markets"].get("1x2") or {}).get("correct") is True)
print(f"  We pick Draw: {len(draw_picks)} times ({round(len(draw_picks)/N*100)}%)  → correct {draw_pick_correct}/{len(draw_picks)} = {round(draw_pick_correct/len(draw_picks)*100) if draw_picks else 0}%")
print(f"  Actual Draw rate: {len(actual_draws)}/{N} = {round(len(actual_draws)/N*100)}%")
print(f"  Gap = {round(len(actual_draws)/N*100) - round(len(draw_picks)/N*100)}pp under-pick")

# Poisson pd distribution at actual draws
pd_at_draws = []
for r in actual_draws:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    _, pd_, _ = parse_pois(_r)
    if pd_ is not None: pd_at_draws.append(pd_)
if pd_at_draws:
    print(f"  Poisson pd_ distribution at ACTUAL draws (n={len(pd_at_draws)}):")
    print(f"    mean={sum(pd_at_draws)/len(pd_at_draws):.1f}%  max={max(pd_at_draws):.1f}%  min={min(pd_at_draws):.1f}%")
    # How many had pd >= 26% (draw zone threshold)?
    high_pd = sum(1 for pd_ in pd_at_draws if pd_ >= 26)
    print(f"    pd ≥ 26% (draw zone): {high_pd}/{len(pd_at_draws)} = {round(high_pd/len(pd_at_draws)*100)}%")

# ═══════════════════════════════════════════════════════════════════════════
# H9: Market efficiency — apakah implied_prob sendiri sudah ~68%?
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H9: Market efficiency — apakah implied_prob mencapai 68-70% di BB picks?")
print("─" * 80)
# Rata-rata implied_prob saat BB
bb_implied = []
for r in combined:
    mkt = r["best_bet_market"]
    if not mkt: continue
    md = r["markets"].get(mkt) or {}
    imp = parse_implied(md.get("reasoning"))
    if imp is not None: bb_implied.append(imp)
if bb_implied:
    print(f"  BB picks: mean implied_prob = {sum(bb_implied)/len(bb_implied):.1f}% (n={len(bb_implied)})")
    print(f"  → Bookmaker already predict ~{sum(bb_implied)/len(bb_implied):.0f}% probability at our BB picks")
# Apakah implied_prob sendiri akurat?
bb_implied_acc = sum(1 for r in combined if r["bb_correct"] is True) / max(1, sum(1 for r in combined if r["bb_correct"] is not None))
print(f"  Our actual hit rate: {bb_implied_acc*100:.1f}%")
print(f"  Gap vs implied = {bb_implied_acc*100 - (sum(bb_implied)/len(bb_implied) if bb_implied else 0):+.1f}pp")

# ═══════════════════════════════════════════════════════════════════════════
# H10: LLM value-add — apakah LLM signal benar-benar add value?
# ═══════════════════════════════════════════════════════════════════════════
print("\n" + "─" * 80)
print("H10: LLM value-add audit — Turn 1 direction picks vs baseline")
print("─" * 80)
llm_only_1x2 = []  # LLM direction vs actual 1X2 result
for r in combined:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    m = re.search(r"LLM=(\w+)\s+Poi=(\w+)", _r)
    if not m: continue
    llm_pick = m.group(1)
    actual = actual_outcome(r)
    if actual != "?": llm_only_1x2.append((llm_pick, actual))
# LLM direct hit rate
llm_direct_w = sum(1 for p,a in llm_only_1x2 if p == a)
llm_direct_ac = round(llm_direct_w/len(llm_only_1x2)*100) if llm_only_1x2 else 0
print(f"  LLM Turn 1 1X2 direct pick acc: {llm_direct_w}/{len(llm_only_1x2)} = {llm_direct_ac}%")
# Poi direct
poi_only = []
for r in combined:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    m = re.search(r"LLM=(\w+)\s+Poi=(\w+)", _r)
    if not m: continue
    poi_pick = m.group(2)
    actual = actual_outcome(r)
    if actual != "?": poi_only.append((poi_pick, actual))
poi_direct_w = sum(1 for p,a in poi_only if p == a)
poi_direct_ac = round(poi_direct_w/len(poi_only)*100) if poi_only else 0
print(f"  Poisson direct 1X2 direction acc: {poi_direct_w}/{len(poi_only)} = {poi_direct_ac}%")
print(f"  → LLM delta vs Poisson: {llm_direct_ac - poi_direct_ac:+d}pp")

# Literature baseline
print(f"\n  📚 Literature baselines:")
print(f"    Bookmaker implied 1X2 hit rate: ~55-60% (home-weighted)")
print(f"    Dixon-Coles model (1997): 53-55% 1X2")
print(f"    Pro tipster average: ~50-55% on level-stakes")
print(f"    Academic LLM models (2023+): ~58-62%")

print("\n" + "=" * 80)
