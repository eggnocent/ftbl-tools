import os
import ollama
import logging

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
