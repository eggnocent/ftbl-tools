import math
import time
import ollama
import json
import logging
import os
import re
from datetime import datetime

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3.5:4b"

# Jika OLLAMA_HOST diset di .env, pakai itu (misal: http://10.0.2.2:11434 untuk Windows host GPU)
_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
_ollama_client = ollama.Client(host=_OLLAMA_HOST)
logger.info(f"Ollama client target: {_OLLAMA_HOST}")


class OllamaReActError(Exception):
    """Raised when ReAct pipeline fails — triggers single-shot fallback."""
    pass


# ─── System Prompts ───────────────────────────────────────────────────────────

SYSTEM_PROMPT_REACT = """Analis sepakbola elite. Ensemble NB+DixonColes sudah dihitung Python — gunakan sebagai anchor matematis, jangan override tanpa alasan kuat.
Confidence mapping: P≥70%→0.73-0.78 | P60-70%→0.67-0.72 | P50-60%→0.60-0.66 | P<50%→0.50-0.59 | MAX 0.80.
best_bet.confidence WAJIB SAMA dengan confidence market tersebut.
Selalu gunakan angka spesifik — hindari generalisasi tanpa data."""

SYSTEM_PROMPT = """Analis sepakbola profesional. Ensemble probabilities (NegBinomial+DixonColes atau Poisson+DixonColes) sudah dihitung Python — gunakan sebagai dasar matematis.

Confidence dari model P: P>=70%->0.73-0.78 | P60-70%->0.67-0.72 | P50-60%->0.60-0.66 | P<50%->0.50-0.59 | MAX 0.80
OffEff=Goals/xG(>1 overperform) | DefEff=xGA/GC(>1 solid) | Momentum=%(L5 vs season, +improving)
best_bet.confidence WAJIB SAMA dengan confidence market tersebut di predictions.
LINE SELECTION: over_under → pilih dari tabel O/U Std ATAU AsianTtl (e.g. "2.75") yang punya edge terbaik vs odds.
asian_handicap → pilih line dari AH Eff% (-1.75 s/d +1.75) | eu_handicap → pilih dari EU HDP (-2.5 s/d +2.5).
Jika ada odds pasar (spreads/totals), bandingkan model probability% vs implied%; pilih yang edge ≥5%.

SELF-CHECK sebelum output JSON:
1. Pastikan probabilitas home+draw+away ≈ 100%
2. confidence harus konsisten dengan selisih probabilitas (gap besar → confidence lebih tinggi)
3. Jangan ignore angka ensemble model — gunakan sebagai anchor utama
4. Jika ada kontradiksi antara stats dan form, jelaskan di reasoning
Return HANYA JSON valid."""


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
) -> dict:
    """
    Ensemble NegBinomial + Dixon-Coles (fallback ke Poisson+Dixon-Coles jika variance tidak ada).

    Weights: 65% NB + 35% Poisson jika variance tersedia, 100% Poisson jika tidak.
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
    w_nb = 0.65 if use_nb else 1.0
    w_po = 1.0 - w_nb
    ensemble = {}
    for key in poisson_matrix:
        ensemble[key] = w_po * poisson_matrix[key] + w_nb * nb_matrix[key]

    # 4. Apply Dixon-Coles correction ke low-scoring cells
    for (h, a) in list(ensemble.keys()):
        ensemble[(h, a)] *= _dixon_coles_tau(h, a, lam_home, lam_away)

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
) -> str:
    home_section = _format_team_section(home_team, home_stats, home_record, home_streaks, "HOME")
    away_section = _format_team_section(away_team, away_stats, away_record, away_streaks, "AWAY")
    h2h_section  = _format_h2h(home_team, away_team, h2h)

    return f"""MATCH: {home_team} vs {away_team} | {league}

{home_section}

{away_section}

{h2h_section}

ANALISIS KUALITATIF — jawab SETIAP poin dengan angka spesifik dari data di atas:

1. SERANGAN: Bandingkan xG/M kandang {home_team} vs xG/M tandang {away_team}. Siapa lebih tajam secara venue-specific? Apakah OffEff > 1.0 (overperform xG) atau < 1.0?

2. PERTAHANAN: Bandingkan xGA/M kandang {home_team} vs xGA/M tandang {away_team}. Siapa lebih rentan? DefEff > 1.0 berarti solid.

3. MOMENTUM L5: Lihat Off/Def momentum (% vs season). Tim mana sedang naik/turun performa? Jelaskan dengan angka momentum.

4. VENUE EDGE: Apakah {home_team} punya home advantage nyata (xG@Home >> xG@Away)? Apakah {away_team} performa tandang konsisten?

5. H2H PATTERN: Dari 5 pertemuan terakhir — dominasi siapa? Rata-rata gol dan over 2.5 rate mengindikasikan high/low scoring?

6. FORM & REKOR: Form string dan rekap W/D/L — ada tren signifikan? Siapa lebih sering cetak gol / clean sheet di 5M terakhir?

7. EDGE ASSESSMENT: Verdict kualitatif: HOME EDGE / AWAY EDGE / BALANCED, dan untuk total gol: LEAN HIGH / LEAN LOW / NEUTRAL. Sertakan alasan 1 kalimat per verdict.

Tulis analisis singkat dan tajam (max 600 kata). Gunakan angka aktual."""


def _build_turn2_prompt(
    home_team: str,
    away_team: str,
    poisson_data: dict,
    market_odds: dict | None,
    home_lineup: dict | None,
    away_lineup: dict | None,
    forebet_data: dict | None,
) -> str:
    lineup_section  = _format_lineup_section(home_team, away_team, home_lineup, away_lineup)
    poisson_sec     = _format_poisson_section(poisson_data, home_team, away_team)
    forebet_section = _format_forebet_section(forebet_data, home_team, away_team)
    odds_section    = _format_odds_section(market_odds, home_team, away_team) if market_odds else ""

    p1x2     = poisson_data.get("p1x2", {})
    p1x2_home = p1x2.get("home", "?")
    p1x2_draw = p1x2.get("draw", "?")
    p1x2_away = p1x2.get("away", "?")
    btts_yes  = poisson_data.get("p_btts", {}).get("yes", "?")

    odds_note      = "bandingkan vs implied odds" if market_odds else "tidak ada odds pasar"
    spreads_note   = "bandingkan vs implied spreads" if market_odds else "tidak ada spreads"
    forebet_note   = " Bandingkan vs Forebet BTTS." if forebet_data and forebet_data.get("prob_btts_yes") else ""
    has_lineup_str = "ada — analisis dampak absen" if (home_lineup or away_lineup) else "tidak ada"

    return f"""STEP 2: REKONSILIASI KUANTITATIF

{lineup_section}{poisson_sec}

{forebet_section}{odds_section}
Berdasarkan analisis Step 1, rekonsiliasi dengan data kuantitatif:

1. 1X2 VALIDATION: Ensemble menunjukkan Home {p1x2_home}% / Draw {p1x2_draw}% / Away {p1x2_away}%. KONSISTEN atau KONTRADIKSI dengan verdict Step 1? Jelaskan.

2. O/U LINE OPTIMAL: Dari tabel O/U Std dan AsianTtl, pilih SATU line yang paling jauh dari 50%. Sebutkan line, prob%, Std atau quarter. [{odds_note}]

3. AH LINE: Dari AH Eff% (-1.75→+1.75), pilih line terbaik. Sebutkan angkanya. [{spreads_note}]

4. EU HDP LINE: Dari EU HDP, pilih line home yang masih >50%. Sebutkan P(Home@line).

5. BTTS: Ensemble BTTS Yes={btts_yes}%. Konsisten dengan xGA profil + H2H goals?{forebet_note}

6. BEST BET: Market+selection+model prob%+edge% vs implied (atau vs 50% jika no odds).

7. LINEUP IMPACT [{has_lineup_str}]: Pemain absen kunci? Dampak ke lambda estimate?

Max 700 kata. Setiap LINE harus sebut angka aktual dari tabel."""


def _build_turn3_prompt() -> str:
    return """STEP 3: OUTPUT JSON FINAL

Berdasarkan analisis kualitatif (Step 1) dan line selection (Step 2), output JSON prediksi.

ATURAN KRITIS:
- best_bet.confidence HARUS PERSIS SAMA dengan confidence market yang dipilih
- Confidence wajib ikuti mapping: P≥70%→0.73-0.78 | P60-70%→0.67-0.72 | P50-60%→0.60-0.66 | P<50%→0.50-0.59
- Gunakan LINE yang sudah dipilih di Step 2
- reasoning HARUS sebut angka (Poisson%, xG, venue split)
- Setiap market adalah key TERPISAH di top level JSON

Return HANYA JSON valid:
{"summary":"2 kalimat ringkasan","1x2":{"prediction":"Home","home_prob":0.51,"draw_prob":0.25,"away_prob":0.24,"confidence":0.68,"reasoning":"Poisson 51%+venue xG+form"},"asian_handicap":{"line":"-0.75","side":"Home","confidence":0.60,"reasoning":"AH Eff% -0.75→X% vs implied"},"over_under":{"line":"2.75","prediction":"Over","confidence":0.62,"reasoning":"AsianTtl 2.75→X% edge vs odds"},"btts":{"prediction":"Yes","confidence":0.65,"reasoning":"BTTS%+venue xGA"},"eu_handicap":{"line":"-1.5","side":"Home","confidence":0.58,"reasoning":"EU HDP -1.5→X%"},"best_bet":{"market":"over_under","selection":"Over 2.75","market_odds":1.85,"confidence":0.62,"stat_argument":"AsianTtl+venue xG+momentum"}}"""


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
) -> tuple[dict, dict]:
    """
    ReAct multi-turn pipeline: Turn1 (qualitative) → Turn2 (quantitative) → Turn3 (JSON).
    Returns (result_dict, debug_dict) or raises OllamaReActError.
    """
    messages = [{"role": "system", "content": SYSTEM_PROMPT_REACT}]

    # DeepSeek-R1 generate <think>...</think> secara natural — di-strip di _parse_and_validate.
    # Tidak pakai think=False karena tidak didukung model ini.

    # ── Turn 1: Qualitative analysis ──
    t1_content = _build_turn1_prompt(
        home_team, away_team, home_stats, away_stats, h2h,
        home_record, away_record, home_streaks, away_streaks, league,
    )
    messages.append({"role": "user", "content": t1_content})
    logger.info(f"[ReAct] Turn 1/3 — qualitative analysis...")
    t1_start = time.time()
    r1 = _ollama_client.chat(
        model=model,
        messages=messages,
        options={"temperature": 0.6, "top_p": 0.95, "num_predict": 1500},
    )
    t1_raw = r1["message"]["content"]
    t1 = re.sub(r"<think>.*?</think>", "", t1_raw, flags=re.DOTALL).strip()
    if not t1:
        raise OllamaReActError("Turn 1 empty after stripping think block")
    messages.append({"role": "assistant", "content": t1})
    logger.info(f"[ReAct] Turn 1 ✓ {time.time()-t1_start:.1f}s | {len(t1)} chars | preview: {t1[:80].replace(chr(10),' ')!r}")

    # ── Turn 2: Quantitative reconciliation ──
    t2_content = _build_turn2_prompt(
        home_team, away_team, poisson_data, market_odds,
        home_lineup, away_lineup, forebet_data,
    )
    messages.append({"role": "user", "content": t2_content})
    logger.info(f"[ReAct] Turn 2/3 — quantitative reconciliation...")
    t2_start = time.time()
    r2 = _ollama_client.chat(
        model=model,
        messages=messages,
        options={"temperature": 0.6, "top_p": 0.95, "num_predict": 1500},
    )
    t2_raw = r2["message"]["content"]
    t2 = re.sub(r"<think>.*?</think>", "", t2_raw, flags=re.DOTALL).strip()
    if not t2:
        raise OllamaReActError("Turn 2 empty after stripping think block")
    messages.append({"role": "assistant", "content": t2})
    logger.info(f"[ReAct] Turn 2 ✓ {time.time()-t2_start:.1f}s | {len(t2)} chars | preview: {t2[:80].replace(chr(10),' ')!r}")

    # ── Turn 3: JSON output (2 attempts, messages fixed — only options change) ──
    t3_content = _build_turn3_prompt()
    messages.append({"role": "user", "content": t3_content})
    attempt_opts = [
        {"temperature": 0.4, "top_p": 0.90, "num_predict": 2500},
        {"temperature": 0.2, "top_p": 0.85, "num_predict": 3000},
    ]
    t_react_start = time.time()
    for i, opts in enumerate(attempt_opts, start=1):
        logger.info(f"[ReAct] Turn 3/3 — JSON output (attempt {i}, temp={opts['temperature']})...")
        t3_start = time.time()
        r3 = _ollama_client.chat(model=model, messages=messages, options=opts)
        t3_raw = r3["message"]["content"]
        if not t3_raw.strip():
            logger.warning(f"[ReAct] Turn 3 attempt {i}: empty response ({time.time()-t3_start:.1f}s)")
            continue
        try:
            result = _parse_and_validate(t3_raw)
            total = time.time() - t_react_start
            logger.info(f"[ReAct] Turn 3 ✓ {time.time()-t3_start:.1f}s | Pipeline complete in {total:.1f}s total")
            return result, {"turn1": t1, "turn2": t2, "turn3_raw": t3_raw}
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"[ReAct] Turn 3 attempt {i} JSON failed ({time.time()-t3_start:.1f}s): {e}")
            continue

    raise OllamaReActError("Turn 3 JSON failed after 2 attempts")


# ─── Main prediction function ─────────────────────────────────────────────────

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
    model: str = DEFAULT_MODEL,
) -> dict:
    # 1. Pre-compute ensemble probabilities (Python math, tidak bergantung LLM)
    # Prioritas lambda: venue-specific L5 → venue-specific season → overall L5 → overall season
    lam_home = float(
        home_stats.get("xg_home_last5") or home_stats.get("xg_home_pm") or
        home_stats.get("xg_last5")      or home_stats.get("xg_per_match") or 1.3
    )
    lam_away = float(
        away_stats.get("xg_away_last5") or away_stats.get("xg_away_pm") or
        away_stats.get("xg_last5")      or away_stats.get("xg_per_match") or 1.3
    )
    # Variance untuk NB: venue-specific fallback ke overall
    var_home = home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")
    var_away = away_stats.get("var_goals_away") or away_stats.get("var_goals_overall")

    poisson_data = _compute_ensemble_markets(lam_home, lam_away, var_home, var_away)
    league = home_stats.get("league", "Unknown")

    p1x2 = poisson_data["p1x2"]
    logger.info(
        f"[Ensemble] {poisson_data['model_used']} | λ={lam_home}/{lam_away} "
        f"| 1X2={p1x2['home']}%/{p1x2['draw']}%/{p1x2['away']}% "
        f"| BTTS={poisson_data['p_btts']['yes']}%"
    )

    # 2. ReAct pipeline — disabled, pakai single-shot
    use_react = False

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
        )
        result.update({
            "ollama_model":    model,
            "home_team":       home_team,
            "away_team":       away_team,
            "poisson_probs":   poisson_data,
            "react_reasoning": {"turn1": debug["turn1"], "turn2": debug["turn2"]},
            "prediction_mode": "react",
        })
        best = result.get("best_bet", {})
        logger.info(
            f"[ReAct] ✓ Pipeline complete | best_bet={best.get('market')} {best.get('selection')} "
            f"conf={best.get('confidence')}"
        )
        return result
      except (OllamaReActError, ollama.ResponseError, Exception) as e:
        logger.warning(f"[ReAct] Failed: {e} — falling back to single-shot")
    else:
        logger.info(f"[Single-shot] Model {model} tidak support ReAct — langsung single-shot")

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
    )

    # Qwen3: think=False skip think block, JSON output ~1000-1200 token cukup
    attempt_configs = [
        {"temperature": 0.6, "top_p": 0.95, "num_predict": 1500},
        {"temperature": 0.3, "top_p": 0.90, "num_predict": 2500},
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

            result = _parse_and_validate(raw_content)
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

    league = home_stats.get("league", "Unknown")

    return f"""Analisis pertandingan dan return JSON prediksi.

MATCH: {home_team} vs {away_team} | {league}

{home_section}

{away_section}

{lineup_section}{h2h_section}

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
        home_v = f"@Home xG:{xg_h} xGA:{xga_h} Gol:{gf_h} KC:{ga_h}"
        away_v = f"Tandang xG:{xg_a} xGA:{xga_a} Gol:{gf_a} KC:{ga_a}"
        venue_str = f"\n  Venue : {home_v} | {away_v}"
        if xg_hl5 or xg_al5:
            venue_str += f"\n  VnL5  : @Home xG:{xg_hl5} xGA:{xga_hl5} | Tandang xG:{xg_al5} xGA:{xga_al5}"

    lines = [
        f"[{side}: {team}] Klasemen:{standing_str} | Main:{mp} | Form:{form}",
        f"  Season: xG/M:{xg_pm} xGA/M:{xga_pm} Gol/M:{avg_gf} KC/M:{avg_ga}"
        f"{off_eff_str}{def_eff_str}",
    ]
    if l5_str:
        lines.append(l5_str)
    if venue_str:
        lines.append(venue_str)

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
            miss_str = ", ".join(
                f"{p['name']}({'inj' if 'inj' in p.get('type','').lower() else 'sus'})"
                for p in missing[:6]
            )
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

    lines = ["── MARKET ODDS (konsensus bookmaker) ──"]
    n = odds.get("bookmaker_count", "?")
    lines.append(f"  Sumber: {n} bookmaker | Vig: {odds.get('h2h', {}).get('vig_pct', '?')}%")

    if "h2h" in odds:
        h = odds["h2h"]
        lines.append(
            f"  1X2    : Home {h['home']} | Draw {h['draw']} | Away {h['away']}"
        )
        lines.append(
            f"  Implied: Home {h['implied_home']*100:.1f}% | "
            f"Draw {h['implied_draw']*100:.1f}% | "
            f"Away {h['implied_away']*100:.1f}% (no-vig)"
        )

    if "totals" in odds:
        t = odds["totals"]
        line = t.get("line") or "2.5"
        lines.append(
            f"  O/U {line}: Over {t['over']} (implied {t['implied_over']*100:.1f}%) | "
            f"Under {t['under']} (implied {t['implied_under']*100:.1f}%)"
        )

    if "spreads" in odds:
        s = odds["spreads"]
        line = s.get("line") or 0
        sign = "+" if float(line) > 0 else ""
        lines.append(
            f"  AH {sign}{line}: Home {s['home']} (implied {s['implied_home']*100:.1f}%) | "
            f"Away {s['away']} (implied {s['implied_away']*100:.1f}%)"
        )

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

def _to_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _repair_truncated_json(raw: str) -> str:
    depth = 0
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
            depth += 1
        elif ch == '}':
            depth -= 1

    if in_string:
        raw += '"'
    raw += '}' * max(depth, 0)
    return raw


def _flatten_nested_markets(data: dict) -> dict:
    """
    Fix common LLM error: model meletakkan top-level market keys di dalam market lain.
    Contoh: over_under/btts/eu_handicap/best_bet masuk ke dalam asian_handicap.
    Angkat ke top level jika belum ada.
    """
    top_keys = {"1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "best_bet", "summary"}
    changed = False

    for market_key in list(top_keys):
        if market_key not in data or not isinstance(data[market_key], dict):
            continue
        market_data = data[market_key]
        to_lift = {k: v for k, v in list(market_data.items()) if k in top_keys and k != market_key}
        if to_lift:
            logger.warning(f"Flatten: lifting {list(to_lift.keys())} from inside '{market_key}'")
            for k, v in to_lift.items():
                if k not in data:
                    data[k] = v
                del market_data[k]
            changed = True

    if changed:
        logger.info(f"After flatten, top-level keys: {list(data.keys())}")
    return data


def _parse_and_validate(raw: str) -> dict:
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

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        repaired = _repair_truncated_json(raw)
        try:
            data = json.loads(repaired)
            logger.warning("JSON was truncated — repaired successfully")
        except json.JSONDecodeError:
            logger.error(f"JSON repair failed. Raw snippet: {raw[:300]}")
            raise

    # Perbaiki struktur JSON yang salah nesting
    data = _flatten_nested_markets(data)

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

    return data
