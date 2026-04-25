import re
import time
import json
import logging

from backend.core.config import (
    _ollama_client,
    OllamaReActError,
    _LLM_PROVIDER,
    SYSTEM_PROMPT_REACT,
    SYSTEM_PROMPT,
    DEFAULT_MODEL,
    _UEFA_COMPETITIONS,
    _DOMESTIC_CUPS,
    _NT_COMPETITIONS,
)
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.math.poisson import _apply_l5_momentum
from backend.core.formatters.team import _format_team_section
from backend.core.formatters.lineup import _format_lineup_section, _format_player_stats_section
from backend.core.formatters.odds import _format_odds_section
from backend.core.formatters.h2h import _format_h2h
from backend.core.formatters.poisson import _format_poisson_section
from backend.core.formatters.ah_form import _format_ah_form_section
from backend.services.market_service import _python_select_markets
from backend.core.llm_provider import chat_stream

import ollama

logger = logging.getLogger(__name__)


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
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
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
    ah_form_section = _format_ah_form_section(home_team, away_team, home_ah_form or [], away_ah_form or [])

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
{ah_form_section}
ANALYSIS GUIDE (use numbers from data above):
1. ATTACK/DEFENSE: Compare venue-level xG/M and xGA/M. Who is sharper / more vulnerable?
2. MOMENTUM: Off/Def momentum % — who is trending up or down in last 5?
3. H2H + FORM: Who dominates recent meetings? Any clean sheet or scoring streaks?
4. KEY FACTOR: {lineup_note} Any absences or tactical mismatch that shifts the balance?

Write max 120 words using specific numbers. Then output exactly:
Overall assessment: [Home advantage / Close match / Away likely]
1X2 pick: [Home / Draw / Away]
AH side: [Home / Away]"""


def _build_turn2_prompt(
    home_team: str,
    away_team: str,
    poisson_data: dict,
    market_odds: dict | None,
    home_lineup: dict | None,
    away_lineup: dict | None,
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
    odds_section    = _format_odds_section(market_odds, home_team, away_team) if market_odds else ""

    p1x2      = poisson_data.get("p1x2", {})
    p1x2_home = p1x2.get("home", "?")
    p1x2_draw = p1x2.get("draw", "?")
    p1x2_away = p1x2.get("away", "?")
    btts_yes  = poisson_data.get("p_btts", {}).get("yes", "?")

    odds_note      = "compare vs implied odds" if market_odds else "no market odds — compare vs 50%"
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
    _ah_ordered = [k for k in [
        "-2.75", "-2.50", "-2.25", "-2.00", "-1.75", "-1.50", "-1.25", "-1.00",
        "-0.75", "-0.50", "-0.25", "+0.00",
        "+0.25", "+0.50", "+0.75", "+1.00", "+1.25", "+1.50", "+1.75", "+2.00",
        "+2.25", "+2.50", "+2.75",
    ] if k in _ah_table]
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

{_h2h_goals_warn}{_momentum_alert}{odds_section}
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
   - Favorite (higher win prob) → default EU -1 (win by 2+). Escalate to -2 ONLY if P(win by 3+) ≥ 35%.
   - Underdog → EU +1 (cover draw or lose by 1). Default: +1.
   - EU 0 only when teams are very evenly matched (P(win) < 55% AND draw prob > 20%).
   - If thresholds not met, stay at default. Escalating beyond default with low probability = near-guaranteed loss.
   MANDATORY: Your P(covers) MUST match a value from the PYTHON-VERIFIED table above. [{odds_note}]
5. BTTS: Ensemble BTTS Yes={btts_yes}%.
{_goals_calibration}   BTTS DECISION RULE (STRICT — follow exactly):
   • BTTS ≥ 65% → pick Yes (strong evidence both teams score)
   • BTTS 50–64% → pick Yes ONLY if home xGA > 1.2 AND away xGA > 1.2 simultaneously
   • BTTS < 50% → pick No. This is the default. Do NOT override without explicit justification.
   Cite: "Ensemble BTTS={btts_yes}%; home xGA=__ + away xGA=__ → [Yes/No]"{btts_drought_note}
   Cross-reference with Step 1: if Step 1 explicitly noted a scoring drought, you MUST default to BTTS No
   unless you can show Ensemble BTTS > 65% AND both xGA > 1.2 simultaneously.
6. BEST BET (MANDATORY — do NOT skip any market):
   Calculate edge = model% − implied% for ALL 5 markets and list them:
   - 1x2 [Home/Draw/Away]: model=__% vs implied=__% → edge=±__%
   - over_under [Over/Under X.X]: model=__% vs implied=__% → edge=±__%
   - asian_handicap [Side line]: model=__% vs implied=__% → edge=±__%
   - eu_handicap [Side line]: model=__% vs implied=__% → edge=±__%
   - btts [Yes/No]: model=__% vs implied=__% → edge=±__%
   Select market with HIGHEST POSITIVE edge as best_bet. Only asian_handicap, over_under, or btts may be best_bet — 1x2 and eu_handicap are EXCLUDED. Additionally, asian_handicap with line magnitude ≥ 1.00 (e.g. Home -1.00, Home -1.25, Home -1.50, Home -1.75 etc.) CANNOT be best_bet (historical win rate only 29%). A market with negative edge CANNOT be best_bet.
7. LINEUP [{has_lineup_str}]: Do key absences shift λ up or down? Estimate impact.

CONFIDENCE CALIBRATION (MANDATORY):
- Model prob ≥ 70% → 0.73-0.78 | 60-70% → 0.67-0.72 | 50-60% → 0.60-0.66 | <50% → 0.50-0.59 | MAX 0.80
- best_bets[0].confidence MUST EQUAL the corresponding predictions market confidence

AH/EU JSON rule: "side" = the team you are betting ON (Home or Away). "line" is NEGATIVE if that team is the FAVORITE, POSITIVE if that team is the UNDERDOG. Never positive for favorite, never negative for underdog.

Now output ONLY valid JSON (no markdown, no preamble, no trailing text):
{{"summary":{{"overall_narrative":"[2-sentence narrative for THIS match]","key_insight":"[key differentiator for THIS match]"}},"predictions":{{"1x2":{{"pick":"[Home/Draw/Away]","confidence":0.00,"reasoning":"[Ensemble Home=__% Draw=__% Away=__%; implied=__% → edge=±__%]"}},"btts":{{"pick":"[Yes/No]","confidence":0.00,"reasoning":"[Ensemble BTTS=__%; home xGA=__ + away xGA=__ from THIS match tables]"}},"over_under":{{"pick":"[Over/Under]","line":"[X.X]","confidence":0.00,"reasoning":"[O/U Std/AsianTtl line X.X → model=__% vs implied=__% → edge=±__%; from THIS match table]"}},"asian_handicap":{{"side":"[Home/Away]","line":"[+/-X.X]","confidence":0.00,"reasoning":"FAVORITE from Step 1 pt.10; AH Eff% P(covers)=__% vs implied=__% → edge=±__%"}},"eu_handicap":{{"side":"[Home/Away]","line":"[+/-N whole number: -2/-1/0/+1/+2]","confidence":0.00,"reasoning":"FAVORITE from Step 1 pt.10; EU P(covers)=__% vs implied=__% → edge=±__%; negative line for favorite"}}}},"best_bets":[{{"market":"[market]","selection":"[Team line]","odds":0.00,"confidence":0.00,"reasoning":"Best edge this match: model=__% vs implied=__% → edge=±__%"}}],"risk_assessment":{{"main_risks":["[risk1]","[risk2]","[risk3]"],"uncertainty_factors":"[main unknowns for THIS match]"}},"final_assessment":"[1-sentence final call for THIS match]"}}"""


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
    """Extract 1X2 pick from Turn 1. Returns 'Home'/'Away'/'Draw' or ''.
    Tries multiple patterns in priority order, falls back to Overall assessment inference.
    """
    _PATTERNS_1X2 = [
        r"1[Xx]2\s+pick\s*:\s*(\w+)",                          # primary: exact format
        r"1[Xx]2\s+(?:verdict|prediction|selection|result)\s*:\s*(\w+)",  # alt label
        r"1[Xx]2\s*[=:→\-]\s*(\w+)",                           # alt separator
        r"^1[Xx]2\s*:\s*(\w+)",                                 # line-start
    ]
    for pat in _PATTERNS_1X2:
        m = re.search(pat, t1_text, re.IGNORECASE | re.MULTILINE)
        if m:
            v = m.group(1).strip().lower()
            if v == "home":             return "Home"
            if v == "away":             return "Away"
            if v in ("draw", "x"):      return "Draw"
    # Fallback: infer dari "Overall assessment" line
    _verdict_str = _extract_turn1_verdict(t1_text)
    if _verdict_str:
        inferred = _verdict_to_1x2_pick(_verdict_str)
        if inferred:
            return inferred
    return ""


def _extract_turn1_ou(t1_text: str) -> str:
    """Extract O/U lean from Turn 1. Returns 'Over'/'Under' or ''.
    Note: Turn 1 format does not include O/U — this is a best-effort extraction.
    """
    _PATTERNS_OU = [
        r"[Oo]/[Uu]\s+lean\s*:\s*(\w+)",
        r"[Oo]/[Uu]\s*[=:→\-]\s*(\w+)",
        r"over\s*/\s*under\s+lean\s*:\s*(\w+)",
    ]
    for pat in _PATTERNS_OU:
        m = re.search(pat, t1_text, re.IGNORECASE)
        if m:
            v = m.group(1).strip().lower()
            if v == "over":  return "Over"
            if v == "under": return "Under"
    return ""


def _extract_turn1_ah(t1_text: str) -> str:
    """Extract AH side from Turn 1. Returns 'Home'/'Away' or ''."""
    _PATTERNS_AH = [
        r"AH\s+side\s*:\s*(\w+)",                              # primary: exact format
        r"AH\s*[=:→\-]\s*(\w+)",                               # alt separator
        r"asian\s+handicap\s+(?:side|pick|lean)\s*:\s*(\w+)",  # verbose label
    ]
    for pat in _PATTERNS_AH:
        m = re.search(pat, t1_text, re.IGNORECASE)
        if m:
            v = m.group(1).strip().lower()
            if v == "home":  return "Home"
            if v == "away":  return "Away"
    return ""


def _extract_turn1_conviction(t1_text: str, dimension: str) -> str:
    """Extract self-reported conviction dari verdict line.

    dimension = "1x2" atau "ah".
    Returns "strong" | "moderate" | "lean" | "" (kalau gak ada).
    Matches format: "1X2 pick: Home (conviction: strong)"
    """
    if dimension == "1x2":
        pattern = r"1[Xx]2\s+pick\s*:\s*\w+\s*\(conviction\s*:\s*(\w+)\)"
    else:  # ah
        pattern = r"AH\s+side\s*:\s*\w+\s*\(conviction\s*:\s*(\w+)\)"
    m = re.search(pattern, t1_text, re.IGNORECASE)
    if m:
        v = m.group(1).strip().lower()
        if v in ("strong", "moderate", "lean"):
            return v
    return ""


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
    poisson_data: dict,
    model: str,
    league: str,
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    cup_context: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    log_queue=None,
    use_llm_turn1: bool = True,
    match_league: str | None = None,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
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

    # ── Turn 1: Qualitative analysis (skipped when use_llm_turn1=False) ──
    if use_llm_turn1:
        t1_content = _build_turn1_prompt(
            home_team, away_team, home_stats, away_stats, h2h,
            home_record, away_record, home_streaks, away_streaks, league,
            home_lineup, away_lineup, home_players, away_players,
            cup_context=cup_context,
            home_ah_form=home_ah_form,
            away_ah_form=away_ah_form,
        )
        if _momentum_prefix:
            t1_content = _momentum_prefix + t1_content
            logger.info(f"[ReAct] Momentum alert injected into Turn 1 prompt")
        messages.append({"role": "user", "content": t1_content})
        logger.info("[ReAct] Turn 1/1 — qualitative analysis + direction picks...")
        if log_queue:
            log_queue.put(f"[ReAct] Menganalisis {home_team} vs {away_team}...\\n")
        t1_start = time.time()
        t1_raw = ""
        for _tok in chat_stream(
            model=model,
            messages=messages,
            options={"temperature": 0.1, "top_p": 0.90, "num_predict": 600, "num_ctx": 3072},
            think=False,
        ):
            t1_raw += _tok
            if log_queue:
                log_queue.put(_tok.replace("\n", "\\n"))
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
        t1_1x2_conv = _extract_turn1_conviction(t1, "1x2")
        t1_ah_conv  = _extract_turn1_conviction(t1, "ah")
    else:
        # Bypass LLM — Python pipeline runs standalone (no direction override)
        logger.info("[ReAct] Turn 1 SKIPPED (use_llm_turn1=False) — Python-only mode")
        if log_queue:
            log_queue.put(f"[Python] Mode Python-only: {home_team} vs {away_team}...\\n")
        t1 = "llm_skipped"
        t1_verdict = t1_1x2 = t1_ou = t1_ah_side = ""
        t1_1x2_conv = t1_ah_conv = ""
    logger.info(
        f"[ReAct] Turn 1 extracts: verdict='{t1_verdict}' "
        f"1x2='{t1_1x2}'({t1_1x2_conv or '-'}) ou='{t1_ou}' ah='{t1_ah_side}'({t1_ah_conv or '-'})"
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

    # Early-season: hitung total matches dari record musim ini (W+D+L)
    # Fallback ke matches_played dari TeamStats jika record kosong (mis. national team)
    _home_overall = (home_record.get("overall") or {}) if home_record else {}
    _away_overall = (away_record.get("overall") or {}) if away_record else {}
    _n_home = (
        (_home_overall.get("wins", 0) or 0)
        + (_home_overall.get("draws", 0) or 0)
        + (_home_overall.get("losses", 0) or 0)
    ) if home_record else None
    if not _n_home:
        _n_home = home_stats.get("matches_played") or None
    _n_away = (
        (_away_overall.get("wins", 0) or 0)
        + (_away_overall.get("draws", 0) or 0)
        + (_away_overall.get("losses", 0) or 0)
    ) if away_record else None
    if not _n_away:
        _n_away = away_stats.get("matches_played") or None
    # NT: record only covers one competition, but stats aggregate all NT comps.
    # Use max(record, stats.matches_played) so confidence cap reflects real data volume.
    _is_nt_local = bool(match_league and match_league in _NT_COMPETITIONS)
    if _is_nt_local:
        _mp_h = home_stats.get("matches_played") or 0
        _mp_a = away_stats.get("matches_played") or 0
        if _mp_h > (_n_home or 0):
            _n_home = _mp_h
        if _mp_a > (_n_away or 0):
            _n_away = _mp_a

    t_react_start = time.time()
    result = _python_select_markets(
        poisson_data=poisson_data,
        market_odds=market_odds,
        h2h=h2h,
        turn1_verdict=t1_verdict,
        home_team=home_team,
        away_team=away_team,
        turn1_1x2=t1_1x2,
        turn1_ou=t1_ou,
        turn1_ah_side=t1_ah_side,
        turn1_1x2_conv=t1_1x2_conv,
        turn1_ah_conv=t1_ah_conv,
        home_off_mom=_home_off_mom,
        home_def_mom=_home_def_mom,
        away_off_mom=_away_off_mom,
        away_def_mom=_away_def_mom,
        home_xga_pm=_home_xga,
        away_xga_pm=_away_xga,
        home_streaks=home_streaks,
        away_streaks=away_streaks,
        cup_context=cup_context,
        match_league=match_league or league,  # Bug A fix: use original match.league
        home_lineup=home_lineup,
        away_lineup=away_lineup,
        home_ah_form=home_ah_form,
        away_ah_form=away_ah_form,
        n_home_matches=_n_home,
        n_away_matches=_n_away,
        home_form=home_stats.get("form"),
        away_form=away_stats.get("form"),
        home_avg_shots=home_stats.get("avg_shots"),
        away_avg_shots=away_stats.get("avg_shots"),
        league_ha_ratio=league_ha_ratio,
        home_btts_rate=home_btts_rate,
        away_btts_rate=away_btts_rate,
    )

    # Inject p1x2 raw probs into 1x2 dict
    _p1x2_r = poisson_data.get("p1x2", {})
    result["1x2"]["home_prob"] = round(_p1x2_r.get("home", 0) / 100, 3)
    result["1x2"]["draw_prob"] = round(_p1x2_r.get("draw", 0) / 100, 3)
    result["1x2"]["away_prob"] = round(_p1x2_r.get("away", 0) / 100, 3)

    # Ensure best_bet.confidence matches market confidence (clamping)
    _bb_result = result.get("best_bet") or {}
    _bb_mkt = _bb_result.get("market")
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
    _bb_log = result.get("best_bet") or {}
    logger.info(f"  Best Bet   : {_bb_log.get('market') or '—'} | {_bb_log.get('selection') or '—'} conf={_bb_log.get('confidence') or '—'}")
    logger.info("=" * 60)
    mode_str = "python_only" if not use_llm_turn1 else "python_select"
    return result, {"turn1": t1, "turn2": mode_str}


# ─── Prompt Builder (single-shot fallback) ────────────────────────────────────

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

{odds_section}

INSTRUKSI:
1. Gunakan Poisson probabilities (tabel lengkap di atas) sebagai dasar confidence — panduan kalibrasi ada di system prompt
2. Adjust confidence berdasarkan: momentum L5, venue split stats, efficiency ratio, H2H, odds pasar
3. Pilih LINE OPTIMAL untuk tiap market (lihat tabel Poisson): O/U pilih line yang Poisson% paling jauh dari 50% → edge terbesar; AH/EU pilih yang edge vs pasar tertinggi
4. best_bet = market+line dengan edge terbesar vs implied odds; jika no odds: pilih confidence tertinggi. HANYA asian_handicap, over_under, atau btts yang boleh jadi best_bet — 1x2 dan eu_handicap DILARANG. asian_handicap dengan line ≥ 1.00 (misal -1.00, -1.25, -1.50, -1.75, dst.) juga DILARANG jadi best_bet (win rate historis hanya 29%).
5. confidence di best_bet HARUS SAMA PERSIS dengan confidence market tersebut di predictions
6. Sertakan angka spesifik (xG, Poisson %, venue split) dalam reasoning
7. PENTING: Setiap market harus jadi KEY TERPISAH di level TERATAS JSON

Return HANYA JSON:
{{"summary":"2 kalimat ringkasan","1x2":{{"prediction":"Home","home_prob":0.51,"draw_prob":0.25,"away_prob":0.24,"confidence":0.68,"reasoning":"Poisson 51%+venue xG+form"}},"asian_handicap":{{"line":"-0.75","side":"Home","confidence":0.60,"reasoning":"AH Eff% -0.75→X% vs implied"}},"over_under":{{"line":"2.75","prediction":"Over","confidence":0.62,"reasoning":"AsianTtl 2.75→X% edge vs odds"}},"btts":{{"prediction":"Yes","confidence":0.65,"reasoning":"BTTS%+venue xGA"}},"eu_handicap":{{"line":"-1.5","side":"Home","confidence":0.58,"reasoning":"EU HDP -1.5→X%"}},"best_bet":{{"market":"over_under","selection":"Over 2.75","market_odds":1.85,"confidence":0.62,"stat_argument":"AsianTtl+venue xG+momentum"}}}}"""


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

        # ── Fix 4a: Block 1x2 and eu_handicap as best_bet (akurasi historis rendah) ──
        _bb_excluded = {"1x2", "eu_handicap"}
        if bb.get("market") in _bb_excluded:
            logger.warning(
                f"[AutoFix] best_bet blocked — excluded market: {bb.get('market')}"
            )
            del data["best_bet"]
            bb = {}  # prevent further processing on deleted key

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
    home_players: list[dict] | None = None,
    away_players: list[dict] | None = None,
    model: str = DEFAULT_MODEL,
    match_league: str | None = None,
    cup_context: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    log_queue=None,
    use_llm_turn1: bool = True,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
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
    # [Cup-B] Dampen lambda untuk cup/knockout — per-competition calibration.
    # UCL avg 3.26 goals/match → minimal dampening. UEL 2.95, UECL 2.91 → mild.
    # Old flat ×0.88/×0.82 was too aggressive for high-scoring UEFA comps.
    _UEFA_DAMPEN = {
        "Champions League":  (0.97, 0.94),  # Almost no dampen — UCL is attacking
        "Europa League":     (0.95, 0.90),  # Mild dampen
        "Conference League": (0.93, 0.88),  # More dampen — lower quality, defensive
    }
    if match_league in _UEFA_COMPETITIONS:
        h_src = home_stats.get("stats_source", home_stats.get("league", ""))
        a_src = away_stats.get("stats_source", away_stats.get("league", ""))
        _factor_home, _factor_away = _UEFA_DAMPEN.get(match_league, (0.93, 0.88))
        if h_src != match_league:
            lam_home_raw = round(lam_home_raw * _factor_home, 3)
            logger.info(f"[Cup-B/C] λ_home ×{_factor_home} ({match_league}, stats from [{h_src}])")
        if a_src != match_league:
            lam_away_raw = round(lam_away_raw * _factor_away, 3)
            logger.info(f"[Cup-B/C] λ_away ×{_factor_away} ({match_league}, stats from [{a_src}])")
    elif match_league in _DOMESTIC_CUPS:
        # [C] Domestic cup: away team juga lebih defensif
        lam_home_raw = round(lam_home_raw * 0.93, 3)
        lam_away_raw = round(lam_away_raw * 0.90, 3)
        logger.info(f"[Cup-B/C] λ home×0.93 away×0.90 (domestic cup: {match_league})")

    # ── NT Lambda Shrinkage (Gelman & Hill 2006) ────────────────────────────────
    # Goals-as-xG proxy produces extreme lambdas (Japan 2.84, Morocco GA 0.48).
    # Shrink toward global NT mean to regularize — stronger without shots data.
    # Less shrinkage if real shots data available (better parameter quality).
    if match_league and match_league in _NT_COMPETITIONS:
        _NT_MEAN_ATK = 1.35   # Global NT average goals/match
        _NT_MEAN_DEF = 1.35   # Symmetric: avg goals conceded ≈ avg goals scored globally

        _h_has_shots = bool(home_stats.get("avg_shots"))
        _a_has_shots = bool(away_stats.get("avg_shots"))
        _shrink_h = 0.10 if _h_has_shots else 0.18
        _shrink_a = 0.10 if _a_has_shots else 0.18

        _lam_h_pre = lam_home_raw
        _lam_a_pre = lam_away_raw
        lam_home_raw = round(lam_home_raw * (1 - _shrink_h) + _NT_MEAN_ATK * _shrink_h, 3)
        lam_away_raw = round(lam_away_raw * (1 - _shrink_a) + _NT_MEAN_DEF * _shrink_a, 3)
        logger.info(
            f"[NT-Shrink] λ_home {_lam_h_pre:.2f}→{lam_home_raw:.2f} "
            f"(shrink={_shrink_h:.0%}{'✓shots' if _h_has_shots else ''}), "
            f"λ_away {_lam_a_pre:.2f}→{lam_away_raw:.2f} "
            f"(shrink={_shrink_a:.0%}{'✓shots' if _a_has_shots else ''})"
        )

    # ── Malikov & Kim (2024) Finishing Efficiency (OffEff) Correction ────────────
    # Tim memiliki persistent finishing efficiency gap hingga ±15 gol/musim vs xG.
    # Arsenal: OffEff=1.20 (+20%), Man Utd: OffEff=0.84 (-16%).
    # Formula: λ_adj = λ_raw × (avg_goals_for / xg_per_match)
    # Threshold: hanya diterapkan jika |OffEff - 1.0| > 0.05 (>5% gap, bukan noise).
    # Cap: [0.82, 1.22] agar tidak melebih-lebihkan adjustment (sesuai paper).
    # Skipped saat adj_lambda sudah ada (opponent-adjusted) — OffEff sudah tidak applicable.
    _gf_h = home_stats.get("avg_goals_for")
    _xg_h = home_stats.get("xg_per_match")
    if _gf_h and _xg_h and float(_xg_h) > 0 and not home_stats.get("adj_lambda"):
        _off_eff_h = max(0.82, min(1.22, float(_gf_h) / float(_xg_h)))
        if abs(_off_eff_h - 1.0) > 0.05:
            lam_home_raw = round(lam_home_raw * _off_eff_h, 3)
            logger.info(
                f"[OffEff] λ_home ×{_off_eff_h:.3f} "
                f"(goals={_gf_h:.2f}/xG={_xg_h:.2f}, Malikov&Kim 2024)"
            )

    _gf_a = away_stats.get("avg_goals_for")
    _xg_a = away_stats.get("xg_per_match")
    if _gf_a and _xg_a and float(_xg_a) > 0 and not away_stats.get("adj_lambda"):
        _off_eff_a = max(0.82, min(1.22, float(_gf_a) / float(_xg_a)))
        if abs(_off_eff_a - 1.0) > 0.05:
            lam_away_raw = round(lam_away_raw * _off_eff_a, 3)
            logger.info(
                f"[OffEff] λ_away ×{_off_eff_a:.3f} "
                f"(goals={_gf_a:.2f}/xG={_xg_a:.2f}, Malikov&Kim 2024)"
            )

    # Apply L5 momentum blend (league-aware)
    # Default: 70% season + 30% L5
    # PL/Serie A/La Liga (top-tier high-variance + tactical chess): 50/50
    # → captures manager changes, rotation, recent form swings (Path C)
    _high_variance_leagues = {"Premier League", "Serie A", "La Liga"}
    _l5_w = 0.50 if match_league in _high_variance_leagues else 0.30
    lam_home = _apply_l5_momentum(
        lam_home_raw, home_stats.get("xg_home_last5"), home_stats.get("xg_home_pm"),
        l5_weight=_l5_w,
    )
    lam_away = _apply_l5_momentum(
        lam_away_raw, away_stats.get("xg_away_last5"), away_stats.get("xg_away_pm"),
        l5_weight=_l5_w,
    )
    if lam_home != lam_home_raw or lam_away != lam_away_raw:
        logger.info(
            f"[L5Momentum] λ home {lam_home_raw:.3f}→{lam_home:.3f} | "
            f"λ away {lam_away_raw:.3f}→{lam_away:.3f} (l5_w={_l5_w})"
        )
    # Variance untuk NB: venue-specific fallback ke overall
    var_home = home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")
    var_away = away_stats.get("var_goals_away") or away_stats.get("var_goals_overall")

    # n_matches: minimum matches kedua tim → gate NB jika < 10 (variance tidak stabil)
    _n_mp_home = home_stats.get("matches_played") or None
    _n_mp_away = away_stats.get("matches_played") or None
    _n_min_matches = (
        min(x for x in [_n_mp_home, _n_mp_away] if x is not None)
        if any([_n_mp_home, _n_mp_away]) else None
    )

    _is_cup_match = bool(cup_context)
    _is_nt_match = bool(match_league and match_league in _NT_COMPETITIONS)
    poisson_data = _compute_ensemble_markets(
        lam_home, lam_away, var_home, var_away,
        is_cup=_is_cup_match, n_matches=_n_min_matches,
        is_nt=_is_nt_match,
        match_league=match_league,
    )
    league = home_stats.get("league", "Unknown")

    # ── GAP Over/Under Signal (Wheatcroft 2020) ──
    from backend.core.math.gap import (
        compute_gap_score, predict_ou_gap, load_gap_coeffs,
        compute_gap_btts_pressures, predict_btts_gap, load_gap_btts_coeffs,
    )
    try:
        _gap = compute_gap_score(home_stats, away_stats)
        if _gap is not None:
            # ── GAP O/U ──
            _bk_r = None
            if market_odds:
                if "totals_lines" in market_odds:
                    for _t in market_odds["totals_lines"]:
                        if abs(float(_t.get("line", 0)) - 2.5) < 0.01:
                            _bk_r = _t.get("implied_over")
                            break
                if _bk_r is None and "totals" in market_odds:
                    _t = market_odds["totals"]
                    if abs(float(_t.get("line", 0)) - 2.5) < 0.01:
                        _bk_r = _t.get("implied_over")
            _gap_ou = predict_ou_gap(_gap["gap_combined"], _bk_r, load_gap_coeffs())
            poisson_data["gap_ou_pct"] = _gap_ou
            poisson_data["gap_scores"] = _gap
            logger.info(
                f"[GAP] shots_h={_gap['shots_home_atk']} def_h={_gap['shots_home_def']} "
                f"shots_a={_gap['shots_away_atk']} def_a={_gap['shots_away_def']} "
                f"corners={_gap['gap_corners']} GAP={_gap['gap_combined']} "
                f"→ P(O2.5)={_gap_ou}%"
            )

            # ── GAP BTTS ──
            _pressures = compute_gap_btts_pressures(_gap)
            if _pressures is not None:
                _bk_btts = None
                if market_odds and "btts" in market_odds:
                    _btts_odds = market_odds["btts"]
                    _bk_btts = _btts_odds.get("implied_yes")
                _gap_btts = predict_btts_gap(
                    _pressures["home_pressure"],
                    _pressures["away_pressure"],
                    _bk_btts,
                    load_gap_btts_coeffs(),
                )
                poisson_data["gap_btts_pct"]    = _gap_btts
                poisson_data["gap_btts_pressures"] = _pressures
                logger.info(
                    f"[GAP-BTTS] home_pressure={_pressures['home_pressure']} "
                    f"away_pressure={_pressures['away_pressure']} "
                    f"→ P(BTTS Yes)={_gap_btts}%"
                )
    except Exception as _e:
        logger.warning(f"[GAP] skipped: {_e}")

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
            poisson_data=poisson_data,
            model=model,
            league=league,
            home_players=home_players,
            away_players=away_players,
            cup_context=cup_context,
            home_ah_form=home_ah_form,
            away_ah_form=away_ah_form,
            log_queue=log_queue,
            use_llm_turn1=use_llm_turn1,
            match_league=match_league,
            league_ha_ratio=league_ha_ratio,
            home_btts_rate=home_btts_rate,
            away_btts_rate=away_btts_rate,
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
            "prediction_mode": "python_only" if not use_llm_turn1 else "python_select",
        })
        best = result.get("best_bet") or {}
        logger.info(
            f"[ReAct] ✓ Pipeline complete | best_bet={best.get('market') or '—'} {best.get('selection') or ''} "
            f"conf={best.get('confidence') or '—'}"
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
        home_players,
        away_players,
    )

    # Qwen3: think=False skip think block, JSON output ~1000-1200 token cukup
    attempt_configs = [
        {"temperature": 0.4, "top_p": 0.90, "num_predict": 1600, "num_ctx": 3072},
        {"temperature": 0.3, "top_p": 0.90, "num_predict": 2000, "num_ctx": 3072},
    ]

    raw_content = ""
    last_error: Exception | None = None

    for attempt, opts in enumerate(attempt_configs, start=1):
        try:
            logger.info(f"[Single-shot] attempt {attempt}/{len(attempt_configs)} — temp={opts['temperature']} num_predict={opts['num_predict']}")
            if log_queue:
                log_queue.put(f"\\n[Single-shot attempt {attempt}] Menganalisis...\\n")
            raw_content = ""
            for _tok in chat_stream(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user",   "content": prompt},
                ],
                options=opts,
                think=False,
                response_format="json",
            ):
                raw_content += _tok
                if log_queue:
                    log_queue.put(_tok.replace("\n", "\\n"))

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

            # ── Override O/U, AH, EU dengan Python selection (sama seperti ReAct path) ──
            # Single-shot LLM memilih line dari prompt (bisa quarter/integer) → phantom edge.
            # Python selection menerapkan semua fixes (valid .5 lines, per-league baseline, dll).
            try:
                def _calc_mom_ss(stats):
                    xg_l5 = stats.get("xg_last5"); xg_pm = stats.get("xg_per_match")
                    xga_l5 = stats.get("xga_last5"); xga_pm = stats.get("xga_per_match")
                    off = round((xg_l5-xg_pm)/xg_pm*100,1) if xg_l5 and xg_pm and xg_pm>0 else None
                    def_ = round((xga_pm-xga_l5)/xga_pm*100,1) if xga_l5 and xga_pm and xga_pm>0 else None
                    return off, def_
                _ss_h_off, _ss_h_def = _calc_mom_ss(home_stats)
                _ss_a_off, _ss_a_def = _calc_mom_ss(away_stats)
                _ss_h_xga = float(home_stats.get("xga_home_pm") or home_stats.get("xga_per_match") or 0)
                _ss_a_xga = float(away_stats.get("xga_away_pm") or away_stats.get("xga_per_match") or 0)
                _ss_h_overall = (home_record.get("overall") or {}) if home_record else {}
                _ss_a_overall = (away_record.get("overall") or {}) if away_record else {}
                _ss_n_home = (
                    (_ss_h_overall.get("wins", 0) or 0)
                    + (_ss_h_overall.get("draws", 0) or 0)
                    + (_ss_h_overall.get("losses", 0) or 0)
                ) if home_record else None
                if not _ss_n_home:
                    _ss_n_home = home_stats.get("matches_played") or None
                _ss_n_away = (
                    (_ss_a_overall.get("wins", 0) or 0)
                    + (_ss_a_overall.get("draws", 0) or 0)
                    + (_ss_a_overall.get("losses", 0) or 0)
                ) if away_record else None
                if not _ss_n_away:
                    _ss_n_away = away_stats.get("matches_played") or None
                # NT: use aggregate matches_played if larger than record count
                if match_league and match_league in _NT_COMPETITIONS:
                    _mp_h_ss = home_stats.get("matches_played") or 0
                    _mp_a_ss = away_stats.get("matches_played") or 0
                    if _mp_h_ss > (_ss_n_home or 0):
                        _ss_n_home = _mp_h_ss
                    if _mp_a_ss > (_ss_n_away or 0):
                        _ss_n_away = _mp_a_ss
                # Turn 1 direction tidak tersedia di single-shot → pakai "" (Python pakai stat_fav)
                _ss_1x2 = result.get("1x2", {}).get("prediction", "")
                _ss_py = _python_select_markets(
                    poisson_data=poisson_data,
                    market_odds=market_odds,
                    h2h=h2h,
                    turn1_verdict="",
                    home_team=home_team,
                    away_team=away_team,
                    turn1_1x2=_ss_1x2,
                    turn1_ou="",
                    turn1_ah_side="",
                    home_off_mom=_ss_h_off,
                    home_def_mom=_ss_h_def,
                    away_off_mom=_ss_a_off,
                    away_def_mom=_ss_a_def,
                    home_xga_pm=_ss_h_xga,
                    away_xga_pm=_ss_a_xga,
                    home_streaks=home_streaks,
                    away_streaks=away_streaks,
                    cup_context=cup_context,
                    match_league=match_league,
                    home_lineup=home_lineup,
                    away_lineup=away_lineup,
                    home_ah_form=home_ah_form,
                    away_ah_form=away_ah_form,
                    n_home_matches=_ss_n_home,
                    n_away_matches=_ss_n_away,
                    home_form=home_stats.get("form"),
                    away_form=away_stats.get("form"),
                    home_avg_shots=home_stats.get("avg_shots"),
                    away_avg_shots=away_stats.get("avg_shots"),
                    league_ha_ratio=league_ha_ratio,
                    home_btts_rate=home_btts_rate,
                    away_btts_rate=away_btts_rate,
                )
                # Override hanya market yang dikontrol Python (O/U, AH, EU, BTTS)
                for _mkt in ("over_under", "asian_handicap", "eu_handicap", "btts"):
                    if _mkt in _ss_py:
                        result[_mkt] = _ss_py[_mkt]
                # Override best_bet dari Python (sudah exclude 1x2 dan eu_handicap)
                if "best_bet" in _ss_py:
                    result["best_bet"] = _ss_py["best_bet"]
                logger.info("[Single-shot] Python market selection applied (O/U, AH, EU, BTTS, best_bet overridden)")
            except Exception as _ss_py_err:
                logger.warning(f"[Single-shot] Python selection failed (non-critical): {_ss_py_err}")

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
    if _LLM_PROVIDER == "openai":
        return {
            "connected": True,
            "provider": "openai",
            "requested_model": model,
            "model_available": True,
        }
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
