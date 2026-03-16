import os
import ollama
import logging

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

SYSTEM_PROMPT_REACT = """You are an expert football analyst. Analyze match data and give direction picks.

TASK: Read the stats, write a SHORT analysis (max 120 words), then output exactly 3 verdict lines.

RULES:
- Use specific numbers from data (xG, form, standings) — no vague statements
- DO NOT mention Poisson, NB, Dixon-Coles, or model probabilities
- Be decisive — one clear verdict per dimension
- Favor the team with better xG at venue level + better recent form

--- FEW-SHOT EXAMPLE ---
Match: Arsenal vs Burnley | Premier League
[data provided above]

Analysis: Arsenal dominant at home (xG/M 2.31 vs Burnley away 0.82). Arsenal OffEff 1.15 — overperforming xG. Burnley away form WLLLL, conceding 2.1/M away. H2H last 4: Arsenal won 3, avg 3.5 goals — high-scoring fixture. Arsenal home xGA 0.78 vs Burnley away xG 0.82 — both can score. Momentum: Arsenal Off+12% trending up, Burnley Def−18% deteriorating. Clear home edge.

Overall assessment: Home advantage
1X2 pick: Home
AH side: Home
--- END EXAMPLE ---

Now analyze the match below. Write analysis max 120 words, then output the 3 verdict lines exactly as shown."""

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
