"""
Tests paket promosi (L5 def, L5 form/disagreement, LLM boost, joint-λ, player modes).
Plain asserts. Run: PYTHONPATH=. venv/bin/python test_promotion.py
Pure-function + integration (DB) invariants. n kecil → invariant check, bukan performa.
"""
import math
import os

from dotenv import load_dotenv
load_dotenv()
import logging
logging.disable(logging.INFO)

_PASS = _FAIL = 0


def check(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1; print(f"  ✅ {name}")
    else:
        _FAIL += 1; print(f"  ❌ {name}  {detail}")


# ── pure: joint-λ fit ──────────────────────────────────────────────────────────
print("\n[joint-λ] fit quality + fallback semantics")
from backend.services.market_service import (
    market_implied_lambdas_joint_fit, _poisson_hda, _poisson_over25)


def _pois(k, l):
    return math.exp(-l) * l ** k / math.factorial(k)


def _over_line(lh, la, L, kmax=12):
    return sum(_pois(i, lh) * _pois(j, la) for i in range(kmax) for j in range(kmax) if i + j > L)


def _home_cover(lh, la, line, kmax=12):
    return sum(_pois(i, lh) * _pois(j, la) for i in range(kmax) for j in range(kmax) if (i - j + line) > 0)


def mk_odds(lh, la, h2h_override=None):
    H, D, A = _poisson_hda(lh, la)
    h2h = h2h_override or {"implied_home": H, "implied_draw": D, "implied_away": A}
    tl = [{"line": L, "implied_over": _over_line(lh, la, L)} for L in (1.5, 2.5, 3.5)]
    sl = [{"line": L, "implied_home": _home_cover(lh, la, L)} for L in (-1.5, -0.5, 0.5)]
    return {"h2h": h2h, "totals_lines": tl, "spreads_lines": sl}

# konsisten → fit OK + recover λ
d_ok = market_implied_lambdas_joint_fit(mk_odds(1.6, 0.8))
check("consistent → dict returned", d_ok is not None)
if d_ok:
    check(f"recover λ_home≈1.6 ({d_ok['lambda_home']})", abs(d_ok["lambda_home"] - 1.6) < 0.35, str(d_ok["lambda_home"]))
    check(f"recover λ_away≈0.8 ({d_ok['lambda_away']})", abs(d_ok["lambda_away"] - 0.8) < 0.35, str(d_ok["lambda_away"]))
    check("has fit_error per market", all(k in d_ok for k in ("fit_error_1x2", "fit_error_totals", "fit_error_spread")))
    check(f"quality OK/WARN ({d_ok['market_fit_quality']})", d_ok["market_fit_quality"] in ("OK", "WARN"))

# inkonsisten (h2h home 0.97 vs totals dari λ=(1.6,0.8)) → fit error NAIK vs konsisten
d_bad = market_implied_lambdas_joint_fit(mk_odds(1.6, 0.8, h2h_override={"implied_home": 0.97, "implied_draw": 0.02, "implied_away": 0.01}))
_ok_err = d_ok["fit_error_1x2"] if d_ok else 0.0
check("inconsistent → fit_error_1x2 NAIK vs consistent",
      d_bad is not None and d_bad["fit_error_1x2"] > _ok_err * 3,
      f"bad={d_bad and d_bad['fit_error_1x2']} ok={_ok_err}")

# missing → None (graceful fallback di caller)
check("missing market_odds → None", market_implied_lambdas_joint_fit({}) is None)
check("no totals/spreads → None", market_implied_lambdas_joint_fit({"h2h": {"implied_home": 0.5, "implied_away": 0.3}}) is None)


# ── pure: L5 defensive multiplier formula ──────────────────────────────────────
print("\n[L5-def] multiplier bounds + direction")
def _def_mult(xga_l5, xga_base, cap=0.03, beta=0.03):
    if not xga_l5 or not xga_base or xga_base <= 0:
        return 1.0
    ratio = max(-1.0, min(1.0, (xga_l5 - xga_base) / max(xga_base, 0.25)))
    return max(1 - cap, min(1 + cap, math.exp(beta * ratio)))

check("null xGA → 1.0", _def_mult(None, 1.0) == 1.0 and _def_mult(1.0, None) == 1.0)
check("cap ±3% upper", _def_mult(99.0, 0.5) <= 1.03 + 1e-9)
check("cap ±3% lower", _def_mult(0.01, 5.0) >= 0.97 - 1e-9)
check("NT cap ±2% upper", _def_mult(99.0, 0.5, cap=0.02) <= 1.02 + 1e-9)
check("def-bad (xGA L5 naik) → mult>1 (opp λ naik)", _def_mult(1.5, 0.8) > 1.0)
check("def-good (xGA L5 turun) → mult<1 (opp λ turun)", _def_mult(0.4, 0.8) < 1.0)


# ── integration (DB) ───────────────────────────────────────────────────────────
print("\n[integration] 22240 (liga, clean) + 15771 (NT anchor)")
from backend.core.config import DEFAULT_MODEL
from backend.models.database import SessionLocal
from backend.services.prediction_service import PredictionService
db = SessionLocal(); ps = PredictionService(db=db, model=DEFAULT_MODEL)

r22 = ps.predict_by_match_id(22240, backtest=True, use_llm_turn1=True, persist=False)
lb = r22["predictions"]["1x2"].get("llm_boost") or {}
l5 = r22["l5_debug"]
check("LLM boost applied when AGREE+clean", (not lb.get("llm_agrees_with_model")) or lb.get("llm_boost_applied") is True,
      str(lb))
check("LLM boost ≤ 0.03 (tak menembus)", abs((lb.get("confidence_after_llm") or 0) - (lb.get("confidence_before_llm") or 0)) <= 0.0301)
check("l5_def used_in_lambda flag present", "l5_def_used_in_lambda" in l5)
check("l5 def multipliers in [0.97,1.03]", 0.97 - 1e-6 <= l5["l5_def_multiplier_home"] <= 1.03 + 1e-6)
check("adjusted form scores present", l5["l5_adjusted_form_score_home"] is not None)
check("wdl NOT used in lambda", l5["l5_used_in_lambda"]["wdl_result"]["used"] is False)
# form disagreement: pick tidak berubah (hanya haircut) — cek conf turun ≤ haircut bila flag
if l5["form_disagreement_flag"]:
    check("form disagreement haircut ≤ 0.02", l5["form_disagreement_haircut"] <= 0.02 + 1e-9)

r15 = ps.predict_by_match_id(15771, backtest=True, use_llm_turn1=False, persist=False)
mlj = r15["poisson_probs"].get("market_lambda_joint") or {}
lb15 = r15["predictions"]["1x2"].get("llm_boost") or {}
check("joint-λ meta present (NT)", "market_fit_quality" in mlj, str(mlj))
check("joint-λ has fallback flag", "fallback_used" in mlj)
check("joint-λ fit_error per market", all(k in mlj for k in ("fit_error_1x2", "fit_error_totals", "fit_error_spread")))
check("LLM boost blocked when guard fired", (not r15["poisson_probs"].get("nt_market_anchored")) or lb15.get("llm_boost_applied") is False)

# NT def cap ±2%
l5n = r15["l5_debug"]
check("NT l5 def mult in [0.98,1.02]", 0.98 - 1e-6 <= l5n["l5_def_multiplier_home"] <= 1.02 + 1e-6)

print(f"\n{'='*50}\nHASIL: {_PASS} PASS / {_FAIL} FAIL")
raise SystemExit(1 if _FAIL else 0)
