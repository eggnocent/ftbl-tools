"""
Phase 1 — Deep-dive analysis dataset 100 match (logs/backtest_tier1.json).

Jawab 4 pertanyaan:
  1. Di DISAGREE matches, apakah margin (Poisson) direction benar atau salah?
  2. 1X2 collapse — apakah karena odds-flip atau LLM-primary salah arah?
  3. Gate mana yang paling sering block BB (BB-None attribution)?
  4. Per-league × per-tag behavior.
"""
import json
import re
from collections import Counter, defaultdict

d = json.load(open("logs/backtest_tier1.json"))
results = d["results"]
N = len(results)

TAGS = ("SCENARIO_D", "DISAGREE", "LLM_OFF", "AGREE")


def tag_of(r):
    for _mk in ("asian_handicap", "1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in TAGS:
            if f"[{t}]" in _r or f"{t}:" in _r or f"{t} " in _r:
                return t
    return "NO_TAG"


def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None


def parse_margin(s):
    m = re.search(r"margin=([+\-]?[\d.]+)", s or "")
    return float(m.group(1)) if m else None


print("=" * 78)
print(f"  PHASE 1 ANALYSIS — {N} matches")
print("=" * 78)

# ─── Q1: DISAGREE — siapa benar (margin/Poisson vs LLM)? ──────────────────────
# Untuk AH DISAGREE: pick final = margin direction (LLM override kecuali Scenario-D-like).
# AH correct field = apakah pick tersebut benar? Kalau DISAGREE & AH correct = margin menang.
# Kalau DISAGREE & AH salah = LLM direction mungkin benar → bisa cek dengan flip check.

print("\n─── Q1: AH DISAGREE — siapakah yang benar? ───")
disagree_ah = []
for r in results:
    if tag_of(r) != "DISAGREE":
        continue
    ah = r["markets"].get("asian_handicap") or {}
    if ah.get("correct") is None:
        continue
    disagree_ah.append({
        "match": r["match"],
        "score": r["score"],
        "ah_pick": ah.get("predicted", "?"),
        "ah_correct": ah["correct"],
        "edge": parse_edge(ah.get("reasoning")),
    })

w = sum(1 for x in disagree_ah if x["ah_correct"])
l = sum(1 for x in disagree_ah if not x["ah_correct"])
print(f"  AH DISAGREE sample: {len(disagree_ah)} matches (evaluable)")
print(f"    Margin (Poisson) direction correct: {w}/{w+l} = {round(w/(w+l)*100) if w+l else 0}%")
print(f"    → Implikasi: ", end="")
if w + l:
    if w / (w + l) >= 0.55:
        print("Margin menang → DISAGREE penalty justified, tapi threshold mungkin terlalu ketat")
    elif w / (w + l) <= 0.45:
        print("LLM menang → DISAGREE penalty SALAH arah, LLM direction lebih baik")
    else:
        print("Random — tag tidak informatif → skip penalty, jangan carve-out pun")

# Edge bucket breakdown untuk DISAGREE
print("\n  AH DISAGREE per edge bucket:")
buckets = [("<3%", 0, 3), ("3-5%", 3, 5), ("5-8%", 5, 8), ("8-12%", 8, 12), ("≥12%", 12, 99)]
for label, lo, hi in buckets:
    sub = [x for x in disagree_ah if x["edge"] is not None and lo <= x["edge"] < hi]
    if not sub:
        continue
    sw = sum(1 for x in sub if x["ah_correct"])
    print(f"    edge {label:<8}  margin acc {sw}/{len(sub)} = {round(sw/len(sub)*100)}%")

# ─── Q2: 1X2 collapse — root cause ──────────────────────────────────────────
print("\n─── Q2: 1X2 collapse 60.9%→52% — root cause? ───")
# Cek odds-flip frequency
odds_flip_n = 0
for r in results:
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    if "odds-flip" in _r:
        odds_flip_n += 1
print(f"  1X2 odds-flip trigger: {odds_flip_n}/{N} matches ({round(odds_flip_n/N*100)}%)")

# Per-tag × odds-flip × correct
print(f"\n  1X2 acc breakdown (tag × odds-flip):")
breakdown = defaultdict(lambda: {"w": 0, "e": 0})
for r in results:
    t = tag_of(r)
    _r = (r["markets"].get("1x2") or {}).get("reasoning") or ""
    flipped = "odds-flip" in _r
    md = r["markets"].get("1x2") or {}
    if md.get("correct") is None:
        continue
    key = (t, flipped)
    breakdown[key]["e"] += 1
    if md["correct"]:
        breakdown[key]["w"] += 1
for (t, flipped), d in sorted(breakdown.items()):
    flip_lbl = "odds-FLIP" if flipped else "no-flip  "
    acc = round(d["w"] / d["e"] * 100) if d["e"] else 0
    print(f"    {t:<12} {flip_lbl}  {d['w']:3d}/{d['e']:3d} = {acc}%")

# ─── Q3: BB-None gate attribution ───────────────────────────────────────────
print("\n─── Q3: BB-None — gate mana yang block? ───")
bb_none = [r for r in results if r["best_bet_market"] is None]
print(f"  Total BB-None: {len(bb_none)}/{N}")

gate_patterns = {
    "AH_excluded_no_margin": r"margin.+edge.+<.+below",
    "AH_carve_fail":         r"MED/LOW tier collapsed",
    "OU_edge_floor":         r"edge.+<.+floor",
    "cover_form_gate":       r"cover.?form|cover rate",
    "MinConv_gate":          r"MinConv|conv=weak|conv < ",
    "DISAGREE_penalty":      r"DISAGREE penalty",
    "EU_blocked":            r"EU.+blocked|EU.+rejected",
}
gate_counts = Counter()
for r in bb_none:
    combined = ""
    for mkt in ("asian_handicap", "over_under", "btts", "1x2", "eu_handicap"):
        combined += " | " + ((r["markets"].get(mkt) or {}).get("reasoning") or "")
    for gname, pat in gate_patterns.items():
        if re.search(pat, combined, re.IGNORECASE):
            gate_counts[gname] += 1
# Count BB-None yg actually masuk evaluable (w+l>0) — indicating something WAS picked
for gname, cnt in gate_counts.most_common():
    pct = round(cnt / len(bb_none) * 100) if bb_none else 0
    print(f"    {gname:<25}  {cnt:3d}/{len(bb_none)} ({pct}%)")

# AH edge distribution di BB-None: apa edge sebenarnya?
print("\n  AH edge distribution di BB-None (alasan utama excluded):")
ah_edges_none = []
for r in bb_none:
    ah_r = (r["markets"].get("asian_handicap") or {}).get("reasoning") or ""
    e = parse_edge(ah_r)
    if e is not None:
        ah_edges_none.append(e)
for label, lo, hi in [("<2%", -99, 2), ("2-3.5%", 2, 3.5), ("3.5-5%", 3.5, 5), ("5-8%", 5, 8), ("≥8%", 8, 99)]:
    n = sum(1 for x in ah_edges_none if lo <= x < hi)
    if n:
        print(f"    edge {label:<10}  n={n}")

# ─── Q4: Per-league × per-tag ──────────────────────────────────────────────
print("\n─── Q4: Per-league × per-tag ───")
per_lg_tag: dict[tuple[str, str], dict] = defaultdict(lambda: {"w": 0, "l": 0, "p": 0, "n": 0})
for r in results:
    key = (r["league"], tag_of(r))
    per_lg_tag[key]["n"] += 1
    if r["bb_correct"] is True:   per_lg_tag[key]["w"] += 1
    elif r["bb_correct"] is False: per_lg_tag[key]["l"] += 1
    else:                          per_lg_tag[key]["p"] += 1

print(f"  {'League':<18} {'Tag':<10} {'n':>3} {'BB W/L':>8} {'Acc':>5} {'Push':>5}")
print(f"  {'-'*56}")
for lg in ("Premier League", "Championship", "La Liga", "Bundesliga", "2. Bundesliga"):
    for tag in ("AGREE", "DISAGREE"):
        d = per_lg_tag.get((lg, tag))
        if not d or d["n"] == 0:
            continue
        ev = d["w"] + d["l"]
        acc = round(d["w"] / ev * 100) if ev else 0
        print(f"  {lg:<18} {tag:<10} {d['n']:3d} {d['w']}/{ev:<6} {acc:3d}% {d['p']:>5d}")

print("\n" + "=" * 78)
