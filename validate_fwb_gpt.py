"""
Re-baseline Framework B di gpt-4o-mini (produksi) dari korpus tersimpan.

Framework B (LLM-primary 1x2) ditune di qwen3.5:4b: LLM 60.9% > Poi 56.4%,
DISAGREE → LLM menang 156:100. CLAUDE.md warning: belum re-validasi di
gpt-4o-mini (home-bias lebih kuat). Script ini ukur dari prediksi tersimpan
(parse reasoning: LLM pick, Poi pick, Poisson%), per-model.

Klaim yang diuji:
  1. LLM solo vs Poisson solo (siapa primary lebih baik?)
  2. AGREE rate + akurasi (justifikasi boost +0.03)
  3. DISAGREE: LLM-correct vs Poi-correct (inti Framework B — trust LLM saat beda)
  4. Home-bias: saat LLM=Home & Poi=Away, siapa benar (red flag NT)

Run: venv/bin/python -u validate_fwb_gpt.py
"""
import math
import re
from collections import defaultdict

from backend.models.database import SessionLocal, Prediction, Match

_TAG = re.compile(r"LLM=(\w+)\s+Poi=(\w+)\s*\[(\w+)\]")
_HA = re.compile(r"H=([\d.]+)%\s*D=([\d.]+)%\s*A=([\d.]+)%")


def wilson_ci(c, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = c / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / d
    return (max(0, centre - spread), min(1, centre + spread))


def analyze(model_filter: str):
    db = SessionLocal()
    rows = (db.query(Prediction, Match).join(Match, Prediction.match_id == Match.id)
            .filter(Prediction.prediction_type == "1x2",
                    Match.home_score.isnot(None),
                    Prediction.ollama_model == model_filter).all())
    latest = {}
    for p, m in rows:
        latest[m.id] = (p, m)

    n_parsed = 0
    llm = {"c": 0, "n": 0}
    poi = {"c": 0, "n": 0}
    agree = {"c": 0, "n": 0}
    disagree_llm = {"c": 0, "n": 0}
    disagree_poi = {"c": 0, "n": 0}
    homebias = {"llm_c": 0, "poi_c": 0, "n": 0}  # LLM=Home & Poi=Away
    for p, m in latest.values():
        mt = _TAG.search(p.reasoning or "")
        if not mt:
            continue
        lpick, ppick = mt.group(1), mt.group(2)
        if lpick not in ("Home", "Draw", "Away") or ppick not in ("Home", "Draw", "Away"):
            continue
        actual = "Home" if m.home_score > m.away_score else "Draw" if m.home_score == m.away_score else "Away"
        n_parsed += 1
        llm["n"] += 1; llm["c"] += int(lpick == actual)
        poi["n"] += 1; poi["c"] += int(ppick == actual)
        if lpick == ppick:
            agree["n"] += 1; agree["c"] += int(lpick == actual)
        else:
            disagree_llm["n"] += 1; disagree_llm["c"] += int(lpick == actual)
            disagree_poi["n"] += 1; disagree_poi["c"] += int(ppick == actual)
            if lpick == "Home" and ppick == "Away":
                homebias["n"] += 1
                homebias["llm_c"] += int(actual == "Home")
                homebias["poi_c"] += int(actual == "Away")
    return n_parsed, llm, poi, agree, disagree_llm, disagree_poi, homebias


def _line(name, d, key_c="c", key_n="n"):
    n = d[key_n]
    if n == 0:
        print(f"  {name:28s} — n=0")
        return
    c = d[key_c]
    lo, hi = wilson_ci(c, n)
    print(f"  {name:28s} {c:4d}/{n:<4d} = {c/n*100:5.1f}%  [{100*lo:.1f}-{100*hi:.1f}%]")


for model in ("gpt-4o-mini", "gpt-4.1-mini", "qwen3.5:4b", "gpt-5.4-mini", "deepseek-v4-flash"):
    n_parsed, llm, poi, agree, dis_llm, dis_poi, hb = analyze(model)
    print(f"\n{'='*64}\nMODEL: {model}  (n parseable LLM/Poi = {n_parsed})")
    if n_parsed == 0:
        continue
    _line("LLM solo 1x2", llm)
    _line("Poisson solo 1x2", poi)
    _line("AGREE akurasi", agree)
    print(f"  AGREE rate: {agree['n']}/{n_parsed} = {agree['n']/n_parsed*100:.0f}%")
    print("  --- DISAGREE (inti Framework B) ---")
    _line("  LLM benar saat disagree", dis_llm)
    _line("  Poi benar saat disagree", dis_poi)
    print("  --- Home-bias (LLM=Home & Poi=Away) ---")
    if hb["n"]:
        print(f"    n={hb['n']}: LLM(Home) benar {hb['llm_c']}/{hb['n']}={hb['llm_c']/hb['n']*100:.0f}% | "
              f"Poi(Away) benar {hb['poi_c']}/{hb['n']}={hb['poi_c']/hb['n']*100:.0f}%")
    else:
        print("    n=0")
