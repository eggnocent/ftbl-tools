"""
Sprint 2 Deep Forensic Analysis — cari miss logic, bukan statistical noise.

Multi-angle investigation:
  1. Loss clustering: apakah ada pattern spesifik di BB-loss matches?
  2. Draw under-picking: 30% actual Draw, 6% picks. Mana missed opportunities?
  3. Home over-picking: 64% picks vs 43% actual. Salah di mana?
  4. Edge calibration: high-edge picks akurat? Calibration broken?
  5. Gate interactions: apakah ada gate fight gate?
  6. Per-league pathology: kenapa Bundesliga 65% vs La Liga 87%?
  7. BB-None analysis (23 matches): semua defensible atau ada yang seharusnya menang?
  8. Score pattern: outcome apa yang sering beat kita?
  9. Poisson calibration: model_pct vs actual frequency bucket analysis
  10. Market-specific loss analysis
"""
import json, re, sqlite3
from collections import Counter, defaultdict
from math import sqrt

d = json.load(open("logs/backtest_tier1_oos.json"))
results = d["results"]

def tag_of(r):
    for _mk in ("asian_handicap", "1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in ("SCENARIO_D","DISAGREE","LLM_OFF","AGREE"):
            if f"[{t}]" in _r: return t
    return "NO_TAG"

def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def parse_model_pct(s, key="model"):
    m = re.search(rf"{key}=([\d.]+)%", s or "")
    return float(m.group(1)) if m else None

def parse_pois(s):
    m = re.search(r"Poisson:\s*H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%", s or "")
    if m: return float(m.group(1)), float(m.group(2)), float(m.group(3))
    return None, None, None

def parse_lam(s):
    m = re.search(r"λ[_ ]gap=([\d.]+)", s or "")
    return float(m.group(1)) if m else None

def parse_score(r):
    try:
        h,a = r["score"].split("-")
        return int(h), int(a)
    except: return None, None

def actual_outcome(r):
    h,a = parse_score(r)
    if h is None: return "?"
    return "Home" if h>a else ("Away" if h<a else "Draw")

print("=" * 80)
print(f"  DEEP FORENSIC — Sprint 2 OOS  |  {len(results)} matches")
print("=" * 80)

# ─── [1] BB Losses — per-market breakdown ─────────────────────────────────────
losses = [r for r in results if r["bb_correct"] is False]
wins   = [r for r in results if r["bb_correct"] is True]
pushes = [r for r in results if r["bb_correct"] is None]
print(f"\n[1] BB Losses ({len(losses)}) | Wins ({len(wins)}) | Pushes ({len(pushes)})")
loss_by_mkt = Counter(r["best_bet_market"] for r in losses)
for mkt, n in loss_by_mkt.most_common():
    print(f"    {mkt}: {n} losses")

# ─── [2] Loss characteristics ─────────────────────────────────────────────────
print("\n[2] BB Loss characteristics:")
loss_tags = Counter(tag_of(r) for r in losses)
print(f"    Tags: {dict(loss_tags)}")

# Per-tag BB acc
for tag in ("AGREE", "DISAGREE"):
    w = sum(1 for r in results if tag_of(r)==tag and r["bb_correct"] is True)
    l = sum(1 for r in results if tag_of(r)==tag and r["bb_correct"] is False)
    p = sum(1 for r in results if tag_of(r)==tag and r["bb_correct"] is None)
    ev = w+l
    print(f"    Tag {tag}: {w}/{ev} = {round(w/ev*100) if ev else 0}%  ({p} push)")

# ─── [3] Draw matches — Did we miss them? ─────────────────────────────────────
print("\n[3] Draw match analysis:")
draw_matches = [r for r in results if actual_outcome(r) == "Draw"]
print(f"    Actual draws: {len(draw_matches)}/{len(results)} = {round(len(draw_matches)/len(results)*100)}%")
# Our 1x2 on these
picked_correct = 0; picked_draw = 0
for r in draw_matches:
    pred = (r["markets"].get("1x2") or {}).get("predicted")
    if pred == "Draw":
        picked_draw += 1
        picked_correct += 1
print(f"    We picked Draw on: {picked_draw}/{len(draw_matches)} = {round(picked_draw/len(draw_matches)*100)}%")

# Miss analysis: draws where BB lost
draw_bb_loss = [r for r in draw_matches if r["bb_correct"] is False]
print(f"    Draw matches where BB LOST: {len(draw_bb_loss)}")
draw_bb_loss_byrt = Counter(r["best_bet_market"] for r in draw_bb_loss)
print(f"    BB market di draw losses: {dict(draw_bb_loss_byrt)}")

# What was pd_ in these missed draws?
print("\n    Missed draws (BB lost) — pd_ distribution:")
for r in draw_bb_loss[:10]:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    ph, pd_, pa = parse_pois(_r)
    bb_mkt = r["best_bet_market"]
    bb_pred = (r["markets"].get(bb_mkt) or {}).get("predicted","")
    print(f"      {r['match'][:38]:38} {r['score']} | BB:{bb_mkt}:{bb_pred} | H={ph or 0:.0f} D={pd_ or 0:.0f} A={pa or 0:.0f}")

# ─── [4] Home over-picking analysis ───────────────────────────────────────────
print("\n[4] Home over-picking forensic:")
home_picks_1x2 = [r for r in results if (r["markets"].get("1x2") or {}).get("predicted") == "Home"]
home_picks_wrong = [r for r in home_picks_1x2 if (r["markets"].get("1x2") or {}).get("correct") is False]
print(f"    1X2 Home picks: {len(home_picks_1x2)}, wrong: {len(home_picks_wrong)} ({round(len(home_picks_wrong)/len(home_picks_1x2)*100)}%)")
# What did they actually end up as?
wrong_outcomes = Counter(actual_outcome(r) for r in home_picks_wrong)
print(f"    Actual outcome di wrong Home picks: {dict(wrong_outcomes)}")

# AH Home picks that lost
ah_home_loss = [r for r in results if r["best_bet_market"]=="asian_handicap"
                and "Home" in str((r["markets"].get("asian_handicap") or {}).get("side",""))
                and r["bb_correct"] is False]
print(f"    AH BB Home-side losses: {len(ah_home_loss)}")

# ─── [5] Edge calibration — is edge predictive? ───────────────────────────────
print("\n[5] AH BB edge calibration:")
buckets = {"<2%":(-99,2), "2-5%":(2,5), "5-8%":(5,8), "8-12%":(8,12), "12-20%":(12,20), ">=20%":(20,99)}
ah_bb = [r for r in results if r["best_bet_market"] == "asian_handicap"]
bucket_stats = defaultdict(lambda: {"w":0,"l":0})
for r in ah_bb:
    ah = r["markets"].get("asian_handicap") or {}
    e = parse_edge(ah.get("reasoning"))
    if e is None: continue
    for label, (lo, hi) in buckets.items():
        if lo <= e < hi:
            if r["bb_correct"] is True: bucket_stats[label]["w"] += 1
            elif r["bb_correct"] is False: bucket_stats[label]["l"] += 1
            break
for label in buckets:
    d_ = bucket_stats.get(label)
    if not d_ or (d_["w"]+d_["l"]) == 0: continue
    ev = d_["w"]+d_["l"]
    ac = round(d_["w"]/ev*100)
    print(f"    edge {label:<8}  {d_['w']}/{ev} = {ac}%")

# Expected: higher edge → higher hit rate (if calibrated). If reverse → Poisson overconfident at high edge.

# ─── [6] Per-league BB analysis ───────────────────────────────────────────────
print("\n[6] Per-league BB losses (Sprint 2):")
per_lg = defaultdict(lambda: {"w":0,"l":0,"p":0,"mkts":Counter()})
for r in results:
    lg = r["league"]
    if r["bb_correct"] is True: per_lg[lg]["w"] += 1
    elif r["bb_correct"] is False:
        per_lg[lg]["l"] += 1
        per_lg[lg]["mkts"][r["best_bet_market"]] += 1
    else: per_lg[lg]["p"] += 1
for lg, d_ in sorted(per_lg.items(), key=lambda x: x[1]["w"]/(x[1]["w"]+x[1]["l"]) if (x[1]["w"]+x[1]["l"]) else 0, reverse=True):
    ev = d_["w"]+d_["l"]
    ac = round(d_["w"]/ev*100) if ev else 0
    print(f"    {lg:<20} {d_['w']}/{ev} = {ac}%  loss markets: {dict(d_['mkts'])}")

# ─── [7] BB-None analysis ─────────────────────────────────────────────────────
print("\n[7] BB-None deep-dive (23 matches):")
bb_none = [r for r in results if r["best_bet_market"] is None]
# Of these, how many would have won if we had picked?
would_win = defaultdict(int)
for r in bb_none:
    for mkt in ["1x2","asian_handicap","over_under","btts","eu_handicap"]:
        md = r["markets"].get(mkt) or {}
        if md.get("correct") is True:
            would_win[mkt] += 1
print(f"    Hypothetical wins kalau pilih market X di BB-None:")
for k,v in would_win.items():
    print(f"      {k}: {v}/{len(bb_none)}")

# Sample BB-None match detail
print("\n    Sample BB-None reasoning (first 5):")
for r in bb_none[:5]:
    ah_r = (r["markets"].get("asian_handicap") or {}).get("reasoning","")[:120]
    ou_r = (r["markets"].get("over_under") or {}).get("reasoning","")[:120]
    print(f"      {r['match'][:35]:35} {r['score']}")
    print(f"        AH: {ah_r}")
    print(f"        OU: {ou_r}")

# ─── [8] Score pattern di losses ──────────────────────────────────────────────
print("\n[8] Score patterns di BB losses:")
loss_scores = Counter(r["score"] for r in losses)
print(f"    Top loss scores: {dict(loss_scores.most_common(10))}")

# ─── [9] Poisson calibration — model_pct vs hit rate ──────────────────────────
print("\n[9] Poisson model_pct calibration (AH):")
calib = defaultdict(lambda: {"w":0,"l":0})
for r in ah_bb:
    ah = r["markets"].get("asian_handicap") or {}
    pct = parse_model_pct(ah.get("reasoning"))
    if pct is None: continue
    bucket = (int(pct//5)*5)
    if r["bb_correct"] is True: calib[bucket]["w"] += 1
    elif r["bb_correct"] is False: calib[bucket]["l"] += 1
for b in sorted(calib):
    d_ = calib[b]
    ev = d_["w"]+d_["l"]
    if ev < 2: continue
    ac = round(d_["w"]/ev*100)
    print(f"    model_pct {b}-{b+5}%:  {d_['w']}/{ev} = {ac}%  (delta vs expected = {ac-b-2})")

# ─── [10] BB market loss breakdown ────────────────────────────────────────────
print("\n[10] BB loss per market (all matches):")
for mkt in ("asian_handicap","over_under","btts"):
    subset = [r for r in results if r["best_bet_market"] == mkt]
    w = sum(1 for r in subset if r["bb_correct"] is True)
    l = sum(1 for r in subset if r["bb_correct"] is False)
    ev = w+l
    ac = round(w/ev*100) if ev else 0
    print(f"    BB={mkt}: {w}/{ev} = {ac}%")

# ─── [11] DISAGREE + LLM-used cases that STILL lost ─────────────────────────
print("\n[11] DISAGREE → LLM used losses (new failure mode?):")
for r in results:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    m = re.search(r"LLM=(\w+)\s+Poi=(\w+)\s*\[(\w+)\].*?final=(\w+)", _r)
    if not m: continue
    llm, poi, tag, fin = m.group(1), m.group(2), m.group(3), m.group(4)
    c = (r["markets"].get("1x2") or {}).get("correct")
    if llm != poi and fin == llm and c is False:
        print(f"    ✗ {r['match'][:40]:40} {r['score']} | LLM={llm} Poi={poi}")

# ─── [12] Missed Draws — would LLM-Draw pick have saved them? ────────────────
print("\n[12] Could LLM-Draw save more matches?")
# LLM said Draw but gate overrode → check pd_ + actual
for r in results:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    m = re.search(r"LLM=(Draw)\s+Poi=(\w+)", _r)
    if not m: continue
    actual = actual_outcome(r)
    pred = (r["markets"].get("1x2") or {}).get("predicted")
    if actual == "Draw" and pred != "Draw":
        fin_m = re.search(r"final=(\w+)", _r)
        fin = fin_m.group(1) if fin_m else "?"
        print(f"    MISSED: {r['match'][:38]:38} {r['score']} | LLM=Draw → final={fin} (actual=Draw)")

print("\n" + "=" * 80)
