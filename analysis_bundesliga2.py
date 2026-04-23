"""
Deep-dive 2. Bundesliga: in-sample 67% vs OOS 56% — investigate drop.

Angles:
  1. Volume + Wilson CI overlap check
  2. Per-market BB breakdown (AH vs O/U) in 2.Bundesliga subset
  3. Tag distribution (AGREE/DISAGREE) per dataset
  4. FLIP frequency + FLIP accuracy
  5. Losing matches — cari pattern (specific clubs, line depth, edge range)
  6. Home/away skew analysis
"""
import json
import re
from collections import Counter, defaultdict
from math import sqrt

ISAMP = json.load(open("logs/backtest_tier1_v4.json"))["results"]
OOS   = json.load(open("logs/backtest_tier1_oos.json"))["results"]

TAGS = ("SCENARIO_D", "DISAGREE", "LLM_OFF", "AGREE")


def tag_of(r):
    for _mk in ("asian_handicap", "1x2"):
        _r = (r["markets"].get(_mk) or {}).get("reasoning") or ""
        for t in TAGS:
            if f"[{t}]" in _r:
                return t
    return "NO_TAG"


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    band = (z * sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return (max(0, center - band), min(1, center + band))


def parse_edge(s):
    m = re.search(r"edge=([+\-]?[\d.]+)%", s or "")
    return float(m.group(1)) if m else None


def filt_2b(rows):
    return [r for r in rows if r["league"] == "2. Bundesliga"]


IS = filt_2b(ISAMP)
OO = filt_2b(OOS)

print("=" * 78)
print("  2. BUNDESLIGA DEEP-DIVE")
print("=" * 78)

# ─── Q1: Volume + Wilson CI ───────────────────────────────────────────────────
print("\n─── Q1: Overall BB accuracy + CI ───")
for label, rows in [("In-sample (v4)", IS), ("OOS (fresh)", OO)]:
    w = sum(1 for r in rows if r["bb_correct"] is True)
    l = sum(1 for r in rows if r["bb_correct"] is False)
    p = sum(1 for r in rows if r["bb_correct"] is None)
    ev = w + l
    acc = w / ev if ev else 0
    lo, hi = wilson(w, ev)
    print(f"  {label:<18} n={len(rows):2d} eval={ev:2d} BB={w}/{ev}={round(acc*100)}%  CI95=[{round(lo*100)}%-{round(hi*100)}%]  ({p} push)")

# Statistical test: two-proportion z-test (pooled)
def two_prop_z(w1, n1, w2, n2):
    if n1 == 0 or n2 == 0:
        return None
    p1, p2 = w1 / n1, w2 / n2
    p_pool = (w1 + w2) / (n1 + n2)
    se = sqrt(p_pool * (1 - p_pool) * (1 / n1 + 1 / n2))
    if se == 0:
        return None
    z = (p1 - p2) / se
    return z

w_is = sum(1 for r in IS if r["bb_correct"] is True)
ev_is = sum(1 for r in IS if r["bb_correct"] is not None)
w_oo = sum(1 for r in OO if r["bb_correct"] is True)
ev_oo = sum(1 for r in OO if r["bb_correct"] is not None)
z = two_prop_z(w_is, ev_is, w_oo, ev_oo)
print(f"  Two-prop z-test: z={z:+.2f}  → ", end="")
if z is None or abs(z) < 1.96:
    print("NOT statistically significant at 95% — drop konsisten dengan noise random")
else:
    print("STATISTICALLY SIGNIFICANT — real effect (p<0.05)")

# ─── Q2: Per-market BB breakdown ───────────────────────────────────────────
print("\n─── Q2: BB per market ───")
for label, rows in [("In-sample", IS), ("OOS", OO)]:
    per_mkt = defaultdict(lambda: {"w": 0, "l": 0, "p": 0})
    for r in rows:
        mkt = r["best_bet_market"] or "None"
        if r["bb_correct"] is True:   per_mkt[mkt]["w"] += 1
        elif r["bb_correct"] is False: per_mkt[mkt]["l"] += 1
        else:                          per_mkt[mkt]["p"] += 1
    print(f"  {label}:")
    for mkt, d in sorted(per_mkt.items(), key=lambda x: -(x[1]["w"] + x[1]["l"])):
        ev = d["w"] + d["l"]
        ac = round(d["w"] / ev * 100) if ev else 0
        print(f"    {mkt:<18} {d['w']:2d}/{ev:<2d} = {ac:3d}%  ({d['p']} push)")

# ─── Q3: Tag distribution ────────────────────────────────────────────────
print("\n─── Q3: Tag distribution ───")
for label, rows in [("In-sample", IS), ("OOS", OO)]:
    tag_c = Counter(tag_of(r) for r in rows)
    tag_perf = defaultdict(lambda: {"w": 0, "e": 0})
    for r in rows:
        t = tag_of(r)
        if r["bb_correct"] is True:   tag_perf[t]["w"] += 1; tag_perf[t]["e"] += 1
        elif r["bb_correct"] is False: tag_perf[t]["e"] += 1
    print(f"  {label}:")
    for t in ("AGREE", "DISAGREE"):
        n = tag_c.get(t, 0)
        p = tag_perf.get(t, {"w": 0, "e": 0})
        ac = round(p["w"] / p["e"] * 100) if p["e"] else 0
        print(f"    {t:<10} n={n:2d} ({round(n/len(rows)*100)}%)  BB acc={p['w']}/{p['e']}={ac}%")

# ─── Q4: FLIP frequency + accuracy ───────────────────────────────────────
print("\n─── Q4: FLIP frequency + accuracy ───")
for label, rows in [("In-sample", IS), ("OOS", OO)]:
    flip_n, flip_ah_w, flip_ah_e, flip_as_bb, flip_bb_w = 0, 0, 0, 0, 0
    for r in rows:
        ah = r["markets"].get("asian_handicap") or {}
        if "FwB-FLIP" in (ah.get("reasoning") or ""):
            flip_n += 1
            if ah.get("correct") is not None:
                flip_ah_e += 1
                if ah["correct"]: flip_ah_w += 1
            if r["best_bet_market"] == "asian_handicap":
                flip_as_bb += 1
                if r["bb_correct"]: flip_bb_w += 1
    print(f"  {label}: FLIP n={flip_n}  AH acc={flip_ah_w}/{flip_ah_e}={round(flip_ah_w/flip_ah_e*100) if flip_ah_e else 0}%  BB={flip_bb_w}/{flip_as_bb}")

# ─── Q5: Losing matches — pattern hunt ───────────────────────────────────
print("\n─── Q5: Losing BB matches (OOS) ───")
losers = [r for r in OO if r["bb_correct"] is False]
print(f"  {len(losers)} BB loss dari {sum(1 for r in OO if r['bb_correct'] is not None)} eval:")
for r in losers:
    mkt = r["best_bet_market"]
    md = r["markets"].get(mkt) or {}
    tag = tag_of(r)
    pred = md.get("predicted", "?")
    conf = md.get("confidence", 0)
    edge = parse_edge(md.get("reasoning"))
    edge_s = f"{edge:+.1f}%" if edge is not None else "n/a"
    print(f"    ✗ {r['match'][:40]:40} {r['score']} | {mkt}:{pred:<16} conf={conf:.2f} edge={edge_s} {tag}")

# ─── Q6: Home/Away skew in BB ────────────────────────────────────────────
print("\n─── Q6: BB picks home vs away ───")
for label, rows in [("In-sample", IS), ("OOS", OO)]:
    home_w, home_l, away_w, away_l, neu = 0, 0, 0, 0, 0
    for r in rows:
        mkt = r["best_bet_market"]
        if mkt not in ("asian_handicap", "1x2", "eu_handicap"):
            neu += 1
            continue
        md = r["markets"].get(mkt) or {}
        side = (md.get("side") or md.get("predicted") or "")
        if "Home" in str(side):
            if r["bb_correct"] is True:   home_w += 1
            elif r["bb_correct"] is False: home_l += 1
        elif "Away" in str(side):
            if r["bb_correct"] is True:   away_w += 1
            elif r["bb_correct"] is False: away_l += 1
    print(f"  {label}: Home-side BB={home_w}/{home_w+home_l}  Away-side BB={away_w}/{away_w+away_l}  (neutral/O-U {neu})")

# ─── Q7: Edge distribution AH BB ──────────────────────────────────────────
print("\n─── Q7: AH BB edge distribution ───")
for label, rows in [("In-sample", IS), ("OOS", OO)]:
    buckets = defaultdict(lambda: {"w": 0, "l": 0})
    for r in rows:
        if r["best_bet_market"] != "asian_handicap":
            continue
        ah = r["markets"].get("asian_handicap") or {}
        e = parse_edge(ah.get("reasoning"))
        if e is None:
            continue
        if   e < 3:     key = "<3%"
        elif e < 5:     key = "3-5%"
        elif e < 8:     key = "5-8%"
        elif e < 12:    key = "8-12%"
        else:           key = "≥12%"
        if r["bb_correct"] is True:   buckets[key]["w"] += 1
        elif r["bb_correct"] is False: buckets[key]["l"] += 1
    print(f"  {label}:")
    for k in ("<3%", "3-5%", "5-8%", "8-12%", "≥12%"):
        d = buckets.get(k)
        if not d:
            continue
        ev = d["w"] + d["l"]
        ac = round(d["w"] / ev * 100) if ev else 0
        print(f"    edge {k:<7}  {d['w']}/{ev} = {ac}%")

print("\n" + "=" * 78)
