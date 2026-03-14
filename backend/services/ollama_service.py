import math
import time
import ollama
import json
import logging
import os
import re
from datetime import datetime

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3:8b"

# Jika OLLAMA_HOST diset di .env, pakai itu (misal: http://10.0.2.2:11434 untuk Windows host GPU)
_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
_ollama_client = ollama.Client(host=_OLLAMA_HOST)
logger.info(f"Ollama client target: {_OLLAMA_HOST}")


class OllamaReActError(Exception):
    """Raised when ReAct pipeline fails — triggers single-shot fallback."""
    pass


# ─── System Prompts ───────────────────────────────────────────────────────────

SYSTEM_PROMPT_REACT = """You are an expert football analyst.

TURN 1 TASK: Qualitative narrative analysis + direction picks ONLY.
- DO NOT mention probability percentages, Poisson, NB, Dixon-Coles, or any model output
- Analyze: form momentum, attack/defense strength, venue advantage, player impact, H2H patterns, tactical matchup
- Use specific numbers from the data: xG values, form strings, goal counts, standings, player stats
- Be decisive — give clear verdicts backed by data
- Length: 400-600 words, structured with sections

Final lines MUST be exactly (3 lines, no other text after):
Overall assessment: [Home advantage / Close match / Away likely]
1X2 pick: [Home / Draw / Away]
AH side: [Home / Away]"""

SYSTEM_PROMPT = """You are an expert football analytics specialist.

Ensemble probabilities (NegBinomial+DixonColes or Poisson+DixonColes) have been pre-calculated by Python — use as mathematical anchor, do not override without strong reason.

CONFIDENCE CALIBRATION (MANDATORY):
- Model prob ≥ 70% → confidence 0.73-0.78
- Model prob 60-70% → confidence 0.67-0.72
- Model prob 50-60% → confidence 0.60-0.66
- Model prob < 50% → confidence 0.50-0.59
- Maximum: 0.80

LINE SELECTION:
- over_under: pick from O/U Std or AsianTtl the line with model% furthest from 50%
- asian_handicap: DIRECTION RULE — FAVORITE team (higher 1X2 prob, home OR away) always gets NEGATIVE line. UNDERDOG always gets POSITIVE line. e.g. away team is favorite → side=Away line=-0.75. Positive line for the favorite = treating them as underdog = wrong, near-zero edge. MINIMUM PCT GATE: only select line deeper than ±0.25 if model% ≥ 45%.
- eu_handicap: same direction rule — favorite gets negative line, underdog gets positive line, regardless of home/away. MINIMUM PCT GATE: only select -1 line if P(win by 2+) ≥ 35%; only select -2 if P(win by 3+) ≥ 20%. Default to 0 line if thresholds not met.
- If market odds exist: prioritize edge ≥ 7% vs implied probability

CONFLICT RESOLUTION: If qualitative factors conflict with model probabilities, state which you weight more and why.

Output ONLY valid JSON — no markdown, no preamble."""


# ─── Poisson Distribution ─────────────────────────────────────────────────────

def _poisson_prob(k: int, lam: float) -> float:
    """P(X=k) untuk distribusi Poisson dengan mean lam."""
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


# ─── Negative Binomial Distribution ──────────────────────────────────────────

def _nb_prob(k: int, r: float, p: float) -> float:
    """Negative Binomial PMF menggunakan log-gamma untuk numerical stability."""
    if k < 0 or r <= 0 or not (0 < p < 1):
        return 0.0
    log_pmf = (
        math.lgamma(k + r) - math.lgamma(k + 1) - math.lgamma(r)
        + r * math.log(p) + k * math.log(1 - p)
    )
    return math.exp(log_pmf)


def _nb_params(mean: float, variance: float) -> tuple | None:
    """
    Hitung r, p dari mean dan variance.
    Return None jika variance <= mean (distribusi tidak overdispersed → pakai Poisson).
    """
    if variance is None or variance <= mean or mean <= 0:
        return None
    r = mean ** 2 / (variance - mean)  # dispersion parameter
    p = r / (r + mean)                 # success probability
    return r, p


def _apply_l5_momentum(base_lam: float, xg_l5, xg_pm, cap: float = 0.20) -> float:
    """Blend season lambda 70% + L5-adjusted 30% untuk capture recent momentum."""
    if not xg_l5 or not xg_pm or xg_pm <= 0:
        return base_lam
    mom = max(-cap, min(cap, (xg_l5 - xg_pm) / xg_pm))
    l5_lam = base_lam * (1 + mom)
    return round(0.7 * base_lam + 0.3 * l5_lam, 3)


# ─── Dixon-Coles Correction ───────────────────────────────────────────────────

def _dixon_coles_tau(h: int, a: int, lam_h: float, lam_a: float, rho: float = 0.08) -> float:
    """
    Koreksi Dixon-Coles untuk low-scoring results (0-0, 1-0, 0-1, 1-1).
    rho=0.08 adalah nilai empiris standard untuk liga top Eropa.
    """
    if h == 0 and a == 0:
        return 1 - lam_h * lam_a * rho
    elif h == 1 and a == 0:
        return 1 + lam_a * rho
    elif h == 0 and a == 1:
        return 1 + lam_h * rho
    elif h == 1 and a == 1:
        return 1 - rho
    return 1.0


def _compute_poisson_markets(lam_home: float, lam_away: float, max_goals: int = 7) -> dict:
    """
    Pre-compute score matrix dan semua market probabilities menggunakan Poisson Distribution.
    lam_home, lam_away = expected goals per match (prioritaskan L5, fallback season avg).
    Returns dict dengan probabilitas per market siap untuk disisipkan ke prompt.
    """
    # Build 7×7 score probability matrix
    matrix = {}
    for h in range(max_goals):
        for a in range(max_goals):
            matrix[(h, a)] = _poisson_prob(h, lam_home) * _poisson_prob(a, lam_away)

    # 1X2
    p_home = sum(v for (h, a), v in matrix.items() if h > a)
    p_draw  = sum(v for (h, a), v in matrix.items() if h == a)
    p_away  = sum(v for (h, a), v in matrix.items() if h < a)

    # BTTS
    p_btts = sum(v for (h, a), v in matrix.items() if h >= 1 and a >= 1)

    # Top 8 most likely scores
    sorted_scores = sorted(matrix.items(), key=lambda x: x[1], reverse=True)
    top8 = [
        {"score": f"{h}-{a}", "prob_pct": round(p * 100, 2)}
        for (h, a), p in sorted_scores[:8]
    ]

    # ── O/U Standard table (Over % untuk setiap line) ──
    ou_table = {}
    for line in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]:
        p_over = sum(v for (h, a), v in matrix.items() if h + a > line)
        ou_table[str(line)] = round(p_over * 100, 1)

    # ── Asian Total quarter lines (effective Over %) ──
    at_table = {}
    for line in [0.75, 1.25, 1.75, 2.25, 2.75, 3.25, 3.75, 4.25]:
        lo, hi = line - 0.25, line + 0.25
        p_lo = sum(v for (h, a), v in matrix.items() if h + a > lo)
        p_hi = sum(v for (h, a), v in matrix.items() if h + a > hi)
        at_table[str(line)] = round((p_lo + p_hi) / 2 * 100, 1)

    # ── EU Handicap: P(Home win setelah handicap, 3-way) ──
    # line = handicap home (negatif = home beri voor, positif = home dapat voor)
    eu_table = {}
    for line in [-2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]:
        p = sum(v for (h, a), v in matrix.items() if h + line > a)
        eu_table[f"{line:+.1f}"] = round(p * 100, 1)

    # ── Asian Handicap quarter lines: P(Home eff win %) ──
    # Quarter ball = split antara (line-0.25) dan (line+0.25)
    ah_table = {}
    for line in [-1.75, -1.25, -0.75, -0.25, 0.25, 0.75, 1.25, 1.75]:
        lo, hi = line - 0.25, line + 0.25
        # Efektif: hitung P(win) + 0.5*P(push) untuk tiap half, rata-ratakan
        def _eff(l):
            p_win  = sum(v for (h, a), v in matrix.items() if h + l > a)
            if abs(l - round(l)) < 1e-9:  # whole number → push possible
                p_push = sum(v for (h, a), v in matrix.items() if abs(h + l - a) < 1e-9)
                return p_win + p_push * 0.5
            return p_win
        ah_table[f"{line:+.2f}"] = round((_eff(lo) + _eff(hi)) / 2 * 100, 1)

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
        "p1x2": {
            "home": round(p_home * 100, 1),
            "draw": round(p_draw * 100, 1),
            "away": round(p_away * 100, 1),
        },
        "p_btts": {
            "yes": round(p_btts * 100, 1),
            "no":  round((1 - p_btts) * 100, 1),
        },
        "ou_table":  ou_table,
        "at_table":  at_table,
        "eu_table":  eu_table,
        "ah_table":  ah_table,
        "top_scores": top8,
    }


def _compute_ensemble_markets(
    lam_home: float,
    lam_away: float,
    var_home: float | None = None,
    var_away: float | None = None,
    max_goals: int = 7,
    is_cup: bool = False,
) -> dict:
    """
    Ensemble NegBinomial + Dixon-Coles (fallback ke Poisson+Dixon-Coles jika variance tidak ada).

    Weights:
    - League: 65% NB + 35% Poisson jika variance tersedia, 100% Poisson jika tidak.
    - Cup:    45% NB + 55% Poisson — variance dari liga domestik kurang relevan untuk knockout.
    Dixon-Coles correction diterapkan setelah ensemble untuk adjust low-scoring cells.
    """
    # 1. Build Poisson matrix
    poisson_matrix = {}
    for h in range(max_goals):
        for a in range(max_goals):
            poisson_matrix[(h, a)] = _poisson_prob(h, lam_home) * _poisson_prob(a, lam_away)

    # 2. Build NB matrix (atau fallback ke Poisson jika variance tidak cukup)
    nb_params_home = _nb_params(lam_home, var_home) if var_home else None
    nb_params_away = _nb_params(lam_away, var_away) if var_away else None

    use_nb = nb_params_home is not None and nb_params_away is not None
    if use_nb:
        r_h, p_h = nb_params_home
        r_a, p_a = nb_params_away
        nb_matrix = {}
        for h in range(max_goals):
            for a in range(max_goals):
                nb_matrix[(h, a)] = _nb_prob(h, r_h, p_h) * _nb_prob(a, r_a, p_a)
        model_used = "NegBinomial+DixonColes"
    else:
        nb_matrix = poisson_matrix
        model_used = "Poisson+DixonColes"

    # 3. Ensemble matrix
    # [F] Cup: variance dari liga domestik kurang reliable untuk format knockout → turunkan NB weight
    _nb_weight = (0.45 if is_cup else 0.65) if use_nb else 1.0
    w_nb = _nb_weight
    w_po = 1.0 - w_nb
    ensemble = {}
    for key in poisson_matrix:
        ensemble[key] = w_po * poisson_matrix[key] + w_nb * nb_matrix[key]

    # 4. Apply Dixon-Coles correction ke low-scoring cells
    # [5] Cup: rho lebih tinggi — skor rendah (0-0, 1-0, 0-1, 1-1) lebih sering di knockout
    _dc_rho = 0.14 if is_cup else 0.08
    for (h, a) in list(ensemble.keys()):
        ensemble[(h, a)] *= _dixon_coles_tau(h, a, lam_home, lam_away, rho=_dc_rho)

    # [3] Cup: draw probability boost — disabled, terlalu agresif di sample test → regress 1x2/AH/EU
    # Data: draw boost 1.12 membalik Panathinaikos Home→Draw dan AH/EU ikut salah (4/5→2/5)
    # Simpan untuk referensi jika sample lebih besar menunjukkan manfaat:
    # if is_cup:
    #     _DRAW_BOOST = 1.06  # boost kecil saja jika ingin diaktifkan kembali
    #     for (h, a) in list(ensemble.keys()):
    #         if h == a:
    #             ensemble[(h, a)] *= _DRAW_BOOST

    # 5. Normalize agar sum = 1.0
    total = sum(ensemble.values())
    if total > 0:
        matrix = {k: v / total for k, v in ensemble.items()}
    else:
        matrix = ensemble

    # ── Compute markets dari corrected matrix ──

    p_home = sum(v for (h, a), v in matrix.items() if h > a)
    p_draw  = sum(v for (h, a), v in matrix.items() if h == a)
    p_away  = sum(v for (h, a), v in matrix.items() if h < a)
    p_btts  = sum(v for (h, a), v in matrix.items() if h >= 1 and a >= 1)
    # Dampen BTTS when lambda gap is large: dominant team more likely to keep clean sheet
    _lambda_gap = abs(lam_home - lam_away)
    if _lambda_gap > 2.0:
        _excess = _lambda_gap - 2.0
        _damp = max(0.75, 1.0 - (_excess / 0.5) * 0.05)
        p_btts = p_btts * _damp

    sorted_scores = sorted(matrix.items(), key=lambda x: x[1], reverse=True)
    top8 = [
        {"score": f"{h}-{a}", "prob_pct": round(p * 100, 2)}
        for (h, a), p in sorted_scores[:8]
    ]

    ou_table = {}
    for line in [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0, 5.5]:
        p_over = sum(v for (h, a), v in matrix.items() if h + a > line)
        ou_table[str(line)] = round(p_over * 100, 1)

    at_table = {}
    for line in [0.75, 1.25, 1.75, 2.25, 2.75, 3.25, 3.75, 4.25]:
        lo, hi = line - 0.25, line + 0.25
        p_lo = sum(v for (h, a), v in matrix.items() if h + a > lo)
        p_hi = sum(v for (h, a), v in matrix.items() if h + a > hi)
        at_table[str(line)] = round((p_lo + p_hi) / 2 * 100, 1)

    eu_table = {}
    for line in [-2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]:
        p = sum(v for (h, a), v in matrix.items() if h + line > a)
        eu_table[f"{line:+.1f}"] = round(p * 100, 1)

    ah_table = {}
    for line in [-1.75, -1.25, -0.75, -0.25, 0.25, 0.75, 1.25, 1.75]:
        lo, hi = line - 0.25, line + 0.25

        def _eff(l, m=matrix):
            p_win = sum(v for (h, a), v in m.items() if h + l > a)
            if abs(l - round(l)) < 1e-9:
                p_push = sum(v for (h, a), v in m.items() if abs(h + l - a) < 1e-9)
                return p_win + p_push * 0.5
            return p_win

        ah_table[f"{line:+.2f}"] = round((_eff(lo) + _eff(hi)) / 2 * 100, 1)

    return {
        "lambda_home": round(lam_home, 2),
        "lambda_away": round(lam_away, 2),
        "model_used":  model_used,
        "var_home":    var_home,
        "var_away":    var_away,
        "p1x2": {
            "home": round(p_home * 100, 1),
            "draw": round(p_draw * 100, 1),
            "away": round(p_away * 100, 1),
        },
        "p_btts": {
            "yes": round(p_btts * 100, 1),
            "no":  round((1 - p_btts) * 100, 1),
        },
        "ou_table":   ou_table,
        "at_table":   at_table,
        "eu_table":   eu_table,
        "ah_table":   ah_table,
        "top_scores": top8,
    }


# ─── ReAct Prompt Builders ────────────────────────────────────────────────────

def _format_cup_context(cup_context: dict | None, home_team: str, away_team: str) -> str:
    """Format cup/knockout context section untuk di-inject ke Turn 1 prompt."""
    if not cup_context:
        return ""
    ct = cup_context.get("competition_type", "")
    fl = cup_context.get("first_leg")
    agg = cup_context.get("aggregate")

    lines = ["\n── CUP/KNOCKOUT CONTEXT (READ FIRST) ──"]
    if ct == "uefa":
        lines.append("⚠️ UEFA KNOCKOUT MATCH — Stats already dampened for defensive cup mentality.")
        lines.append("   • Home advantage is REDUCED vs league — teams focus on aggregate, not dominating at home.")
        lines.append("   • Goals tend to be LOWER than domestic league averages — avoid high Over lines.")
        lines.append("   • 0-0, 1-0, 1-1 are the most common knockout scorelines.")
    else:
        lines.append("⚠️ DOMESTIC CUP — Squad rotation likely. Stats may overestimate quality.")
        lines.append("   • Lower scoring than league matches on average.")

    if fl:
        lines.append(f"\nFIRST LEG ({fl.get('date','')}): {fl['home_team']} {fl['home_score']}-{fl['away_score']} {fl['away_team']}")
        if agg:
            h1, a1 = agg["home_agg_leg1"], agg["away_agg_leg1"]
            leader = agg["leader"]
            lines.append(f"AGGREGATE after leg 1 — {home_team}: {h1} | {away_team}: {a1}")
            if leader == "home":
                lines.append(f"→ {home_team} LEADS aggregate. Likely to defend and absorb — expect conservative play from {home_team}.")
                lines.append(f"→ {away_team} MUST score — will push forward, leaving space for counters.")
                lines.append(f"→ BTTS probability HIGH (away team forced to attack). Open game with counter-attack goals likely.")
                lines.append(f"→ For O/U: lean OVER if {away_team} needs 2+ goals to overturn. Draw/loss still eliminates {away_team}.")
            elif leader == "away":
                lines.append(f"→ {away_team} LEADS aggregate. {home_team} MUST score — expect open, attack-heavy game.")
                lines.append(f"→ {away_team} may absorb and counter. BTTS and higher total goals likely.")
                lines.append(f"→ 1X2: lean HOME (forced to attack) but {away_team} win or draw may suffice to progress.")
            else:
                lines.append(f"→ LEVEL on aggregate — decisive leg. Both teams push for advantage.")
                lines.append(f"→ Could be cagey (neither wants to concede first) OR open. Lean UNDER unless clear attacking mismatch.")
    else:
        lines.append("\n→ No first leg found — likely LEG 1 or single-match cup.")
        lines.append("→ Teams play cautiously in leg 1 to protect a clean sheet. 0-0 / 1-0 / 1-1 most likely.")
        lines.append("→ AVOID Over 2.5+. BTTS probability lower than league average for leg 1 knockout games.")
        lines.append("→ Home advantage exists but smaller than league context — be conservative with Home handicap confidence.")

    lines.append("── END CUP CONTEXT ──\n")
    return "\n".join(lines)


def _build_turn1_prompt(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    league: str,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    cup_context: dict | None = None,
) -> str:
    home_section   = _format_team_section(home_team, home_stats, home_record, home_streaks, "HOME")
    away_section   = _format_team_section(away_team, away_stats, away_record, away_streaks, "AWAY")
    h2h_section    = _format_h2h(home_team, away_team, h2h)
    lineup_section = _format_lineup_section(home_team, away_team, home_lineup, away_lineup)
    player_section = _format_player_stats_section(
        home_players, away_players, home_team, away_team,
        home_lineup_xg=home_stats.get("lineup_xg_projection"),
        away_lineup_xg=away_stats.get("lineup_xg_projection"),
    )
    cup_section = _format_cup_context(cup_context, home_team, away_team)

    # [D] Data completeness warning — flag tim tanpa xG/xGA data agar LLM lebih konservatif
    _missing_xg_teams = []
    if not home_stats.get("xg_per_match") and not home_stats.get("xg_home_pm"):
        _missing_xg_teams.append(home_team)
    if not away_stats.get("xg_per_match") and not away_stats.get("xg_away_pm"):
        _missing_xg_teams.append(away_team)
    if _missing_xg_teams:
        _data_warn = (
            f"\n⚠️  DATA WARNING: xG/xGA stats unavailable for {', '.join(_missing_xg_teams)}. "
            "Lambda estimates are based on avg goals only — less reliable. "
            "Apply LOWER confidence across all markets for this match.\n"
        )
        cup_section = _data_warn + cup_section

    home_form_str = (home_lineup.get("formation") or "?") if home_lineup else "?"
    away_form_str = (away_lineup.get("formation") or "?") if away_lineup else "?"
    lineup_note   = f"Formations: {home_team} {home_form_str} vs {away_team} {away_form_str}. Analyze tactical matchup and key absences impact." \
                    if (home_lineup or away_lineup) else "No lineup data available yet."

    return f"""MATCH: {home_team} vs {away_team} | {league}
{cup_section}
{home_section}

{away_section}

{lineup_section}{player_section}{h2h_section}

QUALITATIVE ANALYSIS — answer EACH point with specific numbers from the data above:

1. ATTACK: Compare {home_team} home xG/M vs {away_team} away xG/M. Who is sharper at venue level? OffEff > 1.0 = overperforming xG, < 1.0 = underperforming.

2. DEFENSE: Compare {home_team} home xGA/M vs {away_team} away xGA/M. Who is more vulnerable? DefEff > 1.0 = solid defensively.

3. L5 MOMENTUM: Check Off/Def momentum (% change vs season). Which team is trending up/down? State momentum numbers explicitly.

4. VENUE EDGE: Does {home_team} have real home advantage (home xG >> overall)? Is {away_team}'s away form consistent with their season average?

5. H2H PATTERNS: From last 5 meetings — who dominates? Average goals and over 2.5 rate → high or low-scoring fixture?

6. FORM & RECORD: Form string + W/D/L recap — any significant trend? Who scores more / keeps clean sheets in last 5?

7. FORMATION & PLAYER IMPACT: {lineup_note} How do tactical setups affect expected output?

8. GOAL COMPOSITION: Any patterns in how goals are scored (set pieces, fast breaks, headers, inside-box ratio)? Relevant for BTTS and O/U assessment.

9. EDGE VERDICT: Clear verdict: HOME EDGE / AWAY EDGE / BALANCED for result, and LEAN HIGH / LEAN LOW / NEUTRAL for total goals. One sentence per verdict with numbers.

10. STATISTICAL FAVORITE: Explicitly name the team with higher expected goals AND better standing. State: "[Team] is the STATISTICAL FAVORITE — in AH/EU they deserve a NEGATIVE line (they must win by a margin), NOT a positive line." If close/balanced, state that too.

Write sharp analysis (max 600 words). Use actual numbers from the data.
Final lines MUST be exactly (3 lines, no other text after):
"Overall assessment: [Home advantage / Close match / Away likely]"
"1X2 pick: [Home / Draw / Away]"
"AH side: [Home / Away] (the team you think will cover handicap)" """


def _build_turn2_prompt(
    home_team: str,
    away_team: str,
    poisson_data: dict,
    market_odds: dict | None,
    home_lineup: dict | None,
    away_lineup: dict | None,
    forebet_data: dict | None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    turn1_verdict: str = "",
    h2h: list[dict] | None = None,
    home_off_mom: float | None = None,
    home_def_mom: float | None = None,
    away_off_mom: float | None = None,
    away_def_mom: float | None = None,
) -> str:
    poisson_sec     = _format_poisson_section(poisson_data, home_team, away_team)
    forebet_section = _format_forebet_section(forebet_data, home_team, away_team)
    odds_section    = _format_odds_section(market_odds, home_team, away_team) if market_odds else ""

    p1x2      = poisson_data.get("p1x2", {})
    p1x2_home = p1x2.get("home", "?")
    p1x2_draw = p1x2.get("draw", "?")
    p1x2_away = p1x2.get("away", "?")
    btts_yes  = poisson_data.get("p_btts", {}).get("yes", "?")

    odds_note      = "compare vs implied odds" if market_odds else "no market odds — compare vs 50%"
    forebet_note   = " Reconcile vs Forebet BTTS." if forebet_data and forebet_data.get("prob_btts_yes") else ""
    has_lineup_str = "available — analyze absences" if (home_lineup or away_lineup) else "not available"

    # BTTS drought warning (programmatic — from actual streak data)
    _btts_warnings = []
    _home_nss = (home_streaks or {}).get("no_score_streak", 0)
    _away_nss = (away_streaks or {}).get("no_score_streak", 0)
    if _home_nss >= 2:
        _btts_warnings.append(f"{home_team} has NOT scored in last {_home_nss} consecutive matches")
    if _away_nss >= 2:
        _btts_warnings.append(f"{away_team} has NOT scored in last {_away_nss} consecutive matches")
    btts_drought_note = (
        "\n   SCORING DROUGHT ALERT: " + " | ".join(_btts_warnings) +
        "\n   → BTTS default is NO. Override to Yes ONLY if Ensemble BTTS > 65% AND both xGA > 1.2."
    ) if _btts_warnings else ""

    # ── Fix A: Consistency mandate variables ──
    _p1x2_t2 = poisson_data.get("p1x2", {})
    _ph_t2 = _p1x2_t2.get("home", 0)
    _pa_t2 = _p1x2_t2.get("away", 0)
    _poisson_fav_str = (
        f"{home_team} (Home) {_ph_t2}%" if _ph_t2 >= _pa_t2
        else f"{away_team} (Away) {_pa_t2}%"
    )
    _consistency_mandate = (
        f'⚠️ CONSISTENCY MANDATE — read before anything else:\n'
        f'   Turn 1 verdict: "{turn1_verdict}"\n'
        f'   Poisson statistical favorite: {_poisson_fav_str}\n'
        f'   → Your 1X2 pick MUST align with Turn 1 verdict.\n'
        f'      Override ONLY if quantitative edge > +5% from tables below — state the specific numbers.\n'
        f'   → AH/EU "side" MUST be "Home" or "Away" ONLY. NEVER "Draw", "X", or any team name.\n\n'
    ) if turn1_verdict else ""

    # ── Fix C: Lambda sum for goals calibration ──
    _lam_h_t2 = float(poisson_data.get("lambda_home", 1.3))
    _lam_a_t2 = float(poisson_data.get("lambda_away", 1.3))
    _lam_sum_t2 = _lam_h_t2 + _lam_a_t2
    _ou_25_pct = float(poisson_data.get("ou_table", {}).get("2.5", 50.0))
    _low_scoring_warn = " ← LOW-SCORING BASE → lean Under 2.5" if _lam_sum_t2 < 2.8 else ""
    _ou_under_warn = f" ← P(Over 2.5)={_ou_25_pct}% < 50% → Under 2.5 is statistically favored" if _ou_25_pct < 50.0 else ""
    _goals_calibration = (
        f"   GOALS CALIBRATION: λ_home={_lam_h_t2:.2f} + λ_away={_lam_a_t2:.2f} = {_lam_sum_t2:.2f}{_low_scoring_warn}. "
        f"P(Over 2.5)={_ou_25_pct}%{_ou_under_warn}.\n"
        f"   → If P(Over 2.5) < 50%, do NOT pick Over 2.5. λ_sum < 2.8 = base expectation is Under 2.5.\n"
    )

    # ── Forebet Draw Divergence Warning ──
    # When Forebet signals strong Draw probability, enforce conservative predictions.
    _forebet_draw_warn = ""
    if forebet_data:
        _fb_draw = float(forebet_data.get("prob_draw") or 0)
        _fb_btts = float(forebet_data.get("prob_btts_yes") or 0)
        _fb_pred = (forebet_data.get("prediction_1x2") or "").strip()
        _ens_home = float(p1x2.get("home", 0) or 0)
        _ens_away = float(p1x2.get("away", 0) or 0)
        _ens_dominant = max(_ens_home, _ens_away)
        _ens_fav_name = home_team if _ens_home >= _ens_away else away_team
        # Trigger when: Forebet Draw ≥ 38% (strong draw signal regardless of ensemble)
        # OR Forebet Draw ≥ 35% with ensemble not overwhelmingly dominant (> 40%)
        _fb_draw_trigger = _fb_draw >= 38 or (_fb_draw >= 35 and _ens_dominant > 40)
        if _fb_draw_trigger:
            _forebet_draw_warn = (
                f"\n⚠️ FOREBET–ENSEMBLE DIVERGENCE ALERT (READ BEFORE JSON):\n"
                f"   Forebet: Draw={_fb_draw:.0f}%  Pred={_fb_pred or 'Draw'}  BTTS={_fb_btts:.0f}%\n"
                f"   Ensemble: {_ens_fav_name} wins at {_ens_dominant:.0f}%.\n"
                f"   Poisson models historically UNDERESTIMATE draw probability in tight matchups.\n"
                f"   MANDATORY rules when Forebet Draw ≥ 35%:\n"
                f"   → 1X2: max confidence 0.62. You MUST mention draw risk in reasoning.\n"
                f"   → AH: ONLY -0.25 or -0.5 line allowed. Escalating to -0.75 or lower is PROHIBITED.\n"
                f"   → BTTS: Forebet BTTS={_fb_btts:.0f}% — if ≥ 50%, pick Yes unless xGA data contradicts.\n"
            )

    # ── H2H Goals Calibration ──
    # When H2H avg goals ≥ 3.0, it overrides low-lambda Under bias for O/U selection.
    _h2h_goals_warn = ""
    if h2h:
        _h2h_totals = [
            (m.get("home_score", 0) or 0) + (m.get("away_score", 0) or 0)
            for m in h2h
            if m.get("home_score") is not None and m.get("away_score") is not None
        ]
        if _h2h_totals:
            _h2h_avg = sum(_h2h_totals) / len(_h2h_totals)
            _h2h_o25_count = sum(1 for g in _h2h_totals if g > 2.5)
            _h2h_o25_rate = round(_h2h_o25_count / len(_h2h_totals) * 100)
            if _h2h_avg >= 3.0:
                _h2h_goals_warn = (
                    f"\n⚠️ H2H GOALS OVERRIDE:\n"
                    f"   H2H avg goals = {_h2h_avg:.1f} across {len(_h2h_totals)} meetings. "
                    f"Over 2.5 rate = {_h2h_o25_rate}%.\n"
                    f"   When H2H avg ≥ 3.0, the HISTORICAL pattern is a stronger signal than λ_sum alone.\n"
                    f"   → If λ_sum ≥ 2.2 AND H2H avg ≥ 3.0 AND Over 2.5 rate ≥ 60%: pick Over 2.5 (not Under).\n"
                    f"   → Adjust BTTS: high-scoring H2H history increases BTTS probability by ~10-15%.\n"
                )

    # ── Momentum Divergence Alert ──
    # When away team has strong positive momentum (+15% both off & def) and home declining,
    # the statistical favorite might be misleading — alert the LLM.
    _momentum_alert = ""
    _away_surging = (
        away_off_mom is not None and away_off_mom > 15
        and away_def_mom is not None and away_def_mom > 15
    )
    _home_declining = (
        home_off_mom is not None and home_off_mom < -10
        or home_def_mom is not None and home_def_mom < -10
    )
    _home_surging = (
        home_off_mom is not None and home_off_mom > 15
        and home_def_mom is not None and home_def_mom > 15
    )
    _away_declining = (
        away_off_mom is not None and away_off_mom < -10
        or away_def_mom is not None and away_def_mom < -10
    )
    _lam_h_base = float(poisson_data.get("lambda_home", 1.3))
    _lam_a_base = float(poisson_data.get("lambda_away", 1.3))
    if _away_surging and _home_declining:
        _lam_a_adj = round(_lam_a_base * (1 + min(0.20, (away_off_mom or 0) / 100)), 2)
        _lam_h_adj = round(_lam_h_base * (1 + max(-0.20, (home_off_mom or 0) / 100)), 2)
        _momentum_alert = (
            f"\n⚠️ MOMENTUM DIVERGENCE — AWAY TEAM SURGING (MANDATORY READ):\n"
            f"   Away ({away_team}): Off {away_off_mom:+.1f}% | Def {away_def_mom:+.1f}% (last 5 vs season)\n"
            f"   Home ({home_team}): Off {home_off_mom:+.1f}% | Def {home_def_mom:+.1f}%\n"
            f"   Season λ: {home_team}={_lam_h_base:.2f} | {away_team}={_lam_a_base:.2f}\n"
            f"   L5-adjusted λ (momentum-corrected): {home_team}={_lam_h_adj:.2f} | {away_team}={_lam_a_adj:.2f}\n"
            f"   MANDATORY: Use L5-adjusted λ for O/U and AH line selection, NOT the season λ.\n"
            f"   → 1X2: Away win probability is HIGHER than Ensemble table shows. Boost by 8-12%.\n"
            f"   → AH: Prefer shallower line (e.g., -0.25 or -0.5) for Away. Avoid -1.0 or deeper.\n"
            f"   → O/U: L5-adjusted λ_sum={_lam_h_adj + _lam_a_adj:.2f} — use THIS for Over/Under decision.\n"
        )
    elif _home_surging and _away_declining:
        _lam_h_adj = round(_lam_h_base * (1 + min(0.20, (home_off_mom or 0) / 100)), 2)
        _lam_a_adj = round(_lam_a_base * (1 + max(-0.20, (away_off_mom or 0) / 100)), 2)
        _momentum_alert = (
            f"\n⚠️ MOMENTUM DIVERGENCE — HOME TEAM SURGING (MANDATORY READ):\n"
            f"   Home ({home_team}): Off {home_off_mom:+.1f}% | Def {home_def_mom:+.1f}%\n"
            f"   Away ({away_team}): Off {away_off_mom:+.1f}% | Def {away_def_mom:+.1f}%\n"
            f"   Season λ: {home_team}={_lam_h_base:.2f} | {away_team}={_lam_a_base:.2f}\n"
            f"   L5-adjusted λ (momentum-corrected): {home_team}={_lam_h_adj:.2f} | {away_team}={_lam_a_adj:.2f}\n"
            f"   MANDATORY: Use L5-adjusted λ for O/U and AH line selection, NOT the season λ.\n"
            f"   → 1X2: Home win probability is HIGHER than Ensemble table shows. Boost by 8-12%.\n"
            f"   → O/U: L5-adjusted λ_sum={_lam_h_adj + _lam_a_adj:.2f} — use THIS for Over/Under decision.\n"
        )

    # ── Pre-computed AH/EU coverage values (prevent LLM hallucination) ──
    _ah_table = poisson_data.get("ah_table", {})
    _eu_table = poisson_data.get("eu_table", {})
    _ah_ordered = [k for k in ["-1.75", "-1.25", "-0.75", "-0.25", "+0.25", "+0.75", "+1.25", "+1.75"] if k in _ah_table]
    _eu_ordered = [k for k in ["-2.0", "-1.5", "-1.0", "-0.5", "+0.0", "+0.5", "+1.0", "+1.5", "+2.0"] if k in _eu_table]
    _ah_verified = (
        "\n   PYTHON-VERIFIED P(Home covers each AH line) — copy these values verbatim, do NOT invent different numbers:\n   "
        + "  ".join(f"{k}:{_ah_table[k]}%" for k in _ah_ordered)
        + f"\n   (For Away covering negative line, P(Away covers -X) ≈ 100% − P(Home covers +X))"
    ) if _ah_ordered else ""
    _eu_verified = (
        "\n   PYTHON-VERIFIED P(Home covers each EU line) — copy these values verbatim:\n   "
        + "  ".join(f"{k}:{_eu_table[k]}%" for k in _eu_ordered)
        + f"\n   (For Away covering negative EU line, P(Away covers -N) ≈ 100% − P(Home covers +N))"
    ) if _eu_ordered else ""

    return f"""STEP 2: QUANTITATIVE RECONCILIATION + JSON OUTPUT

{_consistency_mandate}{poisson_sec}

{forebet_section}{_forebet_draw_warn}{_h2h_goals_warn}{_momentum_alert}{odds_section}
Based on Step 1 qualitative verdict, reconcile with ensemble math, then output final JSON.

IMPORTANT: Every reasoning field MUST cite specific numbers from the tables above.
Never write vague phrases or placeholders like "X%" — always use the actual percentage from the table.
Format: "Model=N%, implied=M% → edge ±E%"
REASONING LENGTH RULE: Each "reasoning" value must be 1-2 sentences MAXIMUM. No self-correction, no meta-commentary, no internal debate inside JSON strings. If you are unsure, pick the best option and move on.

RECONCILIATION (answer each with real numbers from the tables):
1. 1X2: Ensemble Home {p1x2_home}% / Draw {p1x2_draw}% / Away {p1x2_away}%. Does Step 1 verdict AGREE or CONTRADICT? State exact probabilities you rely on and why.
2. O/U LINE: Scan O/U Std and AsianTtl tables. Pick ONE line where model% is furthest from 50%. Write: "Over/Under X.X → model=Y% vs implied=Z% → edge=±W%". [{odds_note}]
   CRITICAL — Over vs Under direction: P(Over X.X) is the probability total goals EXCEED X. P(Under X.X) = 100% - P(Over X.X). If you pick Under, model% must be the UNDER probability (usually <50% for lines ≥2.5 unless very defensive match). NEVER cite Over% as your model% when picking Under.
{_goals_calibration}3. AH LINE: DIRECTION RULE — read carefully:
   MEANING: The FAVORITE *gives* goals to the underdog. Giving = NEGATIVE number.
   - FAVORITE (higher win prob) → line is NEGATIVE (e.g., -0.75). They give head start.
   - UNDERDOG → line is POSITIVE (e.g., +0.75). They receive head start.
   Concrete example (Away = FAVORITE, 54% win prob):
   - CORRECT: {{"side":"Away","line":"-0.75"}} — Away gives 0.75 goals, must WIN by 1+ to cover.
   - WRONG:   {{"side":"Away","line":"+0.75"}} — Away receives 0.75 goals = this is UNDERDOG bet.
   If Hoffenheim (Away) is FAVORITE → line MUST be "-0.75" or "-1.0" etc., NEVER "+0.75".
   LINE SELECTION STRATEGY: From the AH table, scan all negative lines for the FAVORITE.{_ah_verified}
   PREFER the line with the HIGHEST P(covers) that still has positive edge. Do NOT escalate to -1.0 or -1.25
   if -0.5 or -0.75 already has positive edge — safer bet with higher coverage is always better.
   State: "Chose -X.X (P=N%) over -Y.Y (P=M%) because higher coverage with positive edge."
   MANDATORY: Your P(covers) MUST match a value from the PYTHON-VERIFIED table above. [{odds_note}]
4. EU HDP: Same direction — FAVORITE gets NEGATIVE whole number line (e.g., -1, -2), UNDERDOG gets POSITIVE (+1, +2).
   EU Handicap lines MUST be whole numbers only: -2, -1, 0, +1, +2. NEVER decimals.{_eu_verified}
   LINE SELECTION: PROBABILITY GATES (STRICT):
   - Default line is 0 (outright win). ONLY escalate if:
     - -1 line: P(win by 2+) ≥ 35%
     - -2 line: P(win by 3+) ≥ 20%
   - If thresholds not met, stay at line 0. Escalating to -1/-2 with low probability = near-guaranteed loss.
   MANDATORY: Your P(covers) MUST match a value from the PYTHON-VERIFIED table above. [{odds_note}]
5. BTTS: Ensemble BTTS Yes={btts_yes}%.
{_goals_calibration}   BTTS DECISION RULE (STRICT — follow exactly):
   • BTTS ≥ 65% → pick Yes (strong evidence both teams score)
   • BTTS 55–64% → pick Yes ONLY if home xGA > 1.2 AND away xGA > 1.2 simultaneously
   • BTTS < 55% → pick No. This is the default. Do NOT override without explicit justification.
   Cite: "Ensemble BTTS={btts_yes}%; home xGA=__ + away xGA=__ → [Yes/No]"{forebet_note}{btts_drought_note}
   Cross-reference with Step 1: if Step 1 explicitly noted a scoring drought, you MUST default to BTTS No
   unless you can show Ensemble BTTS > 65% AND both xGA > 1.2 simultaneously.
6. BEST BET (MANDATORY — do NOT skip any market):
   Calculate edge = model% − implied% for ALL 5 markets and list them:
   - 1x2 [Home/Draw/Away]: model=__% vs implied=__% → edge=±__%
   - over_under [Over/Under X.X]: model=__% vs implied=__% → edge=±__%
   - asian_handicap [Side line]: model=__% vs implied=__% → edge=±__%
   - eu_handicap [Side line]: model=__% vs implied=__% → edge=±__%
   - btts [Yes/No]: model=__% vs implied=__% → edge=±__%
   Select market with HIGHEST POSITIVE edge as best_bet. A market with negative edge CANNOT be best_bet.
7. LINEUP [{has_lineup_str}]: Do key absences shift λ up or down? Estimate impact.

CONFIDENCE CALIBRATION (MANDATORY):
- Model prob ≥ 70% → 0.73-0.78 | 60-70% → 0.67-0.72 | 50-60% → 0.60-0.66 | <50% → 0.50-0.59 | MAX 0.80
- best_bets[0].confidence MUST EQUAL the corresponding predictions market confidence

AH/EU JSON rule: "side" = the team you are betting ON (Home or Away). "line" is NEGATIVE if that team is the FAVORITE, POSITIVE if that team is the UNDERDOG. Never positive for favorite, never negative for underdog.

Now output ONLY valid JSON (no markdown, no preamble, no trailing text):
{{"summary":{{"overall_narrative":"[2-sentence narrative for THIS match]","key_insight":"[key differentiator for THIS match]"}},"predictions":{{"1x2":{{"pick":"[Home/Draw/Away]","confidence":0.00,"reasoning":"[Ensemble Home=__% Draw=__% Away=__%; Forebet=__%; implied=__% → edge=±__%]"}},"btts":{{"pick":"[Yes/No]","confidence":0.00,"reasoning":"[Ensemble BTTS=__%; home xGA=__ + away xGA=__ from THIS match tables; Forebet BTTS=__%; consistent/contradicts]"}},"over_under":{{"pick":"[Over/Under]","line":"[X.X]","confidence":0.00,"reasoning":"[O/U Std/AsianTtl line X.X → model=__% vs implied=__% → edge=±__%; from THIS match table]"}},"asian_handicap":{{"side":"[Home/Away]","line":"[+/-X.X]","confidence":0.00,"reasoning":"FAVORITE from Step 1 pt.10; AH Eff% P(covers)=__% vs implied=__% → edge=±__%"}},"eu_handicap":{{"side":"[Home/Away]","line":"[+/-N whole number: -2/-1/0/+1/+2]","confidence":0.00,"reasoning":"FAVORITE from Step 1 pt.10; EU P(covers)=__% vs implied=__% → edge=±__%; negative line for favorite"}}}},"best_bets":[{{"market":"[market]","selection":"[Team line]","odds":0.00,"confidence":0.00,"reasoning":"Best edge this match: model=__% vs implied=__% → edge=±__%"}}],"risk_assessment":{{"main_risks":["[risk1]","[risk2]","[risk3]"],"uncertainty_factors":"[main unknowns for THIS match]"}},"final_assessment":"[1-sentence final call for THIS match]"}}"""


def _build_turn3_prompt() -> str:
    """Deprecated — JSON output is now folded into Turn 2. Kept for compatibility."""
    return ""


def _extract_turn1_verdict(t1_text: str) -> str:
    """Extract 'Overall assessment: X' from Turn 1 output. Returns verdict string or ''."""
    m = re.search(r"overall\s+assessment\s*:\s*(.+?)(?:\n|$)", t1_text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _verdict_to_1x2_pick(verdict: str) -> str | None:
    """
    Map Turn 1 'Overall assessment' to expected 1X2 direction.
    Returns 'Home', 'Away', 'Draw', or None (ambiguous).
    """
    v = verdict.lower()
    if "home" in v:
        return "Home"
    if "away" in v:
        return "Away"
    if "close" in v or "balanced" in v or "neutral" in v:
        return "Draw"
    return None


def _extract_turn1_1x2(t1_text: str) -> str:
    """Extract '1X2 pick: X' from Turn 1. Returns 'Home'/'Away'/'Draw' or ''."""
    m = re.search(r"1[Xx]2\s+pick\s*:\s*(\w+)", t1_text, re.IGNORECASE)
    if not m:
        return ""
    v = m.group(1).strip().lower()
    if v == "home":  return "Home"
    if v == "away":  return "Away"
    if v in ("draw", "x"):  return "Draw"
    return ""


def _extract_turn1_ou(t1_text: str) -> str:
    """Extract 'O/U lean: Over/Under' from Turn 1. Returns 'Over'/'Under' or ''."""
    m = re.search(r"[Oo]/[Uu]\s+lean\s*:\s*(\w+)", t1_text, re.IGNORECASE)
    if not m:
        return ""
    v = m.group(1).strip().lower()
    if v == "over":  return "Over"
    if v == "under": return "Under"
    return ""


def _extract_turn1_ah(t1_text: str) -> str:
    """Extract 'AH side: Home/Away' from Turn 1. Returns 'Home'/'Away' or ''."""
    m = re.search(r"AH\s+side\s*:\s*(\w+)", t1_text, re.IGNORECASE)
    if not m:
        return ""
    v = m.group(1).strip().lower()
    if v == "home":  return "Home"
    if v == "away":  return "Away"
    return ""


# ─── Python-First Market Selection ─────────────────────────────────────────────

def _calibrate_confidence(prob_pct: float) -> float:
    """Map model probability % to calibrated confidence [0-1]."""
    if prob_pct >= 70: return 0.73
    if prob_pct >= 60: return 0.67
    if prob_pct >= 50: return 0.62
    return 0.55


def _python_select_markets(
    poisson_data: dict,
    market_odds: dict | None,
    forebet_data: dict | None,
    h2h: list[dict],
    turn1_verdict: str,
    home_team: str,
    away_team: str,
    turn1_1x2: str = "",
    turn1_ou: str = "",
    turn1_ah_side: str = "",
    home_off_mom: float | None = None,
    home_def_mom: float | None = None,
    away_off_mom: float | None = None,
    away_def_mom: float | None = None,
    home_xga_pm: float | None = None,
    away_xga_pm: float | None = None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    cup_context: dict | None = None,
) -> dict:
    """
    Python-driven market selection. LLM Turn 1 provides direction picks;
    all line selection, edge, confidence → 100% Python.
    Output format compatible with _save_predictions() flat dict.
    """
    p1x2 = poisson_data.get("p1x2", {})
    ph   = float(p1x2.get("home", 33.3))
    pd_  = float(p1x2.get("draw", 33.3))
    pa   = float(p1x2.get("away", 33.3))
    p_btts_yes = float(poisson_data.get("p_btts", {}).get("yes", 50.0))
    ou_table = poisson_data.get("ou_table", {})
    at_table = poisson_data.get("at_table", {})
    ah_table = poisson_data.get("ah_table", {})
    eu_table = poisson_data.get("eu_table", {})
    lam_home = float(poisson_data.get("lambda_home", 1.3))
    lam_away = float(poisson_data.get("lambda_away", 1.3))
    lam_gap  = abs(lam_home - lam_away)
    lam_sum  = lam_home + lam_away
    stat_fav = "Home" if ph >= pa else "Away"

    # ── 1X2 ──
    pick_1x2 = turn1_1x2 if turn1_1x2 in ("Home", "Away", "Draw") else stat_fav
    model_pct_1x2 = ph if pick_1x2 == "Home" else (pa if pick_1x2 == "Away" else pd_)
    conf_1x2 = _calibrate_confidence(model_pct_1x2)
    if lam_gap > 1.5 and conf_1x2 > 0.70:
        conf_1x2 = 0.70
    if abs(ph - pa) < 5.0 and conf_1x2 > 0.62:
        conf_1x2 = 0.62
    # ── Forebet 1X2 direction override ──
    # Forebet is an independent Poisson-based algorithm with real match calibration.
    # When its top pick conflicts with our Poisson/LLM pick, it's a meaningful
    # correction signal — especially for lopsided λ cases (e.g. 73.7% Home vs Forebet Draw).
    _fb_override_1x2 = False
    if forebet_data:
        _fb_h = float(forebet_data.get("prob_home") or 0)
        _fb_d = float(forebet_data.get("prob_draw") or 0)
        _fb_a = float(forebet_data.get("prob_away") or 0)
        if _fb_h + _fb_d + _fb_a >= 90:
            _fb_top_pct, _fb_top = max(
                [(_fb_h, "Home"), (_fb_d, "Draw"), (_fb_a, "Away")],
                key=lambda t: t[0],
            )
            # Threshold berbeda tergantung arah override:
            # - Draw: 37% cukup (Draw adalah "safe pick" di match seimbang; 37% >> 33.3% random)
            # - Home/Away flip: tetap 40% (membalik arah lebih berisiko, butuh sinyal lebih kuat)
            _fb_threshold = 37.0 if _fb_top == "Draw" else 40.0
            if _fb_top != pick_1x2 and _fb_top_pct >= _fb_threshold:
                # Hanya override jika Forebet cukup yakin sesuai threshold-nya.
                logger.info(
                    f"[PySelect] Forebet 1X2 override: Poisson/LLM={pick_1x2}({model_pct_1x2:.1f}%) "
                    f"Forebet={_fb_top}({_fb_top_pct:.1f}%) → overriding to {_fb_top}"
                )
                pick_1x2 = _fb_top
                model_pct_1x2 = _fb_top_pct
                conf_1x2 = min(conf_1x2, 0.60)
                _fb_override_1x2 = True
                # Jika Forebet override mengubah pick ke arah yang berlawanan dari stat_fav,
                # update stat_fav agar AH line direction mengikuti Forebet (bukan Poisson).
                # Contoh: Poisson stat_fav=Home(43%), Forebet=Away(54%) → stat_fav harus Away.
                if pick_1x2 != "Draw" and pick_1x2 != stat_fav:
                    logger.info(f"[PySelect] stat_fav updated: {stat_fav} → {pick_1x2} (Forebet override)")
                    stat_fav = pick_1x2
    h2h_odds = (market_odds or {}).get("h2h", {})
    if h2h_odds:
        if pick_1x2 == "Home":
            implied_1x2 = float(h2h_odds.get("implied_home", 1 / 3)) * 100
        elif pick_1x2 == "Away":
            implied_1x2 = float(h2h_odds.get("implied_away", 1 / 3)) * 100
        else:
            implied_1x2 = float(h2h_odds.get("implied_draw",  1 / 3)) * 100

        # [4] Odds-implied prior — disabled, terlalu agresif membalik pick 1x2 di cup
        # Data: blending 20% odds memperparah regresi Panathinaikos (Home→Draw)
        # Odds pasar tidak selalu benar untuk tim kecil dengan likuiditas rendah
        # Simpan untuk referensi: mungkin worth diaktifkan hanya untuk big-market odds (>€1M volume)
        # if cup_context and not _fb_override_1x2:
        #     ... blend logic ...
    else:
        implied_1x2 = 100.0 / 3.0
    edge_1x2 = round(model_pct_1x2 - implied_1x2, 1)
    result_1x2 = {
        "prediction": pick_1x2, "confidence": conf_1x2,
        "reasoning": (
            f"Ensemble: Home={ph:.1f}% Draw={pd_:.1f}% Away={pa:.1f}%; "
            f"pick={pick_1x2} model={model_pct_1x2:.1f}% vs implied={implied_1x2:.1f}% → edge={edge_1x2:+.1f}%"
        ),
    }

    # ── BTTS (100% Python) ──
    home_nss = (home_streaks or {}).get("no_score_streak", 0)
    away_nss = (away_streaks or {}).get("no_score_streak", 0)
    has_drought = (home_nss >= 2) or (away_nss >= 2)
    h_xga = float(home_xga_pm or 0)
    a_xga = float(away_xga_pm or 0)

    # ── xGA-consistency correction ──
    # Ketika λ adjustment (lineup blend / opponent factor) menekan λ_away terlalu jauh
    # dari apa yang data xGA historis implikasikan, Poisson BTTS bisa undershoot signifikan.
    #
    # h_xga = home team xGA at home = proxy seberapa mudah away team mencetak gol di venue ini
    # a_xga = away team xGA away  = proxy seberapa mudah home team mencetak gol vs tim ini
    #
    # xGA-implied BTTS = P(away ≥ 1 | h_xga) × P(home ≥ 1 | a_xga)
    # Blend 40% xGA-implied hanya jika divergensi > 10% dan kedua xGA > threshold.
    # Tidak aktif saat has_drought (scoring drought override lebih reliable).
    _p_btts_yes = p_btts_yes  # effective value — bisa di-adjust oleh xGA blend
    _btts_xga_blend_note = ""
    if p_btts_yes >= 34.0 and h_xga >= 1.1 and a_xga >= 1.3 and not has_drought:
        _p_score_away_xga = (1.0 - math.exp(-h_xga)) * 100  # P(away ≥ 1) dari h_xga
        _p_score_home_xga = (1.0 - math.exp(-a_xga)) * 100  # P(home ≥ 1) dari a_xga
        _p_btts_xga = _p_score_away_xga * _p_score_home_xga / 100
        if _p_btts_xga > p_btts_yes + 10.0:
            # Divergensi signifikan: blend 40% xGA-implied untuk koreksi underprediction
            _p_btts_yes = round(0.60 * p_btts_yes + 0.40 * _p_btts_xga, 1)
            _btts_xga_blend_note = f" [xGA-blend: Poisson={p_btts_yes:.1f}% xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}%]"
            logger.info(
                f"[PySelect] BTTS xGA-blend: Poisson={p_btts_yes:.1f}% "
                f"xGA-implied={_p_btts_xga:.1f}% → eff={_p_btts_yes:.1f}% "
                f"(h_xga={h_xga:.3f} a_xga={a_xga:.3f})"
            )

    # [Cup-BTTS] Penalty untuk cup matches — tim lebih defensive, BTTS lower than league average
    if cup_context:
        _is_leg1 = cup_context.get("first_leg") is None
        _comp_type = cup_context.get("competition_type", "")
        _agg = cup_context.get("aggregate")
        if _is_leg1:
            # Leg 1: kedua tim jaga clean sheet → BTTS probability diturunkan
            _cup_btts_factor = 0.80 if _comp_type == "uefa" else 0.88
            _p_btts_yes_before = _p_btts_yes
            _p_btts_yes = round(_p_btts_yes * _cup_btts_factor, 1)
            logger.info(
                f"[Cup-BTTS] Leg 1 penalty ×{_cup_btts_factor} ({_comp_type}): "
                f"{_p_btts_yes_before:.1f}% → {_p_btts_yes:.1f}%"
            )
        elif _agg:
            # Leg 2: sesuaikan berdasarkan aggregate leader
            leader = _agg.get("leader")
            if leader == "home":
                # Home leading — kemungkinan defend, BTTS lebih tinggi (away harus serang)
                _p_btts_yes = round(min(_p_btts_yes * 1.08, 85.0), 1)
                logger.info(f"[Cup-BTTS] Leg 2 home leads — BTTS boost ×1.08 → {_p_btts_yes:.1f}%")
            elif leader == "away":
                # Away leading — home harus serang, BTTS juga cenderung tinggi
                _p_btts_yes = round(min(_p_btts_yes * 1.08, 85.0), 1)
                logger.info(f"[Cup-BTTS] Leg 2 away leads — BTTS boost ×1.08 → {_p_btts_yes:.1f}%")
            # level: tidak ada adjustment

    # Cup leg 1: naikkan threshold minimum — tim lebih fokus jaga clean sheet
    _btts_yes_threshold = 42.0
    if cup_context and cup_context.get("first_leg") is None:
        _btts_yes_threshold = 60.0  # butuh conviction kuat untuk BTTS Yes di leg 1
        # Forebet override: jika Forebet strongly predicts BTTS Yes, revert threshold
        _fb_btts = float((forebet_data or {}).get("prob_btts_yes", 0))
        _fb_over25 = float((forebet_data or {}).get("prob_over25", 0))
        _forebet_btts_override = _fb_btts >= 60.0 or (_fb_btts >= 50.0 and _fb_over25 >= 75.0)
        if _forebet_btts_override:
            _btts_yes_threshold = 42.0
            logger.info(f"[Cup-BTTS] Forebet override: prob_btts_yes={_fb_btts:.0f}% / prob_over25={_fb_over25:.0f}% → threshold kept at 42%")
        else:
            logger.info(f"[Cup-BTTS] Leg 1 threshold raised: 42% → 60% (effective BTTS={_p_btts_yes:.1f}%)")

    if has_drought:
        pick_btts = "Yes" if (_p_btts_yes >= 65.0 and h_xga > 1.2 and a_xga > 1.2) else "No"
    elif _p_btts_yes >= 65.0:
        pick_btts = "Yes"
    elif _p_btts_yes >= _btts_yes_threshold and h_xga > 1.2 and a_xga > 1.2:
        pick_btts = "Yes"
    else:
        pick_btts = "No"
    model_pct_btts = _p_btts_yes if pick_btts == "Yes" else (100.0 - _p_btts_yes)
    # Borderline zone (42-55%): turunkan confidence mencerminkan ketidakpastian
    conf_btts = 0.55 if 42.0 <= _p_btts_yes <= 55.0 else _calibrate_confidence(model_pct_btts)
    implied_btts = 50.0
    edge_btts = round(model_pct_btts - implied_btts, 1)
    # Jika edge BTTS < 5% → tidak ada conviction, paksa confidence ke minimum
    if abs(edge_btts) < 5.0:
        conf_btts = 0.55
    result_btts = {
        "prediction": pick_btts, "confidence": conf_btts,
        "reasoning": (
            f"Ensemble BTTS={p_btts_yes:.1f}%{_btts_xga_blend_note}; home xGA={h_xga:.2f} away xGA={a_xga:.2f}; "
            f"pick={pick_btts} model={model_pct_btts:.1f}% vs implied={implied_btts:.1f}% → edge={edge_btts:+.1f}%"
        ),
    }

    # ── Over/Under — 100% Python, tidak bergantung LLM ──
    # Primer: λ_sum threshold.
    # Guard: xGA-implied total sebagai cross-check — mencegah Under bias ketika
    # lineup blend/adj menekan λ_away terlalu jauh dari apa yang xGA historis implikasikan.
    # [1] Cup: naikkan threshold O/U ke 2.8 — knockout match cenderung low-scoring
    _ou_threshold = 2.8 if cup_context else 2.5
    ou_dir = "Over" if lam_sum >= _ou_threshold else "Under"
    if cup_context and lam_sum < 2.8 and lam_sum >= 2.5:
        logger.info(f"[Cup-1] O/U threshold 2.8: λ_sum={lam_sum:.2f} < 2.8 → Under")

    # [2] Forebet avg_goals blend: external Poisson signal untuk O/U direction
    if forebet_data and cup_context:
        _fb_avg_goals = float(forebet_data.get("avg_goals") or 0)
        _fb_over25 = float(forebet_data.get("prob_over25") or 0)
        if _fb_avg_goals > 0:
            _blended_total = round(0.65 * lam_sum + 0.35 * _fb_avg_goals, 2)
            _fb_ou_dir = "Over" if _blended_total >= _ou_threshold else "Under"
            if _fb_ou_dir != ou_dir:
                logger.info(
                    f"[Cup-2] Forebet avg_goals blend: λ_sum={lam_sum:.2f} "
                    f"fb_avg={_fb_avg_goals:.2f} → blend={_blended_total:.2f} → {_fb_ou_dir}"
                )
                ou_dir = _fb_ou_dir
    # H2H override
    h2h_totals = [
        (m.get("home_score", 0) or 0) + (m.get("away_score", 0) or 0)
        for m in h2h
        if m.get("home_score") is not None and m.get("away_score") is not None
    ]
    h2h_avg, h2h_o25_rate = 0.0, 0.0
    if h2h_totals:
        h2h_avg = sum(h2h_totals) / len(h2h_totals)
        h2h_o25_rate = sum(1 for g in h2h_totals if g > 2.5) / len(h2h_totals) * 100
        # Minimum 3 H2H matches agar bisa override lambda direction
        if len(h2h_totals) >= 3 and h2h_avg >= 3.0 and h2h_o25_rate >= 60 and lam_sum >= 1.5:
            ou_dir = "Over"
        # [B] H2H low-scoring override → Under: H2H konsisten rendah lebih reliable dari λ
        elif len(h2h_totals) >= 3 and h2h_avg < 2.0 and h2h_o25_rate <= 33:
            prev_ou_dir = ou_dir
            ou_dir = "Under"
            logger.info(
                f"[B-H2H-Under] H2H avg={h2h_avg:.2f} gol/match, O2.5%={h2h_o25_rate:.0f}% "
                f"(≥3 match, avg<2.0, O2.5%≤33%) → force Under (was {prev_ou_dir})"
            )
    # xGA-implied total cross-check (setelah H2H override, sebelum line scan)
    # h_xga = Villarreal home xGA = expected goals by away team at this venue
    # a_xga = Elche away xGA   = expected goals by home team vs this opponent
    # Divergensi > 0.5 gol antara λ_sum dan xGA-total yang arahnya beda → blend 30% xGA
    _xga_total_implied = h_xga + a_xga  # reuse h_xga/a_xga dari BTTS block di atas
    if _xga_total_implied > 0.5 and abs(_xga_total_implied - lam_sum) > 0.5:
        _xga_ou_dir = "Over" if _xga_total_implied >= 2.5 else "Under"
        if ou_dir != _xga_ou_dir:
            # Arah bertentangan: blend 70% λ_sum + 30% xGA-total untuk keputusan final
            _blended_total = round(0.70 * lam_sum + 0.30 * _xga_total_implied, 2)
            ou_dir = "Over" if _blended_total >= 2.55 else "Under"
            logger.info(
                f"[PySelect] O/U xGA-cross-check: λ_sum={lam_sum:.2f} "
                f"xGA-total={_xga_total_implied:.2f} → blend={_blended_total:.2f} → {ou_dir}"
            )
    # [B] Cup leg 2 aggregate override: tim yang tertinggal harus cetak gol → lean Over
    if cup_context and cup_context.get("first_leg") is not None:
        _agg = cup_context.get("aggregate")
        if _agg:
            _leader = _agg.get("leader")
            _h_agg1 = _agg.get("home_agg_leg1") or 0
            _a_agg1 = _agg.get("away_agg_leg1") or 0
            _deficit = abs((_h_agg1 or 0) - (_a_agg1 or 0))
            if _leader in ("home", "away") and _deficit >= 1:
                ou_dir = "Over"
                logger.info(
                    f"[Cup-B-OU] Leg 2: {_leader} leads {_h_agg1}-{_a_agg1} agg, "
                    f"trailing team needs goals → O/U forced Over"
                )

    # Scan all lines to find best edge in chosen direction
    all_ou_lines: list[tuple[float, float, str]] = []
    for ls, pct in ou_table.items():
        try:
            all_ou_lines.append((float(ls), float(pct), ls))
        except (ValueError, TypeError):
            pass
    for ls, pct in at_table.items():
        try:
            all_ou_lines.append((float(ls), float(pct), ls))
        except (ValueError, TypeError):
            pass
    # Cap at 3.5 — lines ≥ 4.0 (e.g. Under 5.0) are trivially true and not real market bets
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if 1.5 <= lv <= 3.5]

    # Typical bookmaker implied probability per line (Over) — pakai saat odds tidak tersedia.
    # Ini mencegah Over 1.5 selalu menang hanya karena baseline 50% terlalu rendah.
    _TYPICAL_IMPLIED_OVER: dict[float, float] = {
        1.5: 83.0, 2.0: 68.0, 2.5: 53.0, 3.0: 37.0, 3.5: 24.0,
    }

    # λ-based minimum line floor: hindari rekomendasi trivial (Over 1.5 saat λ tinggi)
    if ou_dir == "Over":
        ou_min_line = 2.5 if lam_sum >= 3.0 else (2.0 if lam_sum >= 2.5 else 1.5)
    else:
        ou_min_line = 1.5  # Under: tetap mulai dari 1.5
    all_ou_lines = [(lv, pct, ls) for lv, pct, ls in all_ou_lines if lv >= ou_min_line]
    if not all_ou_lines:
        ou_min_line = 1.5  # fallback jika setelah filter kosong
        all_ou_lines = [(lv, pct, ls) for lv, pct, ls in
                        [(lv, pct, ls) for lv, pct, ls in
                         [(float(ls), float(p), ls) for ls, p in ou_table.items()
                          if 1.5 <= float(ls) <= 3.5]]
                        if lv >= 1.5]

    totals_odds = (market_odds or {}).get("totals", {})
    totals_line_float = None
    if totals_odds:
        try:
            totals_line_float = float(str(totals_odds.get("line", 2.5)))
        except (ValueError, TypeError):
            pass

    def _score_line(lv: float, pct: float) -> tuple[float, float]:
        """Return (model_pct, gap_vs_implied) untuk satu line."""
        mp = pct if ou_dir == "Over" else (100.0 - pct)
        if totals_odds and totals_line_float and abs(lv - totals_line_float) < 0.01:
            baseline = float(
                totals_odds.get("implied_over" if ou_dir == "Over" else "implied_under", 0.5)
            ) * 100
        else:
            baseline = _TYPICAL_IMPLIED_OVER.get(lv, 50.0) if ou_dir == "Over" else (
                100.0 - _TYPICAL_IMPLIED_OVER.get(lv, 50.0)
            )
        return mp, mp - baseline

    best_ou_line, best_ou_model_pct, best_ou_gap = "2.5", float(ou_table.get("2.5", 50.0)), -999.0

    # Pass 1: hanya kandidat dengan model confidence >= 57%
    for lv, pct, ls in all_ou_lines:
        mp, gap = _score_line(lv, pct)
        if mp >= 57.0 and gap > best_ou_gap:
            best_ou_gap = gap
            best_ou_line = ls
            best_ou_model_pct = mp

    # Pass 2 (fallback): tidak ada yang lolos 57% → ambil model_pct tertinggi dari semua line
    if best_ou_gap == -999.0:
        all_fallback = [(lv, pct, ls) for lv, pct, ls in
                        [(float(l), float(p), l) for l, p in ou_table.items() if 1.5 <= float(l) <= 3.5]]
        for lv, pct, ls in all_fallback:
            mp, gap = _score_line(lv, pct)
            if mp > best_ou_model_pct:
                best_ou_model_pct = mp
                best_ou_line = ls
                best_ou_gap = gap

    if totals_odds and totals_line_float and abs(float(best_ou_line) - totals_line_float) < 0.01:
        implied_ou = float(
            totals_odds.get("implied_over" if ou_dir == "Over" else "implied_under", 0.5)
        ) * 100
    else:
        implied_ou = _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0) if ou_dir == "Over" else (
            100.0 - _TYPICAL_IMPLIED_OVER.get(float(best_ou_line), 50.0)
        )
    edge_ou = round(best_ou_model_pct - implied_ou, 1)
    conf_ou = _calibrate_confidence(best_ou_model_pct)
    # [6] Cross-market consistency check: BTTS=No + O/U Over ≥ 2.5 → contradiction
    # Jika model prediksi clean sheet salah satu tim (BTTS No) tapi juga Over 2.5+,
    # itu artinya butuh 3+ gol dengan 1 tim nol → unlikely. Turunkan confidence O/U.
    if cup_context and pick_btts == "No" and ou_dir == "Over" and float(best_ou_line) >= 2.5:
        _old_conf_ou = conf_ou
        conf_ou = min(conf_ou, 0.55)
        edge_ou = round(edge_ou * 0.7, 1)  # shrink edge juga
        logger.info(
            f"[Cup-6] Cross-market: BTTS=No + Over{best_ou_line} → contradiction, "
            f"conf_ou {_old_conf_ou:.2f}→{conf_ou:.2f} edge shrunk"
        )

    result_ou = {
        "prediction": ou_dir, "line": best_ou_line,
        "confidence": conf_ou,
        "reasoning": (
            f"λ_sum={lam_sum:.2f} H2H avg={h2h_avg:.1f} O2.5%={h2h_o25_rate:.0f}%; "
            f"{ou_dir} {best_ou_line} model={best_ou_model_pct:.1f}% vs implied={implied_ou:.1f}% → edge={edge_ou:+.1f}%"
        ),
    }

    # ── Asian Handicap ──
    # AH side follows 1X2 direction (plan: "AH side: mengikuti 1X2 direction").
    # If Turn 1 provides AH pick AND it conflicts with 1X2 direction (and 1X2 ≠ Draw),
    # override to 1X2 — LLM often confuses "AH side" with "underdog side".
    _ah_raw = turn1_ah_side if turn1_ah_side in ("Home", "Away") else (
        stat_fav if pick_1x2 == "Draw" else pick_1x2
    )
    if pick_1x2 == "Draw" and _fb_override_1x2:
        # Forebet forced a Draw prediction: use UNDERDOG side at +0.25.
        # Rationale: Draw signal = uncertainty → underdog +0.25 covers both Draw AND upset.
        # Using stat_fav's opponent avoids contradiction (AH favorite ≠ Draw 1X2).
        _ah_draw_side = "Away" if stat_fav == "Home" else "Home"
        logger.info(
            f"[PySelect] AH Draw-aligned: stat_fav={stat_fav} → AH={_ah_draw_side}+0.25 (underdog covers Draw)"
        )
        ah_side = _ah_draw_side
    elif pick_1x2 != "Draw" and _ah_raw != pick_1x2:
        logger.info(
            f"[PySelect] AH side override: LLM='{turn1_ah_side}' conflicts with "
            f"1X2={pick_1x2} → using {pick_1x2}"
        )
        ah_side = pick_1x2
    else:
        ah_side = _ah_raw
    is_ah_fav = (ah_side == stat_fav)
    # Build candidate lines: (line_key, model_pct) for ah_side
    ah_candidates: list[tuple[str, float]] = []
    if is_ah_fav:
        for lk in ("-0.25", "-0.75", "-1.25", "-1.75"):
            if ah_side == "Home":
                pct = ah_table.get(lk)
                if pct is not None:
                    ah_candidates.append((lk, float(pct)))
            else:
                # Away favorite: P(Away covers -X) ≈ 100% - P(Home covers +X)
                try:
                    mirror = f"+{abs(float(lk)):.2f}"
                    mirror_pct = ah_table.get(mirror)
                    if mirror_pct is not None:
                        ah_candidates.append((lk, round(100.0 - float(mirror_pct), 1)))
                except (ValueError, TypeError):
                    pass
    else:
        for lk in ("+0.25", "+0.75", "+1.25", "+1.75"):
            if ah_side == "Home":
                pct = ah_table.get(lk)
                if pct is not None:
                    ah_candidates.append((lk, float(pct)))
            else:
                # Away underdog: P(Away covers +X) ≈ 100% - P(Home covers -X)
                try:
                    mirror = f"-{abs(float(lk)):.2f}"
                    mirror_pct = ah_table.get(mirror)
                    if mirror_pct is not None:
                        ah_candidates.append((lk, round(100.0 - float(mirror_pct), 1)))
                except (ValueError, TypeError):
                    pass
    spreads_odds = (market_odds or {}).get("spreads", {})
    if spreads_odds:
        implied_ah = float(
            spreads_odds.get("implied_home" if ah_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_ah = 50.0
    # Pick: prefer shallowest line with edge ≥ 7%, else pick highest model_pct
    # Minimum pct gate: deeper lines (> ±0.25) require model_pct ≥ 45%
    _AH_MIN_PCT_DEEP = 45.0
    best_ah_line = "-0.25" if is_ah_fav else "+0.25"
    best_ah_pct  = 52.0
    pos_edge_ah = [(lk, pct) for lk, pct in ah_candidates if pct - implied_ah >= 7.0]
    if pos_edge_ah:
        best_ah_line, best_ah_pct = pos_edge_ah[0]  # shallowest first
    elif ah_candidates:
        best_ah_line, best_ah_pct = max(ah_candidates, key=lambda x: x[1])
    # Gate: reject deeper line if model_pct < 45% — fall back to ±0.25
    try:
        if abs(float(best_ah_line)) > 0.25 and best_ah_pct < _AH_MIN_PCT_DEEP:
            _shallow_key = "-0.25" if is_ah_fav else "+0.25"
            _shallow = [(lk, pct) for lk, pct in ah_candidates if lk == _shallow_key]
            if _shallow:
                best_ah_line, best_ah_pct = _shallow[0]
            else:
                best_ah_line, best_ah_pct = _shallow_key, 52.0
            logger.info(
                f"[PySelect] AH deeper line gated: pct={best_ah_pct:.1f}% < {_AH_MIN_PCT_DEEP}% → fallback {best_ah_line}"
            )
    except (ValueError, TypeError):
        pass
    # Apply caps
    fb_draw = float((forebet_data or {}).get("prob_draw") or 0)
    if fb_draw >= 38.0 and is_ah_fav:
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_pct = ah_table.get("-0.75" if ah_side == "Home" else "+0.75")
                if _cap_pct is not None:
                    best_ah_pct = float(_cap_pct) if ah_side == "Home" else round(100.0 - float(_cap_pct), 1)
                logger.info(f"[PySelect] AH capped at -0.75 (Forebet Draw={fb_draw:.0f}% ≥ 38%)")
        except (ValueError, TypeError):
            pass
    _away_surge = (away_off_mom or 0) > 15 and (away_def_mom or 0) > 15
    _home_surge = (home_off_mom or 0) > 15 and (home_def_mom or 0) > 15
    if _away_surge and ah_side == "Home":
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("-0.75")
                if _cap_p is not None: best_ah_pct = float(_cap_p)
                logger.info(f"[PySelect] AH Home capped at -0.75 (Away momentum surge)")
        except (ValueError, TypeError):
            pass
    if _home_surge and ah_side == "Away":
        try:
            if float(best_ah_line) < -0.5:
                best_ah_line = "-0.75"
                _cap_p = ah_table.get("+0.75")
                if _cap_p is not None: best_ah_pct = round(100.0 - float(_cap_p), 1)
                logger.info(f"[PySelect] AH Away capped at -0.75 (Home momentum surge)")
        except (ValueError, TypeError):
            pass
    edge_ah = round(best_ah_pct - implied_ah, 1)
    conf_ah = _calibrate_confidence(best_ah_pct)
    if edge_ah < 0:
        conf_ah = min(conf_ah, 0.52)
    if _fb_override_1x2:
        conf_ah = min(conf_ah, 0.62)
    result_ah = {
        "side": ah_side, "line": best_ah_line, "confidence": conf_ah,
        "reasoning": (
            f"stat_fav={stat_fav}; side={ah_side} line={best_ah_line} "
            f"model={best_ah_pct:.1f}% vs implied={implied_ah:.1f}% → edge={edge_ah:+.1f}%"
        ),
    }

    # ── EU Handicap ──
    eu_side = ah_side
    if spreads_odds:
        implied_eu = float(
            spreads_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    elif h2h_odds:
        implied_eu = float(
            h2h_odds.get("implied_home" if eu_side == "Home" else "implied_away", 0.5)
        ) * 100
    else:
        implied_eu = 50.0

    def _eu_pct_fn(side: str, n: int) -> float | None:
        """P(side covers EU handicap for n goals given.
        n=0: side wins outright; n=1: wins by 2+; n=2: wins by 3+.
        """
        if side == "Home":
            key = f"{-n:+.1f}" if n != 0 else "+0.0"
            val = eu_table.get(key)
            return float(val) if val is not None else None
        else:
            if n == 0:
                # Away covers EU 0 = Away wins outright (strict inequality A > H).
                # Use pa directly — avoids including Draw probability contamination
                # (100 - eu_table["+0.0"] gives P(Away wins OR draws), which is wrong).
                return round(pa, 1)
            mirror_key = f"+{n:.1f}"
            val = eu_table.get(mirror_key)
            # 100 - P(H + n > A) = P(A wins by n+1 goals) = P(Away covers -n EU)
            return round(100.0 - float(val), 1) if val is not None else None

    # Probability floor gates for deeper EU lines:
    # n=1 (-1 line, win by 2+) only if P ≥ 35%
    # n=2 (-2 line, win by 3+) only if P ≥ 20%
    _EU_MIN_PCT = {0: 0.0, 1: 35.0, 2: 20.0}
    best_eu_n = 0
    _init_pct = _eu_pct_fn(eu_side, 0)
    best_eu_pct_val = _init_pct if _init_pct is not None else 50.0
    best_eu_edge_val = best_eu_pct_val - implied_eu
    for n in [0, 1, 2]:
        pct_n = _eu_pct_fn(eu_side, n)
        if pct_n is None:
            continue
        if pct_n < _EU_MIN_PCT[n]:
            logger.info(
                f"[PySelect] EU n={n} rejected: pct={pct_n:.1f}% < floor={_EU_MIN_PCT[n]:.0f}%"
            )
            continue
        edge_n = pct_n - implied_eu
        if edge_n > best_eu_edge_val:
            best_eu_edge_val = edge_n
            best_eu_n = n
            best_eu_pct_val = pct_n
    best_eu_line_fmt = "0" if best_eu_n == 0 else f"-{best_eu_n}"
    edge_eu = round(best_eu_edge_val, 1)
    conf_eu = _calibrate_confidence(best_eu_pct_val)
    if edge_eu < 0:
        conf_eu = min(conf_eu, 0.52)
    if _fb_override_1x2:
        conf_eu = min(conf_eu, 0.62)
    result_eu = {
        "side": eu_side, "line": best_eu_line_fmt, "confidence": conf_eu,
        "reasoning": (
            f"EU line {best_eu_line_fmt} model={best_eu_pct_val:.1f}% "
            f"vs implied={implied_eu:.1f}% → edge={edge_eu:+.1f}%"
        ),
    }

    # ── Best Bet ──
    market_edges = {
        "1x2":            edge_1x2,
        "over_under":     edge_ou,
        "asian_handicap": edge_ah,
        "eu_handicap":    edge_eu,
        "btts":           edge_btts,
    }
    market_confs = {
        "1x2":            conf_1x2,
        "over_under":     conf_ou,
        "asian_handicap": conf_ah,
        "eu_handicap":    conf_eu,
        "btts":           conf_btts,
    }
    market_selections = {
        "1x2":            pick_1x2,
        "over_under":     f"{ou_dir} {best_ou_line}",
        "asian_handicap": f"{ah_side} {best_ah_line}",
        "eu_handicap":    f"{eu_side} {best_eu_line_fmt}",
        "btts":           pick_btts,
    }
    pos_edges = [(mk, e) for mk, e in market_edges.items() if e > 0]
    if cup_context:
        # [A] Exclude 1x2 from best_bet untuk cup — akurasi 1x2 cup historis rendah (~25%)
        pos_edges_cup = [(mk, e) for mk, e in pos_edges if mk != "1x2"]
        if pos_edges_cup:
            pos_edges = pos_edges_cup
            logger.info("[Cup-A] 1x2 excluded from best_bet candidates (cup/knockout)")
        # [C] Confidence floor 0.60 untuk cup — hindari best_bet dengan conviction rendah
        high_conf_edges = [(mk, e) for mk, e in pos_edges if market_confs[mk] >= 0.60]
        if high_conf_edges:
            pos_edges = high_conf_edges
            logger.info(f"[Cup-C] best_bet filtered to conf ≥ 0.60: {[mk for mk, _ in high_conf_edges]}")
        else:
            logger.info("[Cup-C] No market meets conf ≥ 0.60 — keeping all positive-edge markets")
    if pos_edges:
        best_mkt = max(pos_edges, key=lambda x: x[1])[0]
    else:
        _confs_for_best = {mk: c for mk, c in market_confs.items() if mk != "1x2"} if cup_context else market_confs
        best_mkt = max(_confs_for_best, key=_confs_for_best.get)
    best_bet = {
        "market":     best_mkt,
        "selection":  market_selections[best_mkt],
        "confidence": market_confs[best_mkt],
        "reasoning":  (
            f"Best edge: {market_selections[best_mkt]} → {market_edges[best_mkt]:+.1f}% "
            f"(conf={market_confs[best_mkt]:.2f})"
        ),
    }

    summary = {
        "overall_narrative": (
            f"{home_team} vs {away_team}: model picks {pick_1x2} "
            f"({ph:.0f}%/{pd_:.0f}%/{pa:.0f}%). {ou_dir} {best_ou_line} expected (λ={lam_sum:.2f})."
        ),
        "key_insight": (
            f"Best edge: {best_mkt} {market_selections[best_mkt]} ({market_edges[best_mkt]:+.1f}%)"
        ),
    }

    logger.info(
        f"[PySelect] 1X2={pick_1x2}({model_pct_1x2:.1f}%) "
        f"OU={ou_dir}{best_ou_line}({best_ou_model_pct:.1f}%) "
        f"AH={ah_side}{best_ah_line}({best_ah_pct:.1f}%) "
        f"EU={eu_side}{best_eu_line_fmt}({best_eu_pct_val:.1f}%) "
        f"BTTS={pick_btts}({model_pct_btts:.1f}%) | best={best_mkt} edge={market_edges[best_mkt]:+.1f}%"
    )
    # Cap confidence ke 0.55 jika edge vs implied > 25%
    # Edge besar tanpa dukungan data kuat = model tidak yakin, market lebih tahu
    _EDGE_OVERCONF_THRESHOLD = 25.0
    for _mkt, _res, _edge in [
        ("over_under",     result_ou,   edge_ou),
        ("btts",           result_btts, edge_btts),
        ("asian_handicap", result_ah,   edge_ah),
        ("eu_handicap",    result_eu,   edge_eu),
    ]:
        if abs(_edge) > _EDGE_OVERCONF_THRESHOLD and _res.get("confidence", 0) > 0.55:
            logger.warning(
                f"[EdgeCap] {_mkt} edge={_edge:+.1f}% > {_EDGE_OVERCONF_THRESHOLD}% "
                f"→ confidence capped {_res['confidence']} → 0.55"
            )
            _res["confidence"] = 0.55

    # [E] Cup: confidence cap per market berdasarkan historical accuracy
    # 1x2=38%, AH=67%, O/U=62%, BTTS=62%, EU=50% → cap sesuai ceiling masing-masing
    if cup_context:
        _cup_conf_caps = {
            "1x2":            0.55,   # 38% accuracy → tidak layak di atas 0.55
            "eu_handicap":    0.60,   # 50% accuracy → max 0.60
            "over_under":     0.65,   # 62% accuracy → max 0.65
            "btts":           0.65,   # 62% accuracy → max 0.65
            # asian_handicap: 67% → tidak di-cap (biarkan natural)
        }
        for _mkt, _cap in _cup_conf_caps.items():
            _res_map = {
                "1x2": result_1x2, "eu_handicap": result_eu,
                "over_under": result_ou, "btts": result_btts,
            }
            _res = _res_map[_mkt]
            if _res.get("confidence", 0) > _cap:
                logger.info(f"[Cup-E] {_mkt} conf {_res['confidence']:.2f}→{_cap:.2f} (cup accuracy cap)")
                _res["confidence"] = _cap

    return {
        "1x2":            result_1x2,
        "btts":           result_btts,
        "over_under":     result_ou,
        "asian_handicap": result_ah,
        "eu_handicap":    result_eu,
        "best_bet":       best_bet,
        "summary":        summary,
    }


# ─── ReAct Orchestrator ───────────────────────────────────────────────────────

def _react_predict(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    market_odds: dict | None,
    home_lineup: dict | None,
    away_lineup: dict | None,
    forebet_data: dict | None,
    poisson_data: dict,
    model: str,
    league: str,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    cup_context: dict | None = None,
) -> tuple[dict, dict]:
    """
    ReAct pipeline: Turn 1 (qualitative + direction picks) → Python market selection.
    Turn 2 LLM call eliminated — all line/edge/confidence computed in Python.
    Returns (result_dict, debug_dict) or raises OllamaReActError.
    """
    messages = [{"role": "system", "content": SYSTEM_PROMPT_REACT}]

    # ── Pre-compute momentum for Turn 1 alert ──
    def _calc_mom_t1(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = round((xg_l5  - xg_pm)  / xg_pm  * 100, 1) if xg_l5  and xg_pm  and xg_pm  > 0 else None
        def_ = round((xga_pm - xga_l5) / xga_pm * 100, 1) if xga_l5 and xga_pm and xga_pm > 0 else None
        return off, def_

    _h_off, _h_def = _calc_mom_t1(home_stats)
    _a_off, _a_def = _calc_mom_t1(away_stats)

    # Inject momentum alert when divergence is strong — replaces the old Turn 2 momentum alert
    _momentum_prefix = ""
    _away_surge_t1 = (_a_off is not None and _a_off > 15 and _a_def is not None and _a_def > 15)
    _home_surge_t1 = (_h_off is not None and _h_off > 15 and _h_def is not None and _h_def > 15)
    _home_decline_t1 = (
        (_h_off is not None and _h_off < -10) or
        (_h_def is not None and _h_def < -10)
    )
    _away_decline_t1 = (
        (_a_off is not None and _a_off < -10) or
        (_a_def is not None and _a_def < -10)
    )
    _lh = poisson_data.get("lambda_home", 1.3)
    _la = poisson_data.get("lambda_away", 1.3)

    if _away_surge_t1 and _home_decline_t1:
        _la_adj = round(_la * (1 + min(0.20, (_a_off or 0) / 100)), 2)
        _lh_adj = round(_lh * (1 + max(-0.20, (_h_off or 0) / 100)), 2)
        _momentum_prefix = (
            f"\n⚠️ MOMENTUM DIVERGENCE — AWAY TEAM SURGING (READ BEFORE ANALYSIS):\n"
            f"   Away ({away_team}): Off {_a_off:+.1f}% | Def {_a_def:+.1f}% (L5 vs season)\n"
            f"   Home ({home_team}): Off {_h_off:+.1f}% | Def {_h_def:+.1f}%\n"
            f"   Season λ: Home={_lh:.2f} | Away={_la:.2f}\n"
            f"   L5-momentum-adjusted λ: Home={_lh_adj:.2f} | Away={_la_adj:.2f}\n"
            f"   → Away team is trending significantly better in BOTH attack and defense.\n"
            f"   → Despite home xG advantage, LEAN AWAY for 1X2 and AH side.\n"
            f"   → Only override if Home has a clear tactical/lineup reason to dominate.\n\n"
        )
    elif _home_surge_t1 and _away_decline_t1:
        _lh_adj = round(_lh * (1 + min(0.20, (_h_off or 0) / 100)), 2)
        _la_adj = round(_la * (1 + max(-0.20, (_a_off or 0) / 100)), 2)
        _momentum_prefix = (
            f"\n⚠️ MOMENTUM DIVERGENCE — HOME TEAM SURGING (READ BEFORE ANALYSIS):\n"
            f"   Home ({home_team}): Off {_h_off:+.1f}% | Def {_h_def:+.1f}% (L5 vs season)\n"
            f"   Away ({away_team}): Off {_a_off:+.1f}% | Def {_a_def:+.1f}%\n"
            f"   Season λ: Home={_lh:.2f} | Away={_la:.2f}\n"
            f"   L5-momentum-adjusted λ: Home={_lh_adj:.2f} | Away={_la_adj:.2f}\n"
            f"   → Home team is trending significantly better in BOTH attack and defense.\n"
            f"   → LEAN HOME for 1X2 and AH side.\n\n"
        )

    # ── Turn 1: Qualitative analysis ──
    t1_content = _build_turn1_prompt(
        home_team, away_team, home_stats, away_stats, h2h,
        home_record, away_record, home_streaks, away_streaks, league,
        home_lineup, away_lineup, home_players, away_players,
        cup_context=cup_context,
    )
    if _momentum_prefix:
        t1_content = _momentum_prefix + t1_content
        logger.info(f"[ReAct] Momentum alert injected into Turn 1 prompt")
    messages.append({"role": "user", "content": t1_content})
    logger.info("[ReAct] Turn 1/1 — qualitative analysis + direction picks...")
    t1_start = time.time()
    r1 = _ollama_client.chat(
        model=model,
        messages=messages,
        think=False,
        options={"temperature": 0.6, "top_p": 0.95, "num_predict": 1500, "num_ctx": 3072},
    )
    t1_raw = r1["message"]["content"]
    t1 = re.sub(r"<think>.*?</think>", "", t1_raw, flags=re.DOTALL).strip()
    if not t1:
        raise OllamaReActError("Turn 1 empty after stripping think block")
    messages.append({"role": "assistant", "content": t1})

    t1_elapsed = time.time() - t1_start
    logger.info(f"[ReAct] Turn 1 ✓ {t1_elapsed:.1f}s | {len(t1)} chars")
    logger.info("=" * 60)
    logger.info("[ReAct] ── TURN 1 OUTPUT (qualitative) ──")
    for line in t1.split("\n"):
        logger.info(f"  {line}")
    logger.info("=" * 60)

    # Extract Turn 1 direction picks
    t1_verdict  = _extract_turn1_verdict(t1)
    t1_1x2      = _extract_turn1_1x2(t1)
    t1_ou       = _extract_turn1_ou(t1)
    t1_ah_side  = _extract_turn1_ah(t1)
    logger.info(
        f"[ReAct] Turn 1 extracts: verdict='{t1_verdict}' "
        f"1x2='{t1_1x2}' ou='{t1_ou}' ah='{t1_ah_side}'"
    )

    # ── Python market selection (Opsi A: no Turn 2 LLM call) ──
    def _calc_mom(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = round((xg_l5  - xg_pm)  / xg_pm  * 100, 1) if xg_l5  and xg_pm  and xg_pm  > 0 else None
        def_ = round((xga_pm - xga_l5) / xga_pm * 100, 1) if xga_l5 and xga_pm and xga_pm > 0 else None
        return off, def_

    _home_off_mom, _home_def_mom = _calc_mom(home_stats)
    _away_off_mom, _away_def_mom = _calc_mom(away_stats)
    _home_xga = float(home_stats.get("xga_home_pm") or home_stats.get("xga_per_match") or 0)
    _away_xga = float(away_stats.get("xga_away_pm") or away_stats.get("xga_per_match") or 0)

    t_react_start = time.time()
    result = _python_select_markets(
        poisson_data=poisson_data,
        market_odds=market_odds,
        forebet_data=forebet_data,
        h2h=h2h,
        turn1_verdict=t1_verdict,
        home_team=home_team,
        away_team=away_team,
        turn1_1x2=t1_1x2,
        turn1_ou=t1_ou,
        turn1_ah_side=t1_ah_side,
        home_off_mom=_home_off_mom,
        home_def_mom=_home_def_mom,
        away_off_mom=_away_off_mom,
        away_def_mom=_away_def_mom,
        home_xga_pm=_home_xga,
        away_xga_pm=_away_xga,
        home_streaks=home_streaks,
        away_streaks=away_streaks,
        cup_context=cup_context,
    )

    # Inject p1x2 raw probs into 1x2 dict
    _p1x2_r = poisson_data.get("p1x2", {})
    result["1x2"]["home_prob"] = round(_p1x2_r.get("home", 0) / 100, 3)
    result["1x2"]["draw_prob"] = round(_p1x2_r.get("draw", 0) / 100, 3)
    result["1x2"]["away_prob"] = round(_p1x2_r.get("away", 0) / 100, 3)

    # Ensure best_bet.confidence matches market confidence (clamping)
    _bb_mkt = result.get("best_bet", {}).get("market")
    if _bb_mkt and _bb_mkt in result:
        result["best_bet"]["confidence"] = result[_bb_mkt].get("confidence", result["best_bet"]["confidence"])

    total = time.time() - t_react_start
    logger.info(f"[ReAct] Python markets ✓ {total:.1f}s | mode=python_select")
    logger.info("[ReAct] ── PYTHON MARKET RESULT ──")
    logger.info(f"  1X2        : {result.get('1x2', {}).get('prediction')} conf={result.get('1x2', {}).get('confidence')}")
    logger.info(f"  O/U        : {result.get('over_under', {}).get('prediction')} {result.get('over_under', {}).get('line')} conf={result.get('over_under', {}).get('confidence')}")
    logger.info(f"  AH         : {result.get('asian_handicap', {}).get('side')} {result.get('asian_handicap', {}).get('line')} conf={result.get('asian_handicap', {}).get('confidence')}")
    logger.info(f"  EU         : {result.get('eu_handicap', {}).get('side')} {result.get('eu_handicap', {}).get('line')} conf={result.get('eu_handicap', {}).get('confidence')}")
    logger.info(f"  BTTS       : {result.get('btts', {}).get('prediction')} conf={result.get('btts', {}).get('confidence')}")
    logger.info(f"  Best Bet   : {result.get('best_bet', {}).get('market')} | {result.get('best_bet', {}).get('selection')} conf={result.get('best_bet', {}).get('confidence')}")
    logger.info("=" * 60)
    return result, {"turn1": t1, "turn2": "python_computed"}


# ─── Main prediction function ─────────────────────────────────────────────────

_UEFA_COMPETITIONS = {
    "Champions League", "Europa League", "Conference League",
    "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
    "AFC Champions League Elite", "Concacaf Champions Cup",
}

def predict_match(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None = None,
    away_record: dict | None = None,
    home_streaks: dict | None = None,
    away_streaks: dict | None = None,
    market_odds: dict | None = None,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    forebet_data: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    model: str = DEFAULT_MODEL,
    match_league: str | None = None,
    cup_context: dict | None = None,
) -> dict:
    # 1. Pre-compute ensemble probabilities (Python math, tidak bergantung LLM)
    # Prioritas lambda: opponent-adjusted → venue L5 → venue season → overall L5 → overall season
    lam_home_raw = float(
        home_stats.get("adj_lambda") or
        home_stats.get("xg_home_last5") or home_stats.get("xg_home_pm") or
        home_stats.get("xg_last5")      or home_stats.get("xg_per_match") or 1.3
    )
    lam_away_raw = float(
        away_stats.get("adj_lambda") or
        away_stats.get("xg_away_last5") or away_stats.get("xg_away_pm") or
        away_stats.get("xg_last5")      or away_stats.get("xg_per_match") or 1.3
    )
    # [Cup-B] Dampen lambda untuk cup/knockout — tim lebih defensif di format eliminasi
    _DOMESTIC_CUPS = {
        "FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
        "DFB-Pokal", "Coupe de France", "U.S. Open Cup",
        "Copa do Brasil", "Supercopa de España",
    }
    if match_league in _UEFA_COMPETITIONS:
        h_src = home_stats.get("stats_source", home_stats.get("league", ""))
        a_src = away_stats.get("stats_source", away_stats.get("league", ""))
        # [C] Away team dampen lebih kuat: away team bermain lebih defensif di format knockout
        # Home: ×0.88 (sedikit lebih longgar — home advantage tetap ada)
        # Away: ×0.82 (lebih ketat — away team prioritaskan tidak kebobolan)
        _factor_home = 0.88
        _factor_away = 0.82
        if h_src != match_league:
            lam_home_raw = round(lam_home_raw * _factor_home, 3)
            logger.info(f"[Cup-B/C] λ_home ×{_factor_home} (UEFA knockout home, stats from [{h_src}])")
        if a_src != match_league:
            lam_away_raw = round(lam_away_raw * _factor_away, 3)
            logger.info(f"[Cup-B/C] λ_away ×{_factor_away} (UEFA knockout away, stats from [{a_src}])")
    elif match_league in _DOMESTIC_CUPS:
        # [C] Domestic cup: away team juga lebih defensif
        lam_home_raw = round(lam_home_raw * 0.93, 3)
        lam_away_raw = round(lam_away_raw * 0.90, 3)
        logger.info(f"[Cup-B/C] λ home×0.93 away×0.90 (domestic cup: {match_league})")
    # Apply L5 momentum blend: 70% season + 30% L5-adjusted
    lam_home = _apply_l5_momentum(
        lam_home_raw, home_stats.get("xg_home_last5"), home_stats.get("xg_home_pm")
    )
    lam_away = _apply_l5_momentum(
        lam_away_raw, away_stats.get("xg_away_last5"), away_stats.get("xg_away_pm")
    )
    if lam_home != lam_home_raw or lam_away != lam_away_raw:
        logger.info(
            f"[L5Momentum] λ home {lam_home_raw:.3f}→{lam_home:.3f} | "
            f"λ away {lam_away_raw:.3f}→{lam_away:.3f}"
        )
    # Variance untuk NB: venue-specific fallback ke overall
    var_home = home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")
    var_away = away_stats.get("var_goals_away") or away_stats.get("var_goals_overall")

    _is_cup_match = bool(cup_context)
    poisson_data = _compute_ensemble_markets(lam_home, lam_away, var_home, var_away, is_cup=_is_cup_match)
    league = home_stats.get("league", "Unknown")

    p1x2 = poisson_data["p1x2"]
    logger.info(
        f"[Ensemble] {poisson_data['model_used']} | λ={lam_home}/{lam_away} "
        f"| 1X2={p1x2['home']}%/{p1x2['draw']}%/{p1x2['away']}% "
        f"| BTTS={poisson_data['p_btts']['yes']}%"
    )

    # 2. ReAct 2-turn pipeline
    use_react = True

    if use_react:
      try:
        result, debug = _react_predict(
            home_team=home_team,
            away_team=away_team,
            home_stats=home_stats,
            away_stats=away_stats,
            h2h=h2h,
            home_record=home_record,
            away_record=away_record,
            home_streaks=home_streaks,
            away_streaks=away_streaks,
            market_odds=market_odds,
            home_lineup=home_lineup,
            away_lineup=away_lineup,
            forebet_data=forebet_data,
            poisson_data=poisson_data,
            model=model,
            league=league,
            home_players=home_players,
            away_players=away_players,
            cup_context=cup_context,
        )
        # Inject poisson probs into 1x2 if new format didn't include them
        if "1x2" in result and result["1x2"].get("home_prob") is None:
            p1x2 = poisson_data.get("p1x2", {})
            result["1x2"]["home_prob"] = round(p1x2.get("home", 0) / 100, 3)
            result["1x2"]["draw_prob"] = round(p1x2.get("draw", 0) / 100, 3)
            result["1x2"]["away_prob"] = round(p1x2.get("away", 0) / 100, 3)
        result.update({
            "ollama_model":    model,
            "home_team":       home_team,
            "away_team":       away_team,
            "poisson_probs":   poisson_data,
            "react_reasoning": {"turn1": debug["turn1"], "turn2": debug.get("turn2", "")},
            "prediction_mode": "python_select",
        })
        best = result.get("best_bet", {})
        logger.info(
            f"[ReAct] ✓ Pipeline complete | best_bet={best.get('market')} {best.get('selection')} "
            f"conf={best.get('confidence')}"
        )
        return result
      except (OllamaReActError, ollama.ResponseError, Exception) as e:
        logger.warning(f"[ReAct] Failed: {e} — falling back to single-shot")

    # 3. Single-shot
    prompt = _build_prompt(
        home_team, away_team,
        home_stats, away_stats,
        h2h,
        home_record, away_record,
        home_streaks, away_streaks,
        market_odds,
        poisson_data,
        home_lineup,
        away_lineup,
        forebet_data,
        home_players,
        away_players,
    )

    # Qwen3: think=False skip think block, JSON output ~1000-1200 token cukup
    attempt_configs = [
        {"temperature": 0.6, "top_p": 0.95, "num_predict": 1500, "num_ctx": 3072},
        {"temperature": 0.3, "top_p": 0.90, "num_predict": 2500, "num_ctx": 3072},
    ]

    raw_content = ""
    last_error: Exception | None = None

    for attempt, opts in enumerate(attempt_configs, start=1):
        try:
            logger.info(f"[Single-shot] attempt {attempt}/{len(attempt_configs)} — temp={opts['temperature']} num_predict={opts['num_predict']}")
            response = _ollama_client.chat(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": prompt},
                ],
                think=False,
                options=opts,
            )

            raw_content = response["message"]["content"]

            # Cek apakah kosong sebelum parse (think block habiskan semua token)
            stripped_check = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.DOTALL).strip()
            if not stripped_check:
                logger.warning(f"[Fallback] Attempt {attempt}: model returned empty content after stripping think block — retrying")
                last_error = ValueError("Model returned empty content (think block only)")
                continue

            result = _parse_and_validate(raw_content, home_team=home_team, away_team=away_team)

            # ── Fix 3: Cap 1X2 confidence when λ gap > 1.5 ──
            _lam_h_ss = poisson_data.get("lambda_home", 0)
            _lam_a_ss = poisson_data.get("lambda_away", 0)
            if abs(_lam_h_ss - _lam_a_ss) > 1.5:
                _1x2_ss = result.get("1x2", {})
                _rc_ss = _1x2_ss.get("confidence", 0) or 0
                if _rc_ss > 0.70:
                    _1x2_ss["confidence"] = 0.70
                    logger.warning(f"[Fallback/AutoFix] 1X2 confidence capped at 0.70 (λ gap={abs(_lam_h_ss - _lam_a_ss):.2f})")

            result["ollama_model"]    = model
            result["home_team"]       = home_team
            result["away_team"]       = away_team
            result["poisson_probs"]   = poisson_data
            result["prediction_mode"] = "single_shot"
            return result

        except ollama.ResponseError as e:
            logger.error(f"[Fallback] Ollama API error (attempt {attempt}): {e}")
            return {"error": f"Ollama error: {e}"}
        except json.JSONDecodeError as e:
            logger.warning(f"[Fallback] Attempt {attempt}: JSON parse failed — {e} | Raw[:200]: {raw_content[:200]}")
            last_error = e
            continue
        except Exception as e:
            logger.error(f"[Fallback] Unexpected error calling Ollama (attempt {attempt}): {e}")
            last_error = e
            continue

    # Semua attempt gagal
    logger.error(f"[Fallback] All {len(attempt_configs)} attempts failed. Last error: {last_error}")
    if isinstance(last_error, json.JSONDecodeError):
        return {"error": "Model returned invalid JSON after retry"}
    return {"error": f"Prediction failed after retry: {last_error}"}


def check_ollama_connection(model: str = DEFAULT_MODEL) -> dict:
    try:
        models = _ollama_client.list()
        available = [m["name"] for m in models.get("models", [])]
        model_available = any(model in m for m in available)
        return {
            "connected": True,
            "available_models": available,
            "requested_model": model,
            "model_available": model_available,
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}


# ─── Prompt Builder ───────────────────────────────────────────────────────────

def _build_prompt(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
    home_record: dict | None,
    away_record: dict | None,
    home_streaks: dict | None,
    away_streaks: dict | None,
    market_odds: dict | None = None,
    poisson_data: dict | None = None,
    home_lineup: dict | None = None,
    away_lineup: dict | None = None,
    forebet_data: dict | None = None,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
) -> str:

    home_section    = _format_team_section(home_team, home_stats, home_record, home_streaks, "HOME")
    away_section    = _format_team_section(away_team, away_stats, away_record, away_streaks, "AWAY")
    h2h_section     = _format_h2h(home_team, away_team, h2h)
    poisson_sec     = _format_poisson_section(poisson_data, home_team, away_team) if poisson_data \
                      else "── POISSON ──\nData xG tidak tersedia."
    odds_section    = _format_odds_section(market_odds, home_team, away_team) if market_odds \
                      else "── MARKET ODDS ──\nTidak tersedia."
    lineup_section  = _format_lineup_section(home_team, away_team, home_lineup, away_lineup)
    forebet_section = _format_forebet_section(forebet_data, home_team, away_team)
    player_section  = _format_player_stats_section(
        home_players, away_players, home_team, away_team,
        home_lineup_xg=home_stats.get("lineup_xg_projection"),
        away_lineup_xg=away_stats.get("lineup_xg_projection"),
    )

    league = home_stats.get("league", "Unknown")

    return f"""Analisis pertandingan dan return JSON prediksi.

MATCH: {home_team} vs {away_team} | {league}

{home_section}

{away_section}

{lineup_section}{player_section}{h2h_section}

{poisson_sec}

{forebet_section}{odds_section}

INSTRUKSI:
1. Gunakan Poisson probabilities (tabel lengkap di atas) sebagai dasar confidence — panduan kalibrasi ada di system prompt
2. Adjust confidence berdasarkan: momentum L5, venue split stats, efficiency ratio, H2H, odds pasar
3. Pilih LINE OPTIMAL untuk tiap market (lihat tabel Poisson): O/U pilih line yang Poisson% paling jauh dari 50% → edge terbesar; AH/EU pilih yang edge vs pasar tertinggi
4. best_bet = market+line dengan edge terbesar vs implied odds; jika no odds: pilih confidence tertinggi
5. confidence di best_bet HARUS SAMA PERSIS dengan confidence market tersebut di predictions
6. Sertakan angka spesifik (xG, Poisson %, venue split) dalam reasoning
7. PENTING: Setiap market harus jadi KEY TERPISAH di level TERATAS JSON

Return HANYA JSON:
{{"summary":"2 kalimat ringkasan","1x2":{{"prediction":"Home","home_prob":0.51,"draw_prob":0.25,"away_prob":0.24,"confidence":0.68,"reasoning":"Poisson 51%+venue xG+form"}},"asian_handicap":{{"line":"-0.75","side":"Home","confidence":0.60,"reasoning":"AH Eff% -0.75→X% vs implied"}},"over_under":{{"line":"2.75","prediction":"Over","confidence":0.62,"reasoning":"AsianTtl 2.75→X% edge vs odds"}},"btts":{{"prediction":"Yes","confidence":0.65,"reasoning":"BTTS%+venue xGA"}},"eu_handicap":{{"line":"-1.5","side":"Home","confidence":0.58,"reasoning":"EU HDP -1.5→X%"}},"best_bet":{{"market":"over_under","selection":"Over 2.75","market_odds":1.85,"confidence":0.62,"stat_argument":"AsianTtl+venue xG+momentum"}}}}"""


def _pos_group(pos: str) -> str:
    """Klasifikasi posisi pemain ke GK/DEF/MID/FWD."""
    p = (pos or "").upper().strip()
    if "GK" in p:
        return "GK"
    if p.startswith("D") and "DM" not in p:
        return "DEF"
    if p.startswith("F") or p in ("ST", "CF", "SS"):
        return "FWD"
    return "MID"  # MC, ML, MR, AMC, AML, AMR, DMC, DML, DMR


def _get_venue_data(p: dict, venue: str) -> dict:
    """Parse home_stats/away_stats JSON untuk satu pemain. Return dict atau {}."""
    import json as _json
    raw = p.get("home_stats" if venue == "home" else "away_stats")
    if not raw:
        return {}
    try:
        return _json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}


def _compute_lineup_xg(players: list[dict], venue: str) -> float | None:
    """Agregasi xG lineup dari venue JSON, fallback overall. Butuh >=5 pemain berdata."""
    total, n = 0.0, 0
    for p in players:
        vd = _get_venue_data(p, venue)
        xg = (vd.get("xg") or {}).get("xg_pg") or (vd.get("summary") or {}).get("xg_pg") or p.get("xg_pg")
        if xg is not None:
            total += float(xg)
            n += 1
    return round(total, 3) if n >= 5 else None


def _compute_player_team_metrics(starters: list[dict], venue: str) -> dict:
    """
    Agregasi metrik tim dari seluruh starting XI di venue tertentu.
    Dipakai untuk:
    - lineup_xg_projection: proyeksi gol dari lineup ini
    - lineup_xg_diff: sinyal over/underperform xG musim ini (regresi)
    - lineup_def_rating: kualitas lini belakang di venue ini
    - lineup_off_rating: kualitas lini serang/tengah di venue ini
    - lineup_key_passes: total key passes lineup
    - lineup_fouled_pg: foul yang didapat (set piece danger)
    - lineup_tackles: total tackle defender (intensitas pressing)
    """
    xg_total = 0.0;  n_xg = 0
    xa_total = 0.0;  n_xa = 0
    xg_diff_total = 0.0;  n_xgd = 0
    def_ratings = [];  off_ratings = []
    kp_total = 0.0;  n_kp = 0
    bc_total = 0.0;  n_bc = 0
    tb_total = 0.0;  n_tb = 0
    drb_total = 0.0; n_drb = 0
    fouled_total = 0.0;  n_fouled = 0
    tackles_total = 0.0;  n_tackles = 0

    for p in starters:
        grp = _pos_group(p.get("position", ""))
        vd  = _get_venue_data(p, venue)

        # xG venue-specific (attack quality)
        xg = (vd.get("xg") or {}).get("xg_pg") or (vd.get("summary") or {}).get("xg_pg") or p.get("xg_pg")
        if xg is not None:
            xg_total += float(xg);  n_xg += 1

        # xA venue-specific (creative quality)
        xa = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
        if xa is not None:
            xa_total += float(xa);  n_xa += 1

        # xg_diff overall (regression signal)
        xd = p.get("xg_diff")
        if xd is not None:
            xg_diff_total += float(xd);  n_xgd += 1

        if grp == "DEF":
            dr = (vd.get("defensive") or {}).get("def_rating") or p.get("def_rating")
            if dr is not None:
                def_ratings.append(float(dr))
            tk = (vd.get("defensive") or {}).get("tackles_pg") or p.get("tackles_pg")
            if tk is not None:
                tackles_total += float(tk);  n_tackles += 1

        if grp in ("FWD", "MID"):
            or_ = (vd.get("offensive") or {}).get("off_rating") or p.get("off_rating")
            if or_ is not None:
                off_ratings.append(float(or_))

        kp = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
        if kp is not None:
            kp_total += float(kp);  n_kp += 1

        bc = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
        if bc is not None:
            bc_total += float(bc);  n_bc += 1

        # Through balls — line-breaking pass indicator
        tb = (vd.get("passing") or {}).get("through_balls_pg") or p.get("through_balls_pg")
        if tb is not None:
            tb_total += float(tb);  n_tb += 1

        # Dribbles — ball progression & press bypass
        drb = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
        if drb is not None:
            drb_total += float(drb);  n_drb += 1

        fd = (vd.get("offensive") or {}).get("fouled_pg") or p.get("fouled_pg")
        if fd is not None:
            fouled_total += float(fd);  n_fouled += 1

    return {
        "lineup_xg_projection":  round(xg_total, 3)                            if n_xg     >= 5 else None,
        "lineup_xa_projection":  round(xa_total, 3)                            if n_xa     >= 5 else None,
        "lineup_xg_diff":        round(xg_diff_total, 2)                       if n_xgd    >= 5 else None,
        "lineup_def_rating":     round(sum(def_ratings) / len(def_ratings), 2) if def_ratings else None,
        "lineup_off_rating":     round(sum(off_ratings) / len(off_ratings), 2) if off_ratings else None,
        "lineup_key_passes":     round(kp_total, 2)                            if n_kp     >= 5 else None,
        "lineup_big_chances":    round(bc_total, 2)                            if n_bc     >= 5 else None,
        "lineup_through_balls":  round(tb_total, 2)                            if n_tb     >= 5 else None,
        "lineup_dribbles":       round(drb_total, 2)                           if n_drb    >= 5 else None,
        "lineup_fouled_pg":      round(fouled_total, 2)                        if n_fouled >= 5 else None,
        "lineup_tackles":        round(tackles_total, 2)                       if n_tackles >= 2 else None,
    }


def _format_player_stats_section(
    home_players: list[dict] | None,
    away_players: list[dict] | None,
    home_team: str,
    away_team: str,
    home_lineup_xg: float | None = None,   # kept for compat, metrics computed internally
    away_lineup_xg: float | None = None,
) -> str:
    """
    Format semua starting XI per tim, dikelompokkan per posisi (GK/DEF/MID/FWD).
    Menampilkan stats venue-specific (home atau away) per pemain.
    Pemain absen ditampilkan di bawah sebagai ringkasan.
    """
    if not home_players and not away_players:
        return ""

    def _fmt_side(players: list[dict], team: str, venue: str) -> str:
        if not players:
            return f"  {team}: data tidak tersedia\n"

        starters = [p for p in players if p.get("is_starting")]
        missing  = [p for p in players if not p.get("is_starting")]
        venue_label = "@Home" if venue == "home" else "Away"

        # Team-level metrics dari starters
        metrics = _compute_player_team_metrics(starters, venue)
        lxg  = metrics.get("lineup_xg_projection")
        lxa  = metrics.get("lineup_xa_projection")
        lxgd = metrics.get("lineup_xg_diff")
        ldr  = metrics.get("lineup_def_rating")
        lor  = metrics.get("lineup_off_rating")
        lkp  = metrics.get("lineup_key_passes")
        lbc  = metrics.get("lineup_big_chances")
        ltb  = metrics.get("lineup_through_balls")
        ldrb = metrics.get("lineup_dribbles")
        lfd  = metrics.get("lineup_fouled_pg")

        # Header tim
        hparts = []
        if lxg  is not None: hparts.append(f"LineupXG({venue_label}):{lxg}/g")
        if lxa  is not None: hparts.append(f"LineupXA:{lxa}/g")
        if lxgd is not None:
            tag = "(regress!)" if lxgd > 3 else "(boost?)" if lxgd < -3 else ""
            hparts.append(f"xG_diff:{'+' if lxgd >= 0 else ''}{lxgd}{tag}")
        if ldr  is not None: hparts.append(f"DefRat:{ldr}")
        if lor  is not None: hparts.append(f"OffRat:{lor}")
        if lkp  is not None: hparts.append(f"KP:{lkp}/g")
        if lbc  is not None: hparts.append(f"BC:{lbc}/g")
        if ltb  is not None: hparts.append(f"TB:{ltb}/g")
        if ldrb is not None: hparts.append(f"Drb:{ldrb}/g")
        if lfd  is not None: hparts.append(f"FoulDrawn:{lfd}/g")
        header = f"  {team} [{venue_label}]"
        if hparts:
            header += " | " + " | ".join(hparts)
        header += ":"

        # Group starters by position
        grp_order = ["GK", "DEF", "MID", "FWD"]
        groups: dict[str, list] = {g: [] for g in grp_order}
        for p in starters:
            groups[_pos_group(p.get("position", ""))].append(p)

        lines = [header]
        for grp in grp_order:
            for i, p in enumerate(groups[grp]):
                name = (p.get("player_name") or "?")[:20]
                prefix = f"  {grp:<3} " if i == 0 else "       "
                vd = _get_venue_data(p, venue)
                parts = []

                if grp == "GK":
                    rat = p.get("home_rating" if venue == "home" else "away_rating")
                    app = p.get("home_appearances" if venue == "home" else "away_appearances")
                    if rat is not None: parts.append(f"Rat:{rat:.1f}({venue_label})")
                    if app is not None: parts.append(f"{app}app")
                    else:
                        rat_o = p.get("avg_rating")
                        if rat_o: parts.append(f"Rat:{rat_o:.1f}(ovr)")

                elif grp == "DEF":
                    dr  = (vd.get("defensive") or {}).get("def_rating") or p.get("def_rating")
                    tk  = (vd.get("defensive") or {}).get("tackles_pg") or p.get("tackles_pg")
                    it  = (vd.get("defensive") or {}).get("interceptions_pg") or p.get("interceptions_pg")
                    blk = (vd.get("defensive") or {}).get("blocks_pg") or p.get("blocks_pg")
                    clr = (vd.get("defensive") or {}).get("clearances_pg") or p.get("clearances_pg")
                    aer = p.get("aerial_won_pct") or p.get("aerial_won_pg")
                    app = p.get("home_appearances" if venue == "home" else "away_appearances")
                    if dr  is not None: parts.append(f"DefRat:{dr:.1f}({venue_label})")
                    if tk  is not None: parts.append(f"Tkl:{tk:.1f}")
                    if it  is not None: parts.append(f"Int:{it:.1f}")
                    if blk is not None: parts.append(f"Blk:{blk:.1f}")
                    if clr is not None: parts.append(f"Clr:{clr:.1f}")
                    if aer is not None: parts.append(f"Aer:{aer:.0f}{'%' if p.get('aerial_won_pct') else '/g'}")
                    if app is not None: parts.append(f"{app}app")

                elif grp == "MID":
                    rat  = p.get("home_rating" if venue == "home" else "away_rating")
                    vg   = p.get("home_goals" if venue == "home" else "away_goals")
                    app  = p.get("home_appearances" if venue == "home" else "away_appearances")
                    kp   = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
                    ast  = (vd.get("offensive") or {}).get("assists") or p.get("assists")
                    xg   = (vd.get("xg") or {}).get("xg_pg") or p.get("xg_pg")
                    xa   = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
                    bc   = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
                    tb   = (vd.get("passing") or {}).get("through_balls_pg") or p.get("through_balls_pg")
                    drb  = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
                    tv   = (vd.get("offensive") or {}).get("turnovers_pg") or p.get("turnovers_pg")
                    pr   = (vd.get("passing") or {}).get("pass_rating") or p.get("pass_rating")
                    or_  = (vd.get("offensive") or {}).get("off_rating") or p.get("off_rating")
                    if rat is not None: parts.append(f"Rat:{rat:.1f}({venue_label})")
                    if vg  is not None and app: parts.append(f"G:{vg:.0f}/{app}app")
                    if xg  is not None: parts.append(f"xG:{xg:.2f}/g")
                    if xa  is not None: parts.append(f"xA:{xa:.2f}/g")
                    if kp  is not None: parts.append(f"KP:{kp:.1f}")
                    if bc  is not None: parts.append(f"BC:{bc:.1f}")
                    if tb  is not None: parts.append(f"TB:{tb:.1f}")
                    if drb is not None: parts.append(f"Drb:{drb:.1f}")
                    if tv  is not None: parts.append(f"TO:{tv:.1f}")
                    if pr  is not None: parts.append(f"PassRat:{pr:.1f}")
                    if ast is not None: parts.append(f"Ast:{ast:.0f}")
                    if or_ is not None: parts.append(f"OffRat:{or_:.1f}")

                elif grp == "FWD":
                    xg   = (vd.get("xg") or {}).get("xg_pg") or p.get("xg_pg")
                    xa   = (vd.get("xg") or {}).get("xa_pg") or p.get("xa_pg")
                    xgps = (vd.get("xg") or {}).get("xg_per_shot") or p.get("xg_per_shot")
                    xgd  = p.get("xg_diff")
                    vg   = p.get("home_goals" if venue == "home" else "away_goals")
                    app  = p.get("home_appearances" if venue == "home" else "away_appearances")
                    kp   = (vd.get("offensive") or {}).get("key_passes_pg") or p.get("key_passes_pg")
                    bc   = (vd.get("offensive") or {}).get("big_chances_created_pg") or p.get("big_chances_created_pg")
                    drb  = (vd.get("offensive") or {}).get("dribbles_pg") or p.get("dribbles_pg")
                    disp = (vd.get("offensive") or {}).get("dispossessed_pg") or p.get("dispossessed_pg")
                    tv   = (vd.get("offensive") or {}).get("turnovers_pg") or p.get("turnovers_pg")
                    offs = p.get("offsides_pg")
                    sot  = p.get("shots_on_target_pg") or p.get("shots_pg")
                    if xg   is not None: parts.append(f"xG:{xg:.2f}/g({venue_label})")
                    if xa   is not None: parts.append(f"xA:{xa:.2f}/g")
                    if vg   is not None and app: parts.append(f"G:{vg:.0f}/{app}app")
                    if xgd  is not None: parts.append(f"xGdiff:{'+' if xgd >= 0 else ''}{xgd:.1f}")
                    if xgps is not None: parts.append(f"xG/sh:{xgps:.3f}")
                    if sot  is not None: parts.append(f"SoT:{sot:.1f}/g")
                    if kp   is not None: parts.append(f"KP:{kp:.1f}")
                    if bc   is not None: parts.append(f"BC:{bc:.1f}")
                    if drb  is not None: parts.append(f"Drb:{drb:.1f}")
                    if disp is not None: parts.append(f"Disp:{disp:.1f}")
                    if tv   is not None: parts.append(f"TO:{tv:.1f}")
                    if offs is not None: parts.append(f"Offs:{offs:.1f}/g")

                stat_str = " | ".join(parts) if parts else "data terbatas"
                lines.append(f"{prefix}{name:<20} | {stat_str}")

        # Ringkasan pemain absen — dengan kartu & offsides untuk context suspensi
        if missing:
            miss_parts = []
            for p in missing:
                n    = (p.get("player_name") or "?")[:16]
                pos  = p.get("position", "?")
                rat  = p.get("avg_rating")
                xg   = p.get("xg_pg")
                yc   = p.get("yellow_cards")
                rc   = p.get("red_cards")
                offs = p.get("offsides_pg")
                s    = f"{n}({pos}"
                if rat:  s += f" Rat:{rat:.1f}"
                if xg:   s += f" xG:{xg:.2f}/g"
                # Kartu — relevan untuk context suspensi
                if yc is not None or rc is not None:
                    s += f" K:{yc or 0}Y/{rc or 0}R"
                if offs is not None and offs > 0.5:
                    s += f" Offs:{offs:.1f}/g"
                s += ")"
                miss_parts.append(s)
            lines.append(f"  [ABSEN: {' | '.join(miss_parts)}]")

        return "\n".join(lines) + "\n"

    sections = ["── STATS PEMAIN KUNCI ──\n"]
    sections.append(_fmt_side(home_players or [], home_team, "home"))
    sections.append(_fmt_side(away_players or [], away_team, "away"))
    return "\n" + "".join(sections) + "\n"


def _format_team_section(
    team: str,
    stats: dict,
    record: dict | None,
    streaks: dict | None,
    side: str,
) -> str:
    mp     = stats.get("matches_played", "N/A")
    xg_pm  = stats.get("xg_per_match",  "N/A")
    xga_pm = stats.get("xga_per_match", "N/A")
    avg_gf = stats.get("avg_goals_for", "N/A")
    avg_ga = stats.get("avg_goals_against", "N/A")
    form   = stats.get("form", "N/A")
    xg_l5  = stats.get("xg_last5")
    xga_l5 = stats.get("xga_last5")
    gf_l5  = stats.get("goals_for_last5")
    ga_l5  = stats.get("goals_against_last5")

    position = stats.get("standing_position")
    points   = stats.get("standing_points")
    standing_str = f"#{position} ({points}pt)" if position else "N/A"

    # Offensive efficiency = Goals/xG (>1 overperform, <1 underperform)
    off_eff_str = ""
    try:
        if xg_pm and avg_gf and float(xg_pm) > 0:
            eff = round(float(avg_gf) / float(xg_pm), 2)
            off_eff_str = f" OffEff:{eff}"
    except (TypeError, ValueError):
        pass

    # Defensive efficiency = xGA/GC (>1 solid, <1 fragile)
    def_eff_str = ""
    try:
        if xga_pm and avg_ga and float(avg_ga) > 0:
            eff = round(float(xga_pm) / float(avg_ga), 2)
            def_eff_str = f" DefEff:{eff}"
    except (TypeError, ValueError):
        pass

    # Offensive momentum: (xG_L5 - xG_season) / xG_season * 100
    off_mom_str = ""
    try:
        if xg_l5 and xg_pm and float(xg_pm) > 0:
            m = round((float(xg_l5) - float(xg_pm)) / float(xg_pm) * 100, 1)
            off_mom_str = f" Off:{'+' if m >= 0 else ''}{m}%"
    except (TypeError, ValueError):
        pass

    # Defensive momentum: (xGA_season - xGA_L5) / xGA_season * 100 (positif = improving)
    def_mom_str = ""
    try:
        if xga_l5 and xga_pm and float(xga_pm) > 0:
            m = round((float(xga_pm) - float(xga_l5)) / float(xga_pm) * 100, 1)
            def_mom_str = f" Def:{'+' if m >= 0 else ''}{m}%"
    except (TypeError, ValueError):
        pass

    mom_str = f" | Momentum:{off_mom_str}{def_mom_str}" if (off_mom_str or def_mom_str) else ""

    # Last 5 compact string
    l5_str = ""
    if xg_l5:
        l5_str = (
            f"\n  Last5 : xG/M:{xg_l5} xGA/M:{xga_l5} Gol/M:{gf_l5} KC/M:{ga_l5}"
            f"{mom_str}"
        )

    # Venue split stats
    venue_str = ""
    xg_h  = stats.get("xg_home_pm");   xga_h = stats.get("xga_home_pm")
    gf_h  = stats.get("gf_home_pm");   ga_h  = stats.get("ga_home_pm")
    xg_a  = stats.get("xg_away_pm");   xga_a = stats.get("xga_away_pm")
    gf_a  = stats.get("gf_away_pm");   ga_a  = stats.get("ga_away_pm")
    xg_hl5  = stats.get("xg_home_last5"); xga_hl5 = stats.get("xga_home_last5")
    xg_al5  = stats.get("xg_away_last5"); xga_al5 = stats.get("xga_away_last5")
    if xg_h or xg_a:
        # Mark which venue stat is relevant for THIS match
        h_mark = " ◄ relevant (playing HOME)" if side == "HOME" else ""
        a_mark = " ◄ relevant (playing AWAY)" if side == "AWAY" else ""
        home_v = f"@Home xG:{xg_h} xGA:{xga_h} Gol:{gf_h} KC:{ga_h}{h_mark}"
        away_v = f"Tandang xG:{xg_a} xGA:{xga_a} Gol:{gf_a} KC:{ga_a}{a_mark}"
        venue_str = f"\n  Venue : {home_v} | {away_v}"
        if xg_hl5 or xg_al5:
            hl5_mark = " ◄ relevant" if side == "HOME" else ""
            al5_mark = " ◄ relevant" if side == "AWAY" else ""
            venue_str += f"\n  VnL5  : @Home xG:{xg_hl5} xGA:{xga_hl5}{hl5_mark} | Tandang xG:{xg_al5} xGA:{xga_al5}{al5_mark}"

    # PPDA (pressing intensity — makin kecil makin agresif, <9 high press)
    ppda = stats.get("ppda")
    ppda_str = f" | PPDA:{ppda}" if ppda else ""

    # Rest days (lintas kompetisi)
    rest_days = stats.get("rest_days")
    rest_comp = stats.get("rest_last_competition")
    if rest_days is not None:
        rest_str = f" | Rest:{rest_days}d({rest_comp})" if rest_comp else f" | Rest:{rest_days}d"
    else:
        rest_str = ""

    # Venue-specific form (kandang vs tandang terpisah)
    form_home = stats.get("form_home")
    form_away = stats.get("form_away")
    venue_form_str = ""
    if form_home or form_away:
        venue_form_str = f"\n  VForm : @Home:{form_home or 'N/A'} | Tandang:{form_away or 'N/A'}"

    # Clean sheet %
    cs_overall = stats.get("cs_pct_overall")
    cs_home    = stats.get("cs_pct_home")
    cs_away    = stats.get("cs_pct_away")
    cs_str = ""
    if cs_overall is not None:
        cs_str = f"\n  CS%   : Overall:{cs_overall}% | @Home:{cs_home}% | Tandang:{cs_away}%"

    # Match statistics averages (dari Sofascore MatchStatistics)
    ms_poss     = stats.get("ms_avg_possession")
    ms_shots    = stats.get("ms_avg_shots")
    ms_sot      = stats.get("ms_avg_sot")
    ms_corners  = stats.get("ms_avg_corners")
    ms_pass_acc = stats.get("ms_avg_pass_acc")
    ms_yellow   = stats.get("ms_avg_yellow")
    ms_red      = stats.get("ms_avg_red")
    ms_str = ""
    if any(x is not None for x in [ms_poss, ms_shots, ms_sot, ms_corners,
                                    ms_pass_acc, ms_yellow, ms_red]):
        ms_str = (
            f"\n  MStats: Poss:{ms_poss}% Shots:{ms_shots}(SoT:{ms_sot}) "
            f"Corners:{ms_corners} Pass%:{ms_pass_acc}"
        )
        if ms_yellow is not None or ms_red is not None:
            ms_str += f" | Kartu:{ms_yellow}Y/{ms_red}R/M"

    stats_source = stats.get("stats_source")
    stats_src_str = f" [stats:{stats_source}]" if stats_source and stats_source != stats.get("league") else ""

    lines = [
        f"[{side}: {team}] Klasemen:{standing_str} | Main:{mp} | Form:{form}{rest_str}{stats_src_str}",
        f"  Season: xG/M:{xg_pm} xGA/M:{xga_pm} Gol/M:{avg_gf} KC/M:{avg_ga}"
        f"{off_eff_str}{def_eff_str}{ppda_str}",
    ]
    if l5_str:
        lines.append(l5_str)
    if venue_str:
        lines.append(venue_str)
    if venue_form_str:
        lines.append(venue_form_str)
    if ms_str:
        lines.append(ms_str)

    # Sofascore extended stats (dari scraper baru)
    bc_c    = stats.get("big_chances_created_pm")
    bc_m    = stats.get("big_chances_missed_pm")
    kp      = stats.get("key_passes_pm")
    pass_pct= stats.get("accurate_passes_pct")
    tack    = stats.get("tackles_pm")
    inter   = stats.get("interceptions_pm")
    clr     = stats.get("clearances_pm")
    fouls   = stats.get("fouls_pm")
    drb     = stats.get("dribbles_pm")
    cs_pct  = stats.get("clean_sheet_pct")
    sc_xg   = stats.get("sc_xg_per_match")
    sc_xga  = stats.get("sc_xga_per_match")

    # sc_* extended fields for new sections
    sc_big_ch_pm = stats.get("sc_big_chances_pm")
    sc_fk_pm     = stats.get("sc_free_kicks_pm")
    sc_sot_off   = stats.get("sc_shots_off_target_pm")
    sc_blk       = stats.get("sc_blocked_shots_pm")
    sc_in_box_g  = stats.get("sc_goals_inside_box")
    sc_out_box_g = stats.get("sc_goals_outside_box")
    sc_in_box_s  = stats.get("sc_shots_inside_box")
    sc_out_box_s = stats.get("sc_shots_outside_box")
    sc_headed    = stats.get("sc_headed_goals")
    sc_right     = stats.get("sc_right_foot_goals")
    sc_left      = stats.get("sc_left_foot_goals")
    sc_pen_g     = stats.get("sc_penalty_goals")
    sc_pen_t     = stats.get("sc_penalties_taken")
    sc_pen_comm  = stats.get("sc_penalties_committed")
    sc_pen_gc    = stats.get("sc_penalty_goals_conceded")
    sc_fk_g      = stats.get("sc_free_kick_goals")
    sc_fb_g      = stats.get("sc_fast_break_goals")
    sc_fb        = stats.get("sc_fast_breaks")
    sc_wood      = stats.get("sc_hit_woodwork")
    sc_opp_pass  = stats.get("sc_opp_half_passes_pm")
    sc_opp_pct   = stats.get("sc_opp_half_passes_pct")
    sc_own_pass  = stats.get("sc_own_half_passes_pm")
    sc_own_pct   = stats.get("sc_own_half_passes_pct")
    sc_long_pm   = stats.get("sc_long_balls_pm")
    sc_long_pct  = stats.get("sc_long_balls_pct")
    sc_cross_pm  = stats.get("sc_crosses_pm")
    sc_cross_pct = stats.get("sc_crosses_pct")
    sc_saves     = stats.get("sc_saves_pm")
    sc_ball_rec  = stats.get("sc_ball_recovery_pm")
    sc_err_shot  = stats.get("sc_errors_leading_to_shot")
    sc_err_goal  = stats.get("sc_errors_leading_to_goal")
    sc_clf_line  = stats.get("sc_clearances_off_line")
    sc_last_man  = stats.get("sc_last_man_tackles")
    sc_aerial_pct    = stats.get("sc_aerial_duels_won_pct")
    sc_ground_pct    = stats.get("sc_ground_duels_won_pct")
    sc_offside   = stats.get("sc_offsides_pm")
    sc_poss_lost = stats.get("sc_possession_lost_pm")
    sc_duel_pct  = stats.get("sc_duels_won_pct")
    sc_rating    = stats.get("sc_avg_rating")
    sc_assists   = stats.get("sc_assists_pm")
    avg_yellow   = stats.get("avg_yellow_cards")
    avg_red      = stats.get("avg_red_cards")
    var_h        = stats.get("var_goals_home")
    var_a        = stats.get("var_goals_away")
    var_ovr      = stats.get("var_goals_overall")

    sofa_attack = ""
    if any(x is not None for x in [bc_c, bc_m, sc_big_ch_pm, kp, pass_pct, drb,
                                    sc_sot_off, sc_blk, sc_in_box_s, sc_out_box_s,
                                    sc_fk_pm]):
        sofa_attack = (
            f"\n  Attack: BigChance:{bc_c}(miss:{bc_m})"
        )
        # Total BC per match (berbeda dari created — mencakup semua peluang emas)
        if sc_big_ch_pm is not None:
            sofa_attack += f"(total:{sc_big_ch_pm}/M)"
        sofa_attack += f" KeyPass:{kp} Pass%:{pass_pct} Dribble:{drb}"
        if sc_fk_pm is not None:
            sofa_attack += f" FK/M:{sc_fk_pm}"
        if sc_sot_off is not None or sc_blk is not None:
            sofa_attack += f" ShotOff:{sc_sot_off} Blocked:{sc_blk}"
        # Shot quality: inside/outside box ratio
        if sc_in_box_s is not None and sc_out_box_s is not None:
            total_s = sc_in_box_s + sc_out_box_s
            if total_s > 0:
                sofa_attack += (
                    f" | ShotQual: InBox:{round(sc_in_box_s/total_s*100,1)}%"
                    f"({sc_in_box_s}/M) OutBox:{round(sc_out_box_s/total_s*100,1)}%"
                )

    # Section: Gol (scoring pattern)
    sofa_gol = ""
    _gol_fields = [sc_in_box_g, sc_out_box_g, sc_headed, sc_right, sc_left,
                   sc_pen_g, sc_pen_t, sc_fk_g, sc_fb_g, sc_wood]
    if any(x is not None for x in _gol_fields):
        parts_gol = []
        if sc_in_box_g is not None and sc_out_box_g is not None:
            total_g = sc_in_box_g + sc_out_box_g
            if total_g > 0:
                parts_gol.append(f"DlmKotak:{round(sc_in_box_g/total_g*100,1)}%|LuarKotak:{round(sc_out_box_g/total_g*100,1)}%")
        total_g_type = (sc_headed or 0) + (sc_right or 0) + (sc_left or 0)
        if total_g_type > 0:
            if sc_headed is not None:
                parts_gol.append(f"Kepala:{round(sc_headed/total_g_type*100,1)}%")
            if sc_right is not None:
                parts_gol.append(f"KakiKn:{round(sc_right/total_g_type*100,1)}%")
            if sc_left is not None:
                parts_gol.append(f"KakiKi:{round(sc_left/total_g_type*100,1)}%")
        if sc_pen_g is not None:
            parts_gol.append(f"Penalti:{sc_pen_g}gol/{sc_pen_t}pk")
        if sc_fk_g is not None:
            parts_gol.append(f"FreKick:{sc_fk_g}")
        # Fast break: tampilkan konversi jika total tersedia
        if sc_fb_g is not None:
            if sc_fb is not None and sc_fb > 0:
                parts_gol.append(f"FastBreak:{sc_fb_g}gol/{sc_fb}({round(sc_fb_g/sc_fb*100,1)}%)")
            else:
                parts_gol.append(f"FastBreak:{sc_fb_g}")
        if sc_wood is not None:
            parts_gol.append(f"Woodwork:{sc_wood}x")
        sofa_gol = "\n  Gol   : " + " | ".join(parts_gol)

    # Section: Pass (umpan) — own half + opp half + long + cross
    sofa_pass = ""
    if any(x is not None for x in [sc_own_pass, sc_opp_pass, sc_long_pm, sc_cross_pm]):
        parts_pass = []
        if sc_own_pass is not None:
            parts_pass.append(f"OwnHalf:{sc_own_pass}/M({sc_own_pct}%)")
        if sc_opp_pass is not None:
            parts_pass.append(f"OppHalf:{sc_opp_pass}/M({sc_opp_pct}%)")
        if sc_long_pm is not None:
            parts_pass.append(f"LongBall:{sc_long_pm}/M({sc_long_pct}%)")
        if sc_cross_pm is not None:
            parts_pass.append(f"Cross:{sc_cross_pm}/M({sc_cross_pct}%)")
        sofa_pass = "\n  Pass  : " + " | ".join(parts_pass)

    sofa_defend = ""
    if any(x is not None for x in [tack, inter, clr, fouls, cs_pct,
                                    sc_saves, sc_ball_rec, sc_err_goal, sc_err_shot,
                                    sc_aerial_pct, sc_offside, sc_poss_lost,
                                    sc_pen_comm, sc_clf_line, sc_last_man]):
        sofa_defend = (
            f"\n  Defend: Tackles:{tack} Intercept:{inter} Clear:{clr} "
            f"Fouls:{fouls} CS%:{cs_pct}"
        )
        extras = []
        if sc_saves is not None:
            extras.append(f"Saves:{sc_saves}/M")
        if sc_ball_rec is not None:
            extras.append(f"BallRec:{sc_ball_rec}/M")
        if sc_err_goal is not None or sc_err_shot is not None:
            extras.append(f"ErrGoal:{sc_err_goal}|ErrShot:{sc_err_shot}")
        if sc_pen_comm is not None:
            pen_str = f"PenComm:{sc_pen_comm}"
            if sc_pen_gc is not None:
                pen_str += f"({sc_pen_gc}conceded)"
            extras.append(pen_str)
        if sc_clf_line is not None:
            extras.append(f"ClearLine:{sc_clf_line}")
        if sc_last_man is not None:
            extras.append(f"LastManTkl:{sc_last_man}")
        if sc_aerial_pct is not None:
            extras.append(f"Aerial:{sc_aerial_pct}%")
        if sc_offside is not None:
            extras.append(f"Offside:{sc_offside}/M")
        if sc_poss_lost is not None:
            extras.append(f"PossLost:{sc_poss_lost}/M")
        if extras:
            sofa_defend += " | " + " ".join(extras)

    sofa_xg = ""
    if sc_xg or sc_xga:
        sofa_xg = f"\n  SofaXG: xG/M:{sc_xg} xGA/M:{sc_xga}"

    # Variance goals (untuk context overdispersion — NB vs Poisson)
    sofa_var = ""
    if any(x is not None for x in [var_h, var_a, var_ovr]):
        _venue_var = var_h if side == "HOME" else var_a
        sofa_var = f"\n  Var   : Goals(venue):{_venue_var} | Overall:{var_ovr}"

    # Section: Duel & Meta (rating, assist, kartu)
    sofa_duel = ""
    if any(x is not None for x in [sc_duel_pct, sc_ground_pct, sc_aerial_pct,
                                    sc_poss_lost, sc_offside, sc_rating,
                                    sc_assists, avg_yellow, avg_red]):
        parts_duel = []
        if sc_duel_pct is not None or sc_aerial_pct is not None or sc_ground_pct is not None:
            parts_duel.append(
                f"Duel  : Won:{sc_duel_pct}% | Ground:{sc_ground_pct}% | Aerial:{sc_aerial_pct}%"
            )
        meta = []
        if sc_rating is not None:
            meta.append(f"Rating:{sc_rating}")
        if sc_assists is not None:
            meta.append(f"Assist/M:{sc_assists}")
        if avg_yellow is not None or avg_red is not None:
            meta.append(f"Kartu:K:{avg_yellow}/M M:{avg_red}/M")
        if meta:
            parts_duel.append("Meta  : " + " | ".join(meta))
        sofa_duel = "\n  " + "\n  ".join(parts_duel)

    if sofa_attack:
        lines.append(sofa_attack)
    if sofa_gol:
        lines.append(sofa_gol)
    if sofa_pass:
        lines.append(sofa_pass)
    if sofa_defend:
        lines.append(sofa_defend)
    if sofa_xg:
        lines.append(sofa_xg)
    if sofa_var:
        lines.append(sofa_var)
    if sofa_duel:
        lines.append(sofa_duel)

    if record:
        overall = record.get("overall", {})
        home_r  = record.get("home", {})
        away_r  = record.get("away", {})
        lines.append(
            f"  Rekap : W{overall.get('wins',0)}D{overall.get('draws',0)}L{overall.get('losses',0)}"
            f" | Kandang:W{home_r.get('wins',0)}D{home_r.get('draws',0)}L{home_r.get('losses',0)}"
            f" | Tandang:W{away_r.get('wins',0)}D{away_r.get('draws',0)}L{away_r.get('losses',0)}"
        )

    if streaks:
        n = streaks.get("last_n", 5)
        lines.append(
            f"  Streak: Cetak {n}M:{streaks.get('scored_in_last_n','?')}/{n} | "
            f"CleanSheet {n}M:{streaks.get('clean_sheets_in_last_n','?')}/{n}"
        )
    if cs_str:
        lines.append(cs_str)

    return "\n".join(lines)


def _format_lineup_section(
    home_team: str,
    away_team: str,
    home_lineup: dict | None,
    away_lineup: dict | None,
) -> str:
    """Format lineup + pemain absen untuk prompt. Kosong jika tidak ada data."""
    if not home_lineup and not away_lineup:
        return ""

    lines = ["── LINEUP & KONDISI ──"]
    for team, lineup, side in [
        (home_team, home_lineup, "HOME"),
        (away_team, away_lineup, "AWAY"),
    ]:
        if not lineup:
            continue
        formation = lineup.get("formation") or "?"
        missing   = lineup.get("missing", [])
        starting  = lineup.get("starting", [])

        # Nama pemain starting XI (singkat)
        xi_names = ", ".join(p["name"] for p in starting[:11]) if starting else "N/A"
        lines.append(f"{side} {team} [{formation}]: {xi_names}")

        if missing:
            def _fmt_missing(p):
                kind = "inj" if "inj" in p.get("type", "").lower() else (
                    "sus" if "sus" in p.get("type", "").lower() else "doubt"
                )
                parts = []
                if p.get("goals") is not None:
                    parts.append(f"{p['goals']}G")
                if p.get("assists") is not None:
                    parts.append(f"{p['assists']}A")
                if p.get("rating") is not None:
                    parts.append(f"★{p['rating']}")
                stats_str = f" [{'/'.join(parts)}]" if parts else ""
                return f"{p['name']}({kind}{stats_str})"
            miss_str = ", ".join(_fmt_missing(p) for p in missing[:8])
            lines.append(f"  ⚠ Absen: {miss_str}")

    return "\n".join(lines) + "\n\n"


def _format_forebet_section(data: dict | None, home_team: str, away_team: str) -> str:
    """Format data Forebet untuk prompt sebagai second opinion algoritmik."""
    if not data or "prob_home" not in data:
        return ""

    ph   = data.get("prob_home", "?")
    pd   = data.get("prob_draw", "?")
    pa   = data.get("prob_away", "?")
    pred = data.get("prediction_1x2", "?")
    sc   = data.get("predicted_score", "?")
    avg  = data.get("avg_goals", "?")
    ou25 = data.get("prob_over25")
    ou15 = data.get("prob_over15")
    btts = data.get("prob_btts_yes")
    hf   = data.get("home_form", "")
    af   = data.get("away_form", "")

    lines = [
        "── FOREBET (Poisson Algoritmik, Second Opinion) ──",
        f"  1X2    : Home {ph}% | Draw {pd}% | Away {pa}%  → Pred: {pred}",
        f"  Score  : {sc}  Avg Goals: {avg}",
    ]
    ou_parts = []
    if ou15 is not None:
        ou_parts.append(f"O1.5:{ou15}%")
    if ou25 is not None:
        ou_parts.append(f"O2.5:{ou25}%")
    if ou_parts:
        lines.append(f"  O/U    : {' | '.join(ou_parts)}")
    if btts is not None:
        lines.append(f"  BTTS   : Yes {btts}%")
    if hf or af:
        lines.append(f"  Form   : {home_team}={hf or '?'}  {away_team}={af or '?'}")

    # H2H ringkasan dari Forebet
    h2h_list = data.get("h2h", [])
    if h2h_list:
        lines.append(f"  H2H ({len(h2h_list)} recent):")
        for m in h2h_list[:5]:
            lines.append(
                f"    {m.get('date','?')} {m.get('home_team','?')} "
                f"{m.get('home_score','?')}-{m.get('away_score','?')} "
                f"{m.get('away_team','?')} [{m.get('competition','?')}]"
            )

    return "\n".join(lines) + "\n\n"


def _format_poisson_section(p: dict, home_team: str, away_team: str) -> str:
    """Format hasil Poisson pre-computation untuk prompt — dasar matematis confidence."""
    lh = p["lambda_home"]
    la = p["lambda_away"]
    p1 = p["p1x2"]
    bt = p["p_btts"]

    top_str = "  ".join(
        f"{s['score']}({s['prob_pct']}%)"
        for s in p["top_scores"][:6]
    )

    def _ou_str(tbl):
        keys = ["0.5", "1.0", "1.5", "2.0", "2.5", "3.0", "3.5", "4.0", "4.5", "5.0"]
        return "  ".join(f"{k}→{tbl[k]}%" for k in keys if k in tbl)

    def _at_str(tbl):
        return "  ".join(f"{k}→{tbl[k]}%" for k in sorted(tbl))

    def _eu_str(tbl):
        keys = ["-2.0", "-1.5", "-1.0", "-0.5", "+0.0", "+0.5", "+1.0", "+1.5", "+2.0"]
        return "  ".join(f"{k}→{tbl[k]}%" for k in keys if k in tbl)

    def _ah_str(tbl):
        return "  ".join(f"{k}→{tbl[k]}%" for k in sorted(tbl, key=lambda x: float(x)))

    model_label = p.get("model_used", "Poisson")
    lines = [
        f"── ENSEMBLE MODEL: {model_label} (λ_Home={lh} [venue-specific], λ_Away={la} [venue-specific]) ──",
        f"  1X2    : Home {p1['home']}% | Draw {p1['draw']}% | Away {p1['away']}%",
        f"  BTTS   : Yes {bt['yes']}% | No {bt['no']}%",
        f"  Top skor: {top_str}",
        f"  O/U Std : {_ou_str(p['ou_table'])}",
        f"  AsianTtl: {_at_str(p['at_table'])}  ← quarter Over%",
        f"  EU HDP  : {_eu_str(p['eu_table'])}  ← P(Home win setelah HDP)",
        f"  AH Eff% : {_ah_str(p['ah_table'])}  ← P(Home eff win, quarter ball)",
    ]
    return "\n".join(lines)


def _format_h2h(home_team: str, away_team: str, h2h: list[dict]) -> str:
    lines = ["── HEAD TO HEAD (5 pertemuan terakhir) ──"]

    if not h2h:
        lines.append("  Tidak ada data H2H tersedia")
        return "\n".join(lines)

    home_wins = draw = away_wins = 0
    total_goals = []

    for match in h2h[:5]:
        date = match.get("match_date", "")
        if isinstance(date, datetime):
            date = date.strftime("%d %b %Y")

        h  = match.get("home_team", "?")
        a  = match.get("away_team", "?")
        hs = match.get("home_score")
        as_ = match.get("away_score")

        if hs is None or as_ is None:
            lines.append(f"  {date}: {h} vs {a} (skor N/A)")
            continue

        result_str = "—"
        if h == home_team:
            if hs > as_:
                result_str = f"✓ {home_team} menang"; home_wins += 1
            elif hs == as_:
                result_str = "Imbang"; draw += 1
            else:
                result_str = f"✓ {away_team} menang"; away_wins += 1
        else:
            if as_ > hs:
                result_str = f"✓ {home_team} menang"; home_wins += 1
            elif hs == as_:
                result_str = "Imbang"; draw += 1
            else:
                result_str = f"✓ {away_team} menang"; away_wins += 1

        tg = hs + as_
        total_goals.append(tg)
        lines.append(f"  {date}: {h} {hs}–{as_} {a} ({tg} gol) — {result_str}")

    avg_h2h_goals = round(sum(total_goals) / len(total_goals), 1) if total_goals else None
    over25_h2h    = sum(1 for g in total_goals if g > 2) if total_goals else 0

    lines.append(f"  Ringkasan: {home_team} {home_wins}W – {draw}D – {away_wins}W {away_team}")
    if avg_h2h_goals is not None:
        lines.append(
            f"  Avg gol H2H: {avg_h2h_goals}/match | Over 2.5: {over25_h2h}/{len(total_goals)} match"
        )

    return "\n".join(lines)


def _format_odds_section(odds: dict, home_team: str = "", away_team: str = "") -> str:
    if not odds:
        return ""

    ht = home_team or "Home"
    at = away_team or "Away"
    lines = ["── MARKET ODDS (Sofascore/bet365) ──"]
    n   = odds.get("bookmaker_count", "?")
    vig = odds.get("h2h", {}).get("vig_pct", "?")
    lines.append(f"  Sumber: Sofascore | {n} bookmaker | Vig: {vig}%")

    # ── Full-time 1X2 ──────────────────────────────────────────────────────
    if "h2h" in odds:
        h = odds["h2h"]
        lines.append(f"  1X2    : {ht} {h['home']} | Draw {h['draw']} | {at} {h['away']}")
        lines.append(
            f"  Implied: {ht} {h['implied_home']*100:.1f}% | "
            f"Draw {h['implied_draw']*100:.1f}% | "
            f"{at} {h['implied_away']*100:.1f}% (no-vig)"
        )

    # ── Double Chance ──────────────────────────────────────────────────────
    if "double_chance" in odds:
        dc    = odds["double_chance"]
        parts = []
        if "1X" in dc: parts.append(f"1X {dc['1X']}")
        if "X2" in dc: parts.append(f"X2 {dc['X2']}")
        if "12" in dc: parts.append(f"12 {dc['12']}")
        if parts:
            lines.append(f"  DC     : {' | '.join(parts)}")

    # ── Draw No Bet ────────────────────────────────────────────────────────
    if "dnb" in odds:
        d = odds["dnb"]
        lines.append(f"  DNB    : {ht} {d['home']} | {at} {d['away']}")

    # ── First Half 1X2 ────────────────────────────────────────────────────
    if "h2h_ht" in odds:
        h = odds["h2h_ht"]
        lines.append(
            f"  HT 1X2 : {ht} {h['home']} (imp {h['implied_home']*100:.1f}%) | "
            f"Draw {h['draw']} ({h['implied_draw']*100:.1f}%) | "
            f"{at} {h['away']} ({h['implied_away']*100:.1f}%)"
        )

    # ── Asian Handicap (semua line) ────────────────────────────────────────
    if "spreads_lines" in odds:
        for s in odds["spreads_lines"]:
            lv   = s["line"]
            sign = "+" if lv > 0 else ""
            lines.append(
                f"  AH{sign}{lv}  : {ht} {s['home']} (imp {s['implied_home']*100:.1f}%) | "
                f"{at} {s['away']} (imp {s['implied_away']*100:.1f}%)"
            )
    elif "spreads" in odds:
        s    = odds["spreads"]
        lv   = s.get("line") or 0
        sign = "+" if float(lv) > 0 else ""
        lines.append(
            f"  AH{sign}{lv}  : {ht} {s['home']} (imp {s['implied_home']*100:.1f}%) | "
            f"{at} {s['away']} (imp {s['implied_away']*100:.1f}%)"
        )

    # ── Goals Over/Under (semua line) ─────────────────────────────────────
    if "totals_lines" in odds:
        for t in odds["totals_lines"]:
            lines.append(
                f"  O/U{t['line']:4.1f}: Over {t['over']} (imp {t['implied_over']*100:.1f}%) | "
                f"Under {t['under']} (imp {t['implied_under']*100:.1f}%)"
            )
    elif "totals" in odds:
        t    = odds["totals"]
        line = t.get("line") or "2.5"
        lines.append(
            f"  O/U {line}: Over {t['over']} (imp {t['implied_over']*100:.1f}%) | "
            f"Under {t['under']} (imp {t['implied_under']*100:.1f}%)"
        )

    # ── BTTS ──────────────────────────────────────────────────────────────
    if "btts" in odds:
        b     = odds["btts"]
        yes_o = b.get("home_odds") or b.get("home")
        no_o  = b.get("away_odds") or b.get("away")
        if yes_o and no_o:
            imp_y = 1 / yes_o
            imp_n = 1 / no_o
            tot   = imp_y + imp_n
            lines.append(
                f"  BTTS   : Yes {yes_o} (imp {imp_y/tot*100:.1f}%) | "
                f"No {no_o} (imp {imp_n/tot*100:.1f}%)"
            )

    # ── Cards & Corners ───────────────────────────────────────────────────
    aux = []
    if "cards_ou" in odds:
        c = odds["cards_ou"]
        aux.append(f"Kartu O/U {c['line']}: Over {c['over']} | Under {c['under']}")
    if "corners_ou" in odds:
        k = odds["corners_ou"]
        aux.append(f"Sudut O/U {k['line']}: Over {k['over']} | Under {k['under']}")
    if aux:
        lines.append(f"  Spesial: {' | '.join(aux)}")

    # ── First to Score ────────────────────────────────────────────────────
    if "first_to_score" in odds:
        f    = odds["first_to_score"]
        pts  = [f"{ht} {f['home']}"]
        if f.get("away"):    pts.append(f"{at} {f['away']}")
        if f.get("no_goal"): pts.append(f"No Goal {f['no_goal']}")
        lines.append(f"  1st Gol: {' | '.join(pts)}")

    lines.append(
        "\n  Bandingkan Poisson probability vs implied odds — jika selisih ≥8% → value bet."
        "\n  Jangan ikuti odds secara buta; pasar bisa mis-price, gunakan data xG sebagai acuan."
    )

    return "\n".join(lines)


def _compute_statistical_edge(
    home_team: str,
    away_team: str,
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
) -> str:
    """Deprecated — digantikan oleh Poisson section + efficiency di team section."""
    return ""


def _build_analysis_hints(
    home_stats: dict,
    away_stats: dict,
    h2h: list[dict],
) -> str:
    """Deprecated — kept untuk kompatibilitas."""
    return ""


# ─── Response Validator ───────────────────────────────────────────────────────

def _balance_brackets(text: str) -> str:
    """Append missing closing brackets/braces at end (count-based simple repair).
    Handles cases where LLM truncates output mid-object."""
    # Count only outside strings to avoid false positives from string content
    in_string = False
    escape_next = False
    open_braces = 0
    close_braces = 0
    open_brackets = 0
    close_brackets = 0
    for ch in text:
        if escape_next:
            escape_next = False
            continue
        if ch == '\\' and in_string:
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            open_braces += 1
        elif ch == '}':
            close_braces += 1
        elif ch == '[':
            open_brackets += 1
        elif ch == ']':
            close_brackets += 1
    # Append missing closings
    if open_brackets > close_brackets:
        text += ']' * (open_brackets - close_brackets)
    if open_braces > close_braces:
        text += '}' * (open_braces - close_braces)
    return text


def _fix_bracket_mismatch(raw: str) -> str:
    """Fix mismatched brackets mid-string: } where ] expected, ] where } expected.
    Model sering output ["r1","r2"} instead of ["r1","r2"] — fix in-place."""
    chars = list(raw)
    stack: list[str] = []
    in_string = False
    escape_next = False

    for i, ch in enumerate(chars):
        if escape_next:
            escape_next = False
            continue
        if ch == '\\' and in_string:
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue

        if ch == '{':
            stack.append('{')
        elif ch == '[':
            stack.append('[')
        elif ch == '}':
            if stack and stack[-1] == '[':
                chars[i] = ']'   # fix: } → ] to close array
                stack.pop()
            elif stack:
                stack.pop()
        elif ch == ']':
            if stack and stack[-1] == '{':
                chars[i] = '}'   # fix: ] → } to close object
                stack.pop()
            elif stack:
                stack.pop()

    return ''.join(chars)


def _to_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _repair_truncated_json(raw: str) -> str:
    """Close unclosed strings, arrays, and objects in truncated JSON."""
    obj_depth = 0
    arr_depth = 0
    in_string = False
    escape_next = False

    for ch in raw:
        if escape_next:
            escape_next = False
            continue
        if ch == '\\' and in_string:
            escape_next = True
            continue
        if ch == '"' and not escape_next:
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            obj_depth += 1
        elif ch == '}':
            obj_depth -= 1
        elif ch == '[':
            arr_depth += 1
        elif ch == ']':
            arr_depth -= 1

    if in_string:
        raw += '"'
    raw += ']' * max(arr_depth, 0)
    raw += '}' * max(obj_depth, 0)
    return raw


def _flatten_nested_markets(data: dict) -> dict:
    """
    Fix common LLM error: model meletakkan top-level market keys di dalam market lain.
    Contoh: eu_handicap masuk ke dalam asian_handicap (baik di top-level maupun di predictions).
    Angkat ke posisi yang benar jika belum ada.
    """
    top_keys = {"1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "best_bet", "summary"}

    def _lift_from(container: dict, dest: dict) -> bool:
        changed = False
        for market_key in list(top_keys):
            if market_key not in container or not isinstance(container[market_key], dict):
                continue
            market_data = container[market_key]
            to_lift = {k: v for k, v in list(market_data.items()) if k in top_keys and k != market_key}
            if to_lift:
                logger.warning(f"Flatten: lifting {list(to_lift.keys())} from inside '{market_key}'")
                for k, v in to_lift.items():
                    if k not in dest:
                        dest[k] = v
                    del market_data[k]
                changed = True
        return changed

    changed = _lift_from(data, data)

    # Juga flatten di dalam data["predictions"] jika ada
    preds = data.get("predictions")
    if isinstance(preds, dict):
        if _lift_from(preds, preds):
            changed = True

    if changed:
        logger.info(f"After flatten, top-level keys: {list(data.keys())}")
    return data


def _parse_and_validate(raw: str, home_team: str | None = None, away_team: str | None = None) -> dict:
    # DeepSeek-R1 menghasilkan <think>...</think> sebelum JSON — strip dulu
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    # Strip markdown code block jika ada
    raw = re.sub(r"```(?:json)?\s*", "", raw).strip()
    raw = raw.rstrip("`").strip()

    # Ekstrak JSON object — ambil dari { pertama sampai } terakhir
    # Ini handle kasus model menambah teks sebelum/sesudah JSON
    start = raw.find("{")
    end   = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start : end + 1]
    else:
        logger.error(f"No JSON object found in response. Stripped content: '{raw[:200]}'")
        raise json.JSONDecodeError("No JSON object found", raw, 0)

    # Pre-fix 0: LLM sering output {"uncertainty_factors":...} sebagai dict terpisah
    # setelah main_risks array ditutup dengan } alih-alih ].
    # Pattern: "main_risks": [...]},{"uncertainty_factors": "..." }
    # → "main_risks": [...], "uncertainty_factors": "..."
    raw = re.sub(
        r'("main_risks"\s*:\s*\[(?:[^\[\]]*)\]?)\s*\}?\s*,\s*\{\s*("uncertainty_factors"\s*:)',
        r'\1, \2',
        raw,
    )
    # Pre-fix 1: bracket mismatch mid-string (e.g. ["r1","r2"} → ["r1","r2"])
    raw = _fix_bracket_mismatch(raw)
    # Balance missing closing brackets/braces (count-based, string-aware)
    raw = _balance_brackets(raw)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as first_err:
        # Coba merge beberapa JSON object jika model output "Extra data"
        # (model kadang tutup outer {} terlalu cepat lalu lanjut dengan keys baru)
        if "Extra data" in str(first_err):
            decoder = json.JSONDecoder()
            merged: dict = {}
            pos = 0
            try:
                while pos < len(raw):
                    while pos < len(raw) and raw[pos] in ' \t\n\r,':
                        pos += 1
                    if pos >= len(raw):
                        break
                    if raw[pos] == '{':
                        obj, end_pos = decoder.raw_decode(raw, pos)
                        merged.update(obj)
                        pos = end_pos
                    else:
                        break
                if merged:
                    data = merged
                    logger.warning("JSON had extra data — merged multiple objects successfully")
                else:
                    raise first_err
            except Exception:
                repaired = _repair_truncated_json(raw)
                try:
                    data = json.loads(repaired)
                    logger.warning("JSON was repaired (truncated/malformed)")
                except json.JSONDecodeError:
                    logger.error(f"JSON repair failed. Raw snippet: {raw[:300]}")
                    raise first_err
        else:
            repaired = _repair_truncated_json(raw)
            try:
                data = json.loads(repaired)
                logger.warning("JSON was truncated — repaired successfully")
            except json.JSONDecodeError:
                logger.error(f"JSON repair failed. Raw snippet: {raw[:300]}")
                raise

    # Perbaiki struktur JSON yang salah nesting
    data = _flatten_nested_markets(data)

    # ── Fix uncertainty_factors jika model output array instead of string ──
    ra = data.get("risk_assessment")
    if isinstance(ra, dict) and isinstance(ra.get("uncertainty_factors"), list):
        ra["uncertainty_factors"] = " ".join(ra["uncertainty_factors"])

    # ── Normalize top-level markets yang pakai "pick" bukan "prediction" ──
    # (model kadang taruh markets di top level, bukan di dalam "predictions" dict)
    for _mk in ["1x2", "btts", "over_under", "asian_handicap", "eu_handicap"]:
        if _mk in data and isinstance(data[_mk], dict):
            m = data[_mk]
            if "pick" in m and "prediction" not in m:
                m["prediction"] = m["pick"]

    # ── Normalize new 2-turn format → old flat format for DB saving ──
    if "predictions" in data and isinstance(data["predictions"], dict):
        preds = data["predictions"]

        # Angkat best_bets dari dalam predictions ke top level jika model salah nesting
        if "best_bets" in preds and "best_bets" not in data:
            data["best_bets"] = preds.pop("best_bets")

        # summary: dict → string
        if isinstance(data.get("summary"), dict):
            data["summary"] = data["summary"].get("overall_narrative", "")

        # 1x2
        if "1x2" in preds and "1x2" not in data:
            p = preds["1x2"]
            data["1x2"] = {
                "prediction": p.get("pick", ""),
                "home_prob": None,
                "draw_prob": None,
                "away_prob": None,
                "confidence": p.get("confidence", 0.55),
                "reasoning": p.get("reasoning", ""),
            }

        # btts
        if "btts" in preds and "btts" not in data:
            p = preds["btts"]
            data["btts"] = {
                "prediction": p.get("pick", ""),
                "confidence": p.get("confidence", 0.55),
                "reasoning": p.get("reasoning", ""),
            }

        # over_under
        if "over_under" in preds and "over_under" not in data:
            p = preds["over_under"]
            data["over_under"] = {
                "line": p.get("line", "2.5"),
                "prediction": p.get("pick", ""),
                "confidence": p.get("confidence", 0.55),
                "reasoning": p.get("reasoning", ""),
            }

        # asian_handicap
        if "asian_handicap" in preds and "asian_handicap" not in data:
            p = preds["asian_handicap"]
            data["asian_handicap"] = {
                "line": p.get("line", "-0.5"),
                "side": p.get("side", "Home"),
                "confidence": p.get("confidence", 0.55),
                "reasoning": p.get("reasoning", ""),
            }

        # eu_handicap
        if "eu_handicap" in preds and "eu_handicap" not in data:
            p = preds["eu_handicap"]
            data["eu_handicap"] = {
                "line": p.get("line", "-0.5"),
                "side": p.get("side", "Home"),
                "confidence": p.get("confidence", 0.55),
                "reasoning": p.get("reasoning", ""),
            }

        # best_bets list → best_bet single
        if "best_bets" in data and isinstance(data["best_bets"], list) and data["best_bets"] \
                and "best_bet" not in data:
            bb = data["best_bets"][0]
            data["best_bet"] = {
                "market": bb.get("market", "1x2"),
                "selection": bb.get("selection", "N/A"),
                "market_odds": bb.get("odds"),
                "confidence": bb.get("confidence", 0.55),
                "stat_argument": bb.get("reasoning", ""),
            }

        logger.info("[Parse] Normalized new 2-turn JSON format to flat market keys")

    # Normalisasi probabilitas 1x2 agar total = 1.0
    if "1x2" in data:
        pred_1x2 = data["1x2"]
        h = _to_float(pred_1x2.get("home_prob"), 0.0)
        d = _to_float(pred_1x2.get("draw_prob"), 0.0)
        a = _to_float(pred_1x2.get("away_prob"), 0.0)
        total = h + d + a
        if total > 0 and abs(total - 1.0) > 0.05:
            data["1x2"]["home_prob"] = round(h / total, 3)
            data["1x2"]["draw_prob"] = round(d / total, 3)
            data["1x2"]["away_prob"] = round(a / total, 3)

    # ── Fix 1: Normalize 1X2 prediction team name → "Home"/"Away"/"Draw" ──
    # LLM kadang output nama tim ("Napoli") alih-alih "Home"/"Away"/"Draw"
    if "1x2" in data and isinstance(data["1x2"], dict):
        _raw_pick = (data["1x2"].get("prediction") or "").strip()
        _pick_low = _raw_pick.lower()
        if _pick_low in ("home", "1"):
            data["1x2"]["prediction"] = "Home"
        elif _pick_low in ("away", "2"):
            data["1x2"]["prediction"] = "Away"
        elif _pick_low in ("draw", "x", "tie"):
            data["1x2"]["prediction"] = "Draw"
        elif home_team and _pick_low == home_team.lower():
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Home' (team name normalization)")
            data["1x2"]["prediction"] = "Home"
        elif away_team and _pick_low == away_team.lower():
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Away' (team name normalization)")
            data["1x2"]["prediction"] = "Away"
        elif home_team and home_team.lower() in _pick_low:
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Home' (partial team name match)")
            data["1x2"]["prediction"] = "Home"
        elif away_team and away_team.lower() in _pick_low:
            logger.warning(f"[AutoFix] 1X2 prediction '{_raw_pick}' → 'Away' (partial team name match)")
            data["1x2"]["prediction"] = "Away"

    # ── Fix 5: Enforce minimum O/U line = 1.5 (Over 1.0 is trivially true) ──
    if "over_under" in data and isinstance(data["over_under"], dict):
        _ou_line_raw = str(data["over_under"].get("line", "2.5"))
        try:
            _ou_line_val = float(_ou_line_raw)
            if _ou_line_val < 1.5:
                logger.warning(f"[AutoFix] O/U line {_ou_line_val} < 1.5 → forced to 1.5")
                data["over_under"]["line"] = "1.5"
        except (ValueError, TypeError):
            pass

    # Clamp confidence ke [0.40, 0.80] — hindari over/under confident
    for key in ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]:
        if key in data and "confidence" in data[key]:
            raw_conf = _to_float(data[key]["confidence"], 0.55)
            data[key]["confidence"] = round(max(0.40, min(0.80, raw_conf)), 3)

    # Validasi best_bet field
    if "best_bet" in data and isinstance(data["best_bet"], dict):
        bb = data["best_bet"]

        # Pastikan field wajib ada
        if not bb.get("market"):
            bb["market"] = "1x2"
        if not bb.get("selection"):
            bb["selection"] = "N/A"

        # ── Normalize market name ──
        _MARKET_NORM = {
            "asian handicap": "asian_handicap",
            "eu handicap": "eu_handicap",
            "european handicap": "eu_handicap",
            "over/under": "over_under",
            "over under": "over_under",
            "both teams to score": "btts",
        }
        raw_market = (bb.get("market") or "").strip()
        bb["market"] = _MARKET_NORM.get(raw_market.lower(), raw_market.lower().replace(" ", "_"))

        # ── KRITIS: Enforce best_bet.confidence = market confidence ──
        # Ini mencegah model "naik sendiri" confidence di best_bet
        market_key = bb.get("market")
        if market_key and market_key in data and isinstance(data[market_key], dict):
            market_conf = data[market_key].get("confidence")
            if market_conf is not None:
                logger.debug(
                    f"Syncing best_bet.confidence from {bb.get('confidence')} "
                    f"→ {market_conf} ({market_key})"
                )
                bb["confidence"] = market_conf
        else:
            # Clamp jika tidak bisa sync
            if "confidence" in bb:
                bb["confidence"] = round(max(0.40, min(0.80, _to_float(bb["confidence"], 0.55))), 3)

        if "market_odds" in bb:
            bb["market_odds"] = _to_float(bb.get("market_odds"), 0.0) or None

        # ── Fix 4: Block best_bet with negative edge (LLM sometimes picks negative-EV bets) ──
        _bb_edge = bb.get("edge") or bb.get("edge_pct")
        # Also extract edge from reasoning text if no explicit edge field
        # e.g. LLM writes "edge=-20.2%" inside reasoning string
        if _bb_edge is None:
            _reasoning_text = bb.get("reasoning", "") or bb.get("stat_argument", "") or ""
            _edge_match = re.search(r'\bedge\s*[=:]\s*([+-]?\d+\.?\d*)\s*%', _reasoning_text, re.IGNORECASE)
            if _edge_match:
                _bb_edge = _edge_match.group(1)
        if _bb_edge is not None:
            _edge_val = _to_float(_bb_edge, 0.0)
            if _edge_val < 0:
                logger.warning(
                    f"[AutoFix] best_bet blocked — negative edge: {_edge_val} "
                    f"(market={bb.get('market')}, selection={bb.get('selection')})"
                )
                del data["best_bet"]

    return data
