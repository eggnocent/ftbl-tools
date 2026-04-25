"""
Sprint 2 — 1X2 root cause investigation.

Baseline (qwen, CLAUDE.md): LLM-primary 1X2 = 60.9% di 1228 matches.
GPT-4o-mini current (Sprint 1 combined 3 runs): 1X2 mean = 56%.

Gap analysis:
  1. Pick distribution (Home/Draw/Away) vs actual outcomes
  2. Per-tag 1X2 accuracy (AGREE vs DISAGREE)
  3. Per-LLM-direction (apakah LLM benar-benar dipakai atau Poisson override?)
  4. Odds-flip frequency
  5. Draw pick performance
  6. Scenario-D (LLM=Draw, Poi=Away) cases
"""
import json, re, sqlite3
from collections import Counter, defaultdict

# Load 3 sprint 1 runs
datasets = []
for i in (1, 2, 3):
    path = f"logs/backtest_tier1_oos_sprint1_run{i}.json"
    try:
        datasets.append((i, json.load(open(path))["results"]))
    except FileNotFoundError:
        pass
# Add the live one
try:
    datasets.append(("live", json.load(open("logs/backtest_tier1_oos.json"))["results"]))
except FileNotFoundError:
    pass

# Combine — use only run1/run2/run3 (3 × 100 = 300 matches, but same IDs)
all_results = []
for i, r in datasets[:3]:
    all_results.extend(r)

print("=" * 78)
print(f"  SPRINT 2 — 1X2 INVESTIGATION  |  total eval: {len(all_results)}")
print("=" * 78)

def tag_of(r):
    for _mk in ("asian_handicap", "1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in ("SCENARIO_D", "DISAGREE", "LLM_OFF", "AGREE"):
            if f"[{t}]" in _r:
                return t
    return "NO_TAG"

def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None

# ─── Q1: Overall 1X2 accuracy + pick distribution ──────────────────────────────
pick_c = Counter()
pick_acc = defaultdict(lambda: {"w": 0, "e": 0})
for r in all_results:
    m = r["markets"].get("1x2") or {}
    pick = m.get("predicted", "?")
    pick_c[pick] += 1
    if m.get("correct") is not None:
        pick_acc[pick]["e"] += 1
        if m["correct"]:
            pick_acc[pick]["w"] += 1

print("\n─── Q1: 1X2 pick distribution + accuracy ───")
total = sum(pick_c.values())
for pick, n in sorted(pick_c.items(), key=lambda x: -x[1]):
    d = pick_acc[pick]
    acc = round(d["w"] / d["e"] * 100) if d["e"] else 0
    pct = round(n / total * 100)
    print(f"  {pick:<8}  n={n:3d} ({pct:2d}%)  correct={d['w']}/{d['e']} = {acc}%")

# Baseline rates (actual outcomes) — apa sebenarnya terjadi
actual_c = Counter()
for r in all_results:
    try:
        hs, as_ = map(int, r["score"].split("-"))
        if hs > as_: actual_c["Home"] += 1
        elif hs < as_: actual_c["Away"] += 1
        else: actual_c["Draw"] += 1
    except Exception:
        pass
print(f"\n  Actual outcome distribution:")
for k in ("Home", "Draw", "Away"):
    n = actual_c[k]
    print(f"    {k:<6}  {n:3d} ({round(n/sum(actual_c.values())*100)}%)")

# ─── Q2: Per-tag 1X2 accuracy ────────────────────────────────────────────────
print("\n─── Q2: 1X2 acc per tag ───")
tag_acc = defaultdict(lambda: {"w": 0, "e": 0})
for r in all_results:
    t = tag_of(r)
    m = r["markets"].get("1x2") or {}
    if m.get("correct") is not None:
        tag_acc[t]["e"] += 1
        if m["correct"]:
            tag_acc[t]["w"] += 1
for t in ("AGREE", "DISAGREE", "SCENARIO_D", "NO_TAG"):
    d = tag_acc.get(t)
    if not d or d["e"] == 0: continue
    ac = round(d["w"] / d["e"] * 100)
    print(f"  {t:<12} {d['w']}/{d['e']} = {ac}%")

# ─── Q3: LLM direction vs Poisson direction — siapa yang dipakai? ────────────
# Dari reasoning, cek LLM pick vs actual 1X2 pick
# turn1_1x2 disimpan ke reasoning? Check
print("\n─── Q3: LLM direction usage di 1X2 ───")
# Cek apakah reasoning mengandung info LLM direction
conn = sqlite3.connect("football.db")
cur = conn.cursor()
mids = list(set(r["match_id"] for r in all_results))
placeholders = ",".join("?" * len(mids))
cur.execute(
    f"SELECT match_id, reasoning FROM predictions WHERE prediction_type='1x2' AND match_id IN ({placeholders})",
    mids
)
reason_db = {mid: reason for mid, reason in cur.fetchall()}

# Parse: "LLM=X Poi=Y [AGREE/DISAGREE] ... final=Z"
llm_poi_final = []
for r in all_results:
    mid = r["match_id"]
    reason = reason_db.get(mid, "")
    if not reason: continue
    m = re.search(r"LLM=(\w+)\s+Poi=(\w+)\s*\[(\w+)\].*?final=(\w+)", reason)
    if m:
        m_1x2 = r["markets"].get("1x2") or {}
        correct = m_1x2.get("correct")
        llm_poi_final.append({
            "mid": mid, "llm": m.group(1), "poi": m.group(2),
            "tag": m.group(3), "final": m.group(4), "correct": correct,
            "score": r["score"], "match": r["match"],
        })

# Distribusi final direction
final_c = Counter(x["final"] for x in llm_poi_final)
print(f"  Final 1X2 pick distribution (n={len(llm_poi_final)}):")
for k, n in sorted(final_c.items(), key=lambda x: -x[1]):
    print(f"    {k:<8} {n:3d} ({round(n/len(llm_poi_final)*100)}%)")

# ── Scenario analysis: kapan LLM direction actually dipakai? ──
# final == llm berarti LLM menang. final == poi berarti Poisson menang.
llm_wins = [x for x in llm_poi_final if x["final"] == x["llm"] and x["llm"] != x["poi"]]
poi_wins = [x for x in llm_poi_final if x["final"] == x["poi"] and x["llm"] != x["poi"]]
both_same = [x for x in llm_poi_final if x["llm"] == x["poi"]]
print(f"\n  DISAGREE cases (LLM ≠ Poi): LLM direction used in {len(llm_wins)}, Poi used in {len(poi_wins)}")
print(f"  AGREE cases (LLM == Poi): {len(both_same)}")

# Accuracy per scenario
def acc_of(lst):
    ev = [x for x in lst if x["correct"] is not None]
    w = sum(1 for x in ev if x["correct"])
    return f"{w}/{len(ev)} = {round(w/len(ev)*100) if ev else 0}%"

print(f"\n  Per-scenario 1X2 accuracy:")
print(f"    AGREE (both):                    {acc_of(both_same)}")
print(f"    DISAGREE → LLM used (LLM-primary):{acc_of(llm_wins)}")
print(f"    DISAGREE → Poi used (override):   {acc_of(poi_wins)}")

# ─── Q4: Odds-flip trigger ───────────────────────────────────────────────────
print("\n─── Q4: Odds-flip trigger frequency ───")
odds_flip_n = 0
odds_flip_correct = 0
odds_flip_eval = 0
for r in all_results:
    reason = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    if "odds-flip" in reason:
        odds_flip_n += 1
        m = r["markets"].get("1x2") or {}
        if m.get("correct") is not None:
            odds_flip_eval += 1
            if m["correct"]: odds_flip_correct += 1
print(f"  Odds-flip triggered: {odds_flip_n}/{len(all_results)}")
if odds_flip_eval:
    print(f"  Odds-flip accuracy: {odds_flip_correct}/{odds_flip_eval} = {round(odds_flip_correct/odds_flip_eval*100)}%")

# ─── Q5: Draw pick performance ───────────────────────────────────────────────
print("\n─── Q5: Draw picks ───")
draws = [r for r in all_results if (r["markets"].get("1x2") or {}).get("predicted") == "Draw"]
draw_ev = [r for r in draws if (r["markets"].get("1x2") or {}).get("correct") is not None]
draw_w = sum(1 for r in draw_ev if (r["markets"].get("1x2") or {}).get("correct") is True)
print(f"  n={len(draws)}, correct={draw_w}/{len(draw_ev)} = {round(draw_w/len(draw_ev)*100) if draw_ev else 0}%")
if draws:
    print("  Draw picks yang correct:")
    for r in draws[:5]:
        m = r["markets"].get("1x2") or {}
        ic = "✓" if m.get("correct") else ("✗" if m.get("correct") is False else "~")
        print(f"    {ic} {r['match'][:45]:45} {r['score']}")

# ─── Q6: Home-only / Away-only baseline check ─────────────────────────────────
print("\n─── Q6: Naive baselines (n={}) ───".format(len(all_results)))
try:
    home_baseline = actual_c["Home"] / sum(actual_c.values())
    away_baseline = actual_c["Away"] / sum(actual_c.values())
    draw_baseline = actual_c["Draw"] / sum(actual_c.values())
    print(f"  Always pick Home:  {round(home_baseline*100)}%")
    print(f"  Always pick Away:  {round(away_baseline*100)}%")
    print(f"  Always pick Draw:  {round(draw_baseline*100)}%")
    print(f"  Our system:        {round(sum(d['w'] for d in pick_acc.values())/sum(d['e'] for d in pick_acc.values())*100)}%")
except Exception as e:
    print(f"  error: {e}")

conn.close()
print("\n" + "=" * 78)
