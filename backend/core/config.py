import os
import ollama
import logging

logger = logging.getLogger(__name__)

# Default model otomatis mengikuti LLM_PROVIDER:
#   - LLM_PROVIDER=openai  → OPENAI_MODEL (default "gpt-4o-mini")  ← DEFAULT & PRODUKSI
#   - LLM_PROVIDER=ollama  → OLLAMA_MODEL (default "qwen3.5:4b")   ← legacy, tak dipakai lagi
# Default provider = openai (2026-07-20): LLM lokal sudah TIDAK dipakai. Jalur
# Ollama sengaja dipertahankan (opt-in via LLM_PROVIDER=ollama) untuk run offline,
# tapi bukan lagi fallback diam-diam — dulu default "ollama" bikin caller yang lupa
# set env menembak host lokal yang mati dan gagal total.
# CATATAN VENDOR (2026-08-04): LLM_PROVIDER="openai" = wire format (Chat Completions
# API), BUKAN vendor asli OpenAI. Vendor sebenarnya ditentukan OPENAI_BASE_URL — kosong
# = OpenAI asli, diisi mis. "https://api.deepseek.com" = DeepSeek (OpenAI-compatible).
# Dua param yang beda antar-vendor (max_tokens vs max_completion_tokens, ada/tiadanya
# response_format json_schema strict) ditangani di backend/core/llm_provider.py via
# deteksi dialek dari base_url — JANGAN tambah nilai LLM_PROVIDER baru per-vendor.
_LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openai").lower()
if _LLM_PROVIDER == "openai":
    DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
else:
    DEFAULT_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")

# Jika OLLAMA_HOST diset di .env, pakai itu (misal: http://10.0.2.2:11434 untuk Windows host GPU)
_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
_ollama_client = ollama.Client(host=_OLLAMA_HOST)
logger.info(f"LLM provider: {_LLM_PROVIDER} | default model: {DEFAULT_MODEL} | Ollama host: {_OLLAMA_HOST}")


class OllamaReActError(Exception):
    """Raised when ReAct pipeline fails — triggers single-shot fallback."""
    pass


# ─── System Prompts ───────────────────────────────────────────────────────────

SYSTEM_PROMPT_REACT = """You are a senior football analytics researcher. Analyze match data and give direction picks.

TASK: Read the stats, write a focused analysis (max 200 words), then output exactly 4 verdict lines with SELF-REPORTED CONVICTION.

RULES:
- Ground EVERY claim in specific numbers (xG, xGA, form, standings, H2H, momentum, MissingAdj)
- This is YOUR INDEPENDENT read — no model probabilities are given to you. Form your own directional view purely from the data above (a separate statistical model is computed elsewhere; your job is to provide an independent signal, not to echo one).
- Be decisive — one clear verdict per dimension, even if close
- Weigh these signals (roughly in order): venue-split xG/xGA, recent form momentum, missing-player impact, H2H pattern, tactical matchup
- If your verdict contradicts the surface stats (e.g. the higher-xG team is your underdog), state the asymmetry that justifies it (e.g. "xGA L5 is 40% higher than season avg → defense collapsing despite good season xGA")
- For O/U lean: consider total goals from BOTH sides — missing strikers/GK, must-win context (elimination = open game), high/low-scoring H2H pattern, defensive absences, game state dynamics

CONVICTION RATING (REQUIRED on each verdict line):
- "strong"   = multiple signals align in same direction, clear statistical gap, you'd bet confidently
- "moderate" = signals mostly agree but some counter-evidence, normal backing
- "lean"     = slight edge only, could easily flip, you're not confident

Output format (4 lines, exact labels):
  1X2 pick: Home (conviction: strong)
  AH side: Home (conviction: moderate)
  O/U lean: Over (conviction: lean)

--- FEW-SHOT EXAMPLE ---
Match: Arsenal vs Burnley | Premier League
[data provided above]

Analysis: Arsenal dominant at home (xG/M 2.31 vs Burnley away 0.82) — almost 3x gap, backed by Arsenal OffEff 1.15 (overperforming xG). Burnley away form WLLLL, conceding 2.1/M away; defense deteriorating (Def-18% L5 vs season). H2H last 4: Arsenal won 3, avg 3.5 goals per game. Arsenal home xGA 0.78 vs Burnley away xG 0.82 near-parity so Burnley can score — but unlikely to keep pace. Burnley missing starting striker (out injured) reduces their threat, tilting total slightly Under. Momentum: Arsenal Off+12%, Burnley Def-18%.

Overall assessment: Home advantage
1X2 pick: Home (conviction: strong)
AH side: Home (conviction: strong)
O/U lean: Under (conviction: lean)
--- END EXAMPLE ---

Now analyze the match below. Write analysis max 200 words, then output the 4 verdict lines exactly as shown (with conviction rating on each line)."""

# Versi structured-output (Turn 1 via json_schema strict) — substansi rules sama,
# instruksi output = isi field JSON. SYSTEM_PROMPT_REACT lama tetap dipakai jalur
# legacy/fallback (regex path, reasoning models, TURN1_STRUCTURED=0).
SYSTEM_PROMPT_REACT_STRUCTURED = """You are a senior football analytics researcher. Analyze match data and give direction picks.

TASK: Read the stats, then return a JSON object with your analysis and verdicts.

RULES:
- Ground EVERY claim in specific numbers (xG, xGA, form, standings, H2H, momentum, MissingAdj)
- This is YOUR INDEPENDENT read — no model probabilities are given to you. Form your own directional view purely from the data above (a separate statistical model is computed elsewhere; your job is to provide an independent signal, not to echo one).
- Be decisive — one clear verdict per dimension, even if close
- Weigh these signals (roughly in order): venue-split xG/xGA, recent form momentum, missing-player impact, H2H pattern, tactical matchup
- If your verdict contradicts the surface stats (e.g. the higher-xG team is your underdog), state the asymmetry that justifies it (e.g. "xGA L5 is 40% higher than season avg → defense collapsing despite good season xGA")
- For ou_lean: consider total goals from BOTH sides — missing strikers/GK, must-win context (elimination = open game), high/low-scoring H2H pattern, defensive absences, game state dynamics

CONVICTION RATING (required for each conviction field):
- "strong"   = multiple signals align in same direction, clear statistical gap, you'd bet confidently
- "moderate" = signals mostly agree but some counter-evidence, normal backing
- "lean"     = slight edge only, could easily flip, you're not confident

JSON fields:
- analysis: your focused analysis, max 120 words, with specific numbers
- overall_assessment: "Home advantage" | "Close match" | "Away likely"
- pick_1x2 + conviction_1x2: match winner direction
- ah_side + conviction_ah: Asian Handicap side (margin view)
- ou_lean + conviction_ou: total goals lean

--- EXAMPLE (Arsenal vs Burnley) ---
{"analysis": "Arsenal dominant at home (xG/M 2.31 vs Burnley away 0.82) — almost 3x gap, backed by OffEff 1.15. Burnley away form WLLLL, conceding 2.1/M away; defense deteriorating (Def-18% L5). H2H last 4: Arsenal won 3, avg 3.5 goals. Burnley missing starting striker, tilting total slightly Under.", "overall_assessment": "Home advantage", "pick_1x2": "Home", "conviction_1x2": "strong", "ah_side": "Home", "conviction_ah": "strong", "ou_lean": "Under", "conviction_ou": "lean"}
--- END EXAMPLE ---

Now analyze the match below and return the JSON object."""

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
- eu_handicap: same direction rule — favorite gets negative line, underdog gets positive line, regardless of home/away. AVAILABLE LINES: +1, -1, -2 ONLY — line 0 is RETIRED (it settles identically to the 1x2 market on the same h2h quote, so it was a duplicate bet under a different label). MINIMUM PCT GATE: only select -1 line if P(win by 2+) ≥ 35%; only select -2 if P(win by 3+) ≥ 35%. Default to +1 (win or draw) if thresholds not met — never 0.
- If market odds exist: prioritize edge ≥ 7% vs implied probability

CONFLICT RESOLUTION: If qualitative factors conflict with model probabilities, state which you weight more and why.

Output ONLY valid JSON — no markdown, no preamble."""


_UEFA_COMPETITIONS = {
    "Champions League", "Europa League", "Conference League",
    "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
    "AFC Champions League Elite", "Concacaf Champions Cup",
}

_DOMESTIC_CUPS = {
    "FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
    "DFB-Pokal", "Coupe de France", "U.S. Open Cup",
    "Copa do Brasil", "Supercopa de España",
}

# Kompetisi national team — tidak ada two-leg, xG = goals proxy, sample kecil.
# Dipakai untuk: skip Cup-BTTS Leg 1 penalty, terapkan NT confidence cap.
_NT_COMPETITIONS = {
    "FIFA World Cup",
    "UEFA WC Qualifiers", "CONMEBOL WC Qualifiers", "CONCACAF WC Qualifiers",
    "AFC WC Qualifiers", "CAF WC Qualifiers",
    "UEFA Nations League", "CONCACAF Nations League",
    "FIFA Friendlies",
    "Copa America", "EURO", "Africa Cup of Nations", "AFC Asian Cup",
}

# Kompetisi single-match (bukan two-leg) — Cup-BTTS Leg 1 penalty tidak berlaku.
# Mencakup semua NT competitions + piala yang pakai format replay/neutral venue.
_SINGLE_MATCH_COMPETITIONS = _NT_COMPETITIONS | {
    "FIFA Club World Cup",
}

# ─── Model Blend Weights ───────────────────────────────────────────────────────
# GAP (Wheatcroft 2020) weight untuk O/U blend di market_service.py.
# Default 0.70: GAP lebih theoretically grounded daripada Poisson untuk O/U.
# Validasi dengan GET /api/eval/accuracy?split=test sebelum mengubah nilai ini.
# Range yang masuk akal: 0.40 (conservative) – 0.80 (full GAP trust).
GAP_WEIGHT_OU: float = float(os.getenv("GAP_WEIGHT_OU", "0.70"))

# Negative Binomial weight dalam ensemble (league matches).
# Default 0.65 — belum divalidasi secara empiris; ubah via NB_WEIGHT_LEAGUE env var.
# Cup weight selalu = 1.0 - NB_WEIGHT_LEAGUE - 0.10 (10pp lebih rendah untuk cup ketidakpastian).
# Validasi: GET /api/eval/nb-sweep?split=test
NB_WEIGHT_LEAGUE: float = float(os.getenv("NB_WEIGHT_LEAGUE", "0.65"))
NB_WEIGHT_CUP: float    = float(os.getenv("NB_WEIGHT_CUP", "0.45"))
# NT weight: between league (0.65) and cup (0.45) — WC group stage is more attacking
# than knockouts but less predictable than domestic leagues.
NB_WEIGHT_NT: float      = float(os.getenv("NB_WEIGHT_NT", "0.55"))
# Lower divisions tanpa xG quality (Championship, League One/Two, 2. Bundesliga, Serie B,
# Ligue 2, La Liga 2). NB butuh variance estimate reliable; di lower-div sample kecil +
# roster turnover bikin var_goals noisy → NB weight tinggi amplify noise alih-alih signal.
# Backtest 200-match: Poisson 1X2 solo collapse ke 50-51% di lower-div (vs 56% top-EU).
NB_WEIGHT_LOWDATA: float = float(os.getenv("NB_WEIGHT_LOWDATA", "0.45"))

# FIFA ranking national-team prior is intentionally report-only until explicitly
# enabled and wired into model calibration.
FIFA_RANKING_PRIOR_ENABLED: bool = os.getenv("FIFA_RANKING_PRIOR_ENABLED", "false").lower() in ("1", "true", "yes")
FIFA_RANKING_PRIOR_CAP: float = float(os.getenv("FIFA_RANKING_PRIOR_CAP", "0.05"))
FIFA_RANKING_LOW_DATA_CAP: float = float(os.getenv("FIFA_RANKING_LOW_DATA_CAP", "0.08"))

MATCH_HISTORY_CONTEXT_ENABLED: bool = os.getenv("MATCH_HISTORY_CONTEXT_ENABLED", "true").lower() in ("1", "true", "yes")
MANAGER_CONTEXT_ENABLED: bool = os.getenv("MANAGER_CONTEXT_ENABLED", "true").lower() in ("1", "true", "yes")
PREDICTION_RECENT_FORM_PRIOR_ENABLED: bool = os.getenv("PREDICTION_RECENT_FORM_PRIOR_ENABLED", "false").lower() in ("1", "true", "yes")
PREDICTION_H2H_PRIOR_ENABLED: bool = os.getenv("PREDICTION_H2H_PRIOR_ENABLED", "false").lower() in ("1", "true", "yes")
PREDICTION_MANAGER_PRIOR_ENABLED: bool = os.getenv("PREDICTION_MANAGER_PRIOR_ENABLED", "false").lower() in ("1", "true", "yes")
PREDICTION_VENUE_CONTEXT_PRIOR_ENABLED: bool = os.getenv("PREDICTION_VENUE_CONTEXT_PRIOR_ENABLED", "false").lower() in ("1", "true", "yes")

# Smile correction (Divos 2020 heavy-tail O/U multipliers).
# True = aktif (default). Set SMILE_CORRECTION=0 untuk disable saat validasi.
SMILE_CORRECTION: bool = os.getenv("SMILE_CORRECTION", "1") != "0"

# Dixon-Coles rho default (dipakai jika dc_rho.json belum di-fit).
# Di-fit via POST /api/dc/fit.
DC_RHO_DEFAULT: float = 0.08
DC_RHO_CUP_DEFAULT: float = 0.14
# NT rho: between league (0.08) and cup (0.14) — compromise for mixed group/knockout format.
DC_RHO_NT_DEFAULT: float = 0.11
# UEFA club rho per-competition (from 1,106 matches).
# Higher rho = stronger DC correction = FEWER draws (correction reduces low-score cells).
# UCL draw% 16.2% → high rho to push draws down. UEL 21.1% ≈ cup default. UECL 19.3%.
DC_RHO_UEFA_CLUB: dict = {
    "Champions League":  0.22,   # Very low draw rate → strong correction
    "Europa League":     0.14,   # Same as cup default
    "Conference League": 0.16,   # Between UCL and UEL
}
