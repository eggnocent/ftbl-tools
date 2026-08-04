import re
import os
import math
import time
import json
import logging
from concurrent.futures import ThreadPoolExecutor

from backend.core.config import (
    _ollama_client,
    OllamaReActError,
    _LLM_PROVIDER,
    SYSTEM_PROMPT_REACT,
    SYSTEM_PROMPT_REACT_STRUCTURED,
    SYSTEM_PROMPT,
    DEFAULT_MODEL,
    _UEFA_COMPETITIONS,
    _DOMESTIC_CUPS,
    _NT_COMPETITIONS,
)
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.core.math.knockout import knockout_lambda_factor
from backend.core.math.poisson import _apply_l5_momentum, _first_not_none
from backend.core.formatters.team import _format_team_section
from backend.core.formatters.lineup import _format_lineup_section, _format_player_stats_section
from backend.core.formatters.odds import _format_odds_section
from backend.core.formatters.h2h import _format_h2h
from backend.core.formatters.poisson import _format_poisson_section
from backend.core.formatters.ah_form import _format_ah_form_section
from backend.services.market_service import _python_select_markets
from backend.core.llm_provider import chat_stream, chat_structured_logprobs, resolve_model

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


def _format_fifa_section(home_team: str, away_team: str, fr: dict | None) -> str:
    """FIFA ranking → blok KONTEKS KUALITATIF (NT saja). Sengaja BUKAN input λ:
    riset menunjukkan FIFA rank market-dominated (pasar 91% sepakat, menang saat beda)
    + kolinear dgn DC-NT → dipakai LLM sbg konteks arah/sanity lunak, JANGAN override
    odds/momentum. Lihat memory project_nt_market_audit."""
    if not fr:
        return ""
    h, a = fr.get("home") or {}, fr.get("away") or {}
    hr, ar = h.get("rank"), a.get("rank")
    if not hr or not ar:
        return ""
    _higher = home_team if hr < ar else away_team   # rank lebih kecil = lebih tinggi
    gap = fr.get("ranking_gap")
    return (
        "\n── FIFA RANKING (konteks kekuatan global, NT) ──\n"
        f"  {home_team}: #{hr} ({h.get('points')} pts) | {away_team}: #{ar} ({a.get('points')} pts)"
        f" | selisih {abs(gap) if gap is not None else '?'} peringkat → {_higher} lebih tinggi\n"
        "  (Peringkat FIFA = kekuatan jangka panjang. Pasar BIASANYA sudah memperhitungkannya — "
        "pakai sebagai konteks arah & sanity check, JANGAN menimpa sinyal odds/momentum.)\n"
    )


def _format_player_module_section(pm: dict | None) -> str:
    """Player module → blok KONTEKS prompt: apakah XI hari ini menyimpang dari kekuatan
    NORMAL tim (delta). Tunjukkan status per-tim + apakah masuk λ."""
    if not pm:
        return ""

    def _side(rep: dict, label: str, applied: bool) -> str:
        z = rep.get("att_delta_z")
        if z is None and rep.get("status") == "SKIPPED":
            return f"  {label}: data pemain tak tersedia (SKIPPED)\n"
        tag = "≈ normal" if (z is None or -0.5 < z < 0.5) else ("DI ATAS normal" if z >= 0.5 else "DI BAWAH normal")
        s = (f"  {label} [{rep.get('status')}] XI vs baseline serang: z={z:+.2f} ({tag}); "
             f"coverage={rep.get('coverage_score')}; mult={rep.get('player_lambda_multiplier')}"
             f"{' (MASUK λ)' if applied else ' (tidak masuk λ)'}") if z is not None else \
            f"  {label} [{rep.get('status')}] coverage={rep.get('coverage_score')} (tidak masuk λ)"
        if rep.get("gk_absence_flag"):
            s += "; GK utama absen"
        if rep.get("missing_key"):
            s += f"; absen: {', '.join(rep['missing_key'][:3])}"
        return s + "\n"

    _ap = pm.get("lambda_applied") or {}
    body = _side(pm.get("home", {}), "Home", _ap.get("home")) + _side(pm.get("away", {}), "Away", _ap.get("away"))
    if not body.strip():
        return ""
    reasons = "; ".join(pm.get("player_module_reasons") or [])
    return ("\n── LINEUP DELTA (modul pemain — delta vs kekuatan NORMAL tim, capped ±5%) ──\n"
            + body
            + (f"  Ringkas: {reasons}\n" if reasons else "")
            + "  (Delta XI hari ini vs normal tim — BUKAN kekuatan absolut. Hanya tim status ACTIVE yg masuk λ.)\n")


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
    player_module: dict | None = None,
    ws_features: dict | None = None,
    structured: bool = False,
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
    player_module_section = _format_player_module_section(player_module)
    cup_section = _format_cup_context(cup_context, home_team, away_team)
    ah_form_section = _format_ah_form_section(home_team, away_team, home_ah_form or [], away_ah_form or [])
    # FIFA rank (NT only) — konteks lunak, di-stash di home_stats oleh prediction_service.
    fifa_section = ""
    if league and league in _NT_COMPETITIONS:
        fifa_section = _format_fifa_section(home_team, away_team, home_stats.get("fifa_ranking"))

    # WhoScored/FotMob/H2H section
    ws_section = ""
    if ws_features:
        try:
            from backend.core.formatters.whoscored import format_ws_features_section
            _is_nt = bool(league and league in _NT_COMPETITIONS)
            ws_section = format_ws_features_section(
                home_team=home_team, away_team=away_team,
                ws_data=ws_features, is_nt=_is_nt,
            )
        except Exception:
            pass

    # [D] Data completeness warning — flag tim tanpa xG/xGA data agar LLM lebih konservatif
    _missing_xg_teams = []
    if (
        home_stats.get("xg_per_match") is None
        and home_stats.get("xg_home_pm") is None
    ):
        _missing_xg_teams.append(home_team)
    if (
        away_stats.get("xg_per_match") is None
        and away_stats.get("xg_away_pm") is None
    ):
        _missing_xg_teams.append(away_team)
    if _missing_xg_teams:
        _data_warn = (
            f"\n⚠️  DATA WARNING: xG/xGA stats unavailable for {', '.join(_missing_xg_teams)}. "
            "Lambda estimates are based on avg goals only — less reliable. "
            "Apply LOWER confidence across all markets for this match.\n"
        )
        cup_section = _data_warn + cup_section

    # Context brief berita (Opsi A) — konteks lunak, di-stash prediction_service ke
    # home_stats (pola sama fifa_ranking). Terisi HANYA saat CONTEXT_BRIEF_MODE=on;
    # mode shadow men-generate & snapshot tanpa menyentuh prompt ini.
    ctx_brief_section = ""
    _ctx_text = home_stats.get("context_brief_text")
    if _ctx_text:
        ctx_brief_section = f"\n{_ctx_text}\n"

    home_form_str = (home_lineup.get("formation") or "?") if home_lineup else "?"
    away_form_str = (away_lineup.get("formation") or "?") if away_lineup else "?"
    lineup_note   = f"Formations: {home_team} {home_form_str} vs {away_team} {away_form_str}. Analyze tactical matchup and key absences impact." \
                    if (home_lineup or away_lineup) else "No lineup data available yet."

    # Footer output: structured (json_schema) vs legacy (4 baris + conviction).
    # Root-cause fix konflik instruksi: footer legacy dulu cuma 3 baris TANPA conviction
    # & O/U — MENIMPA SYSTEM_PROMPT_REACT (yang minta 4 baris) → conviction/OU extraction
    # silent-fail. Kini legacy konsisten dgn system prompt; structured tanpa format baris.
    if structured:
        _footer = (
            "Fill the JSON fields. Put your full analysis (max 120 words, with specific "
            "numbers) in `analysis`, then your verdicts with conviction ratings."
        )
    else:
        _footer = """Write max 120 words using specific numbers. Then output exactly:
Overall assessment: [Home advantage / Close match / Away likely]
1X2 pick: [Home / Draw / Away] (conviction: [strong / moderate / lean])
AH side: [Home / Away] (conviction: [strong / moderate / lean])
O/U lean: [Over / Under] (conviction: [strong / moderate / lean])"""

    return f"""MATCH: {home_team} vs {away_team} | {league}
{cup_section}
{home_section}

{away_section}

{lineup_section}{player_section}{player_module_section}{h2h_section}
{ws_section}
{ah_form_section}{fifa_section}{ctx_brief_section}
ANALYSIS GUIDE (use numbers from data above):
1. ATTACK/DEFENSE: Compare venue-level xG/M and xGA/M. Who is sharper / more vulnerable?
2. MOMENTUM: Off/Def momentum % — who is trending up or down in last 5?
3. H2H + FORM: Who dominates recent meetings? Any clean sheet or scoring streaks?
4. KEY FACTOR: {lineup_note} Any absences or tactical mismatch that shifts the balance?

{_footer}"""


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
    """Extract O/U lean dari explicit verdict line Turn 1.
    Format: 'O/U lean: Over (conviction: moderate)'
    """
    _PATTERNS_OU = [
        r"[Oo]/[Uu]\s+lean\s*:\s*(Over|Under)",           # primary: exact format
        r"[Oo]/[Uu]\s*[=:→\-]\s*(Over|Under)",            # alt separator
        r"over\s*/\s*under\s+lean\s*:\s*(Over|Under)",    # verbose label
        r"over\s*/\s*under\s*[=:→\-]\s*(Over|Under)",
    ]
    for pat in _PATTERNS_OU:
        m = re.search(pat, t1_text, re.IGNORECASE)
        if m:
            return m.group(1).capitalize()
    return ""


def _extract_turn1_ou_conv(t1_text: str) -> str:
    """Extract conviction dari O/U lean verdict line.
    Format: 'O/U lean: Over (conviction: moderate)'
    Returns 'strong'|'moderate'|'lean'|''
    """
    m = re.search(
        r"[Oo]/[Uu]\s+lean\s*:\s*\w+\s*\(conviction\s*:\s*(strong|moderate|lean)\)",
        t1_text, re.IGNORECASE
    )
    if m:
        return m.group(1).lower()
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


# ─── Turn 1 Structured Output (json_schema strict) ───────────────────────────
# Urutan properti PENTING: `analysis` pertama (chain-of-thought sebelum verdict —
# strict schema mempertahankan urutan properti di output), pick_1x2 setelah
# overall_assessment → token pick di-generate SETELAH analisis (logprobs informatif).
_TURN1_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis":           {"type": "string"},
        "overall_assessment": {"type": "string", "enum": ["Home advantage", "Close match", "Away likely"]},
        "pick_1x2":           {"type": "string", "enum": ["Home", "Draw", "Away"]},
        "conviction_1x2":     {"type": "string", "enum": ["strong", "moderate", "lean"]},
        "ah_side":            {"type": "string", "enum": ["Home", "Away"]},
        "conviction_ah":      {"type": "string", "enum": ["strong", "moderate", "lean"]},
        "ou_lean":            {"type": "string", "enum": ["Over", "Under"]},
        "conviction_ou":      {"type": "string", "enum": ["strong", "moderate", "lean"]},
    },
    "required": ["analysis", "overall_assessment", "pick_1x2", "conviction_1x2",
                 "ah_side", "conviction_ah", "ou_lean", "conviction_ou"],
    "additionalProperties": False,
}


# ─── Self-consistency vote (SHADOW) ──────────────────────────────────────────
# Conviction Turn 1 praktis mati: jalur logprobs kolaps (`p_pick`~1.0 di hampir semua
# panggilan → `conv_src=logprobs_degenerate`), sehingga gate yang bergantung padanya
# (Home-skeptic butuh `!= "lean"`, Scenario D) sebenarnya disetir keyword-matching
# self-report. Diuji 2026-08-05: membalik urutan field schema TIDAK menolong (0/5
# non-degenerate di KEDUA urutan; reorder malah bikin pick lebih goyah) → degenerasi
# itu properti model, bukan tata letak schema.
#
# Yang TERBUKTI menghasilkan sinyal: jalankan Turn 1 N× lalu pakai sebaran vote-nya.
# Probe terkontrol N=7 schema-sama: match ambigu PECAH (share 0.57/0.71/0.86 di temp
# 0.3/0.7/1.0) sementara match timpang BULAT 1.00 di ketiga temp — diskriminatif,
# bukan noise. Bandingkan logprobs yang memberi 1.0 untuk KEDUA kelas.
#
# Temp 0.3 dipilih (bukan 0.7/1.0): sudah diskriminatif kuat DAN paling dekat ke temp
# produksi 0.1, jadi sampel mendeskripsikan perilaku yang (kira-kira) sama dengan yang
# menghasilkan pick kanonik. Di 1.0 rezimnya jelas beda — mayoritas pindah ke Draw.
_VOTE_N = int(os.getenv("TURN1_VOTE_N", "10"))
_VOTE_TEMP = float(os.getenv("TURN1_VOTE_TEMP", "0.3"))


def _sample_turn1_votes(
    model: str,
    messages: list[dict],
    *,
    n: int,
    temperature: float,
    want_logprobs: bool,
) -> dict:
    """Jalankan Turn 1 n× dengan schema IDENTIK → distribusi vote pick_1x2.

    `want_logprobs` SENGAJA diteruskan apa adanya dari panggilan kanonik, bukan
    di-hardcode False: di dialek DeepSeek, `want_logprobs=False` merutekan ke jalur
    strict tool-calling (endpoint /beta) yang BEDA dari json_object+hint yang dipakai
    kanonik. Sampel yang lewat jalur berbeda mengukur perilaku berbeda, dan itu
    membuat perbandingan vote-vs-kanonik tak berarti. Logprobs-nya sendiri dibuang.

    Kegagalan per-sampel ditelan (dihitung di `n_failed`), TIDAK dilempar — shadow
    tak boleh menjatuhkan prediksi produksi. Nol sampel sukses tetap menghasilkan
    baris snapshot ber-`error`, supaya rasio gagal ikut terukur alih-alih hilang.
    """
    def _one(_i: int) -> str | None:
        try:
            content, _lp = chat_structured_logprobs(
                model=model,
                messages=messages,
                options={"temperature": temperature, "top_p": 0.90,
                         "num_predict": 600, "num_ctx": 3072},
                json_schema=_TURN1_SCHEMA,
                want_logprobs=want_logprobs,
                # Harus SAMA dgn kanonik — sampel yang setelannya beda mengukur
                # perilaku yang beda, dan perbandingan vote-vs-kanonik jadi tak berarti.
                allow_thinking=True,
            )
            pick = (json.loads(content) or {}).get("pick_1x2")
            return pick if pick in ("Home", "Draw", "Away") else None
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=max(1, n)) as ex:
        picks = list(ex.map(_one, range(n)))

    counts = {"Home": 0, "Draw": 0, "Away": 0}
    n_failed = 0
    for p in picks:
        if p is None:
            n_failed += 1
        else:
            counts[p] += 1
    return {"counts": counts, "n_failed": n_failed, "n_ok": n - n_failed,
            "n_samples": n, "temperature": temperature}


def _vote_share_for(counts: dict, canonical_pick: str | None, n_ok: int) -> float | None:
    """Proporsi sampel yang SEPAKAT dengan pick kanonik.

    Sengaja BUKAN share pemenang vote: yang kita ukur ketidakpastiannya adalah pick
    yang benar-benar dipakai produksi (temp 0.1), bukan pemenang voting — konsisten
    dengan keputusan KONVIKSI-SAJA (vote tak pernah mengganti pick).
    """
    if not canonical_pick or n_ok <= 0:
        return None
    return round(counts.get(canonical_pick, 0) / n_ok, 4)


def _p_to_conviction(p: float) -> str:
    """Map p_pick empiris (dari logprobs) → vocab conviction downstream.
    Threshold env-tunable — bila top_logprobs ternyata temperature-scaled @0.1
    (semua p≈1.0), geser threshold dari data shadow llm_dir_probs, JANGAN naikkan
    temperature (mengubah perilaku pick)."""
    if p >= float(os.getenv("TURN1_CONV_STRONG", "0.70")):
        return "strong"
    if p >= float(os.getenv("TURN1_CONV_MODERATE", "0.50")):
        return "moderate"
    return "lean"


def _logprob_pick_dist(content: str, lp_content: list | None) -> dict | None:
    """Distribusi P(Home/Draw/Away) dari top_logprobs token nilai pick_1x2.

    Cari char-span nilai pick_1x2 di content (strict schema → key persis sekali),
    walk offset token (konkat token == content), ambil token pertama yang overlap
    span DAN mengandung alfabet (handle token `"Home`, quote-only, split `Aw`+`ay`
    — huruf pertama H/D/A unik). Agregasi top_logprobs token itu via prefix-match.
    Return {"home","draw","away","p_pick"} atau None (fallback self-report).
    """
    if not lp_content:
        return None
    m = re.search(r'"pick_1x2"\s*:\s*"(Home|Draw|Away)"', content)
    if not m:
        return None
    span_start, span_end = m.start(1), m.end(1)

    # Walk offset → temukan token nilai
    pos = 0
    target = None
    for tok in lp_content:
        t = getattr(tok, "token", None)
        if t is None:
            return None
        tok_start, tok_end = pos, pos + len(t)
        pos = tok_end
        if tok_end <= span_start:
            continue
        if tok_start >= span_end:
            break
        if any(c.isalpha() for c in t):
            target = tok
            break
    if target is None:
        return None

    _WORDS = ("home", "draw", "away")

    def _classify(raw: str) -> str | None:
        cleaned = raw.strip().strip('"').strip().lower()
        if not cleaned:
            return None
        for w in _WORDS:
            if cleaned.startswith(w) or w.startswith(cleaned):
                return w
        return None

    mass = {"home": 0.0, "draw": 0.0, "away": 0.0}
    entries = list(getattr(target, "top_logprobs", None) or [])
    # Pastikan token terpilih sendiri terhitung sekali (biasanya sudah ada di
    # top_logprobs; kalau tidak, tambahkan manual)
    if not any(getattr(e, "token", "") == target.token for e in entries):
        entries.append(target)
    seen: set[str] = set()
    for e in entries:
        raw = getattr(e, "token", "")
        if raw in seen:
            continue
        seen.add(raw)
        cls = _classify(raw)
        if cls is None:
            continue
        try:
            mass[cls] += math.exp(float(e.logprob))
        except (TypeError, ValueError, AttributeError):
            continue

    total = sum(mass.values())
    if total < 0.20:
        # grammar-masking aneh / token bukan awal nilai → jangan percaya
        return None
    dist = {k: round(v / total, 4) for k, v in mass.items()}
    dist["p_pick"] = dist[m.group(1).lower()]
    return dist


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
    player_module: dict | None = None,
    cup_context: dict | None = None,
    home_ah_form: list[dict] | None = None,
    away_ah_form: list[dict] | None = None,
    log_queue=None,
    use_llm_turn1: bool = True,
    match_league: str | None = None,
    league_ha_ratio: float | None = None,
    home_btts_rate: float | None = None,
    away_btts_rate: float | None = None,
    ws_features: dict | None = None,
    vote_shadow: bool = False,
) -> tuple[dict, dict]:
    """
    ReAct pipeline: Turn 1 (qualitative + direction picks) → Python market selection.
    Turn 2 LLM call eliminated — all line/edge/confidence computed in Python.
    Returns (result_dict, debug_dict) or raises OllamaReActError.

    `vote_shadow`: jalankan self-consistency vote (N sampel Turn 1 tambahan) untuk
    OBSERVABILITAS saja — hasilnya dikembalikan lewat debug["turn1_vote"] dan TIDAK
    menyentuh pick/conviction/gate. Pemanggil (prediction_service) yang memutuskan
    nyala/tidak DAN yang menulis snapshot ke DB — fungsi ini sengaja tetap bebas-DB.
    """
    _t1_vote: dict | None = None
    messages = [{"role": "system", "content": SYSTEM_PROMPT_REACT}]

    # ── Pre-compute momentum for Turn 1 alert ──
    def _calc_mom_t1(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = (
            round((xg_l5 - xg_pm) / xg_pm * 100, 1)
            if xg_l5 is not None and xg_pm is not None and xg_pm > 0
            else None
        )
        def_ = (
            round((xga_pm - xga_l5) / xga_pm * 100, 1)
            if xga_l5 is not None and xga_pm is not None and xga_pm > 0
            else None
        )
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
            f"   Home ({home_team}): Off {(_h_off or 0):+.1f}% | Def {(_h_def or 0):+.1f}%\n"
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
            f"   Away ({away_team}): Off {(_a_off or 0):+.1f}% | Def {(_a_def or 0):+.1f}%\n"
            f"   Season λ: Home={_lh:.2f} | Away={_la:.2f}\n"
            f"   L5-momentum-adjusted λ: Home={_lh_adj:.2f} | Away={_la_adj:.2f}\n"
            f"   → Home team is trending significantly better in BOTH attack and defense.\n"
            f"   → LEAN HOME for 1X2 and AH side.\n\n"
        )

    # ── Turn 1: Qualitative analysis (skipped when use_llm_turn1=False) ──
    if use_llm_turn1:
        # Jalur structured (json_schema strict + logprobs) — kill-switch TURN1_STRUCTURED.
        # Reasoning models (o1/o3/o4) tak dukung response_format/logprobs → legacy.
        _structured_on = (
            os.getenv("TURN1_STRUCTURED", "1").lower() in ("1", "true", "yes")
            and not resolve_model(model).startswith(("o1", "o3", "o4"))
        )
        _logprobs_on = (
            _structured_on and _LLM_PROVIDER == "openai"
            and os.getenv("TURN1_LOGPROBS", "1").lower() in ("1", "true", "yes")
        )

        def _mk_t1_content(_structured: bool) -> str:
            _c = _build_turn1_prompt(
                home_team, away_team, home_stats, away_stats, h2h,
                home_record, away_record, home_streaks, away_streaks, league,
                home_lineup, away_lineup, home_players, away_players,
                cup_context=cup_context,
                home_ah_form=home_ah_form,
                away_ah_form=away_ah_form,
                player_module=player_module,
                ws_features=ws_features,
                structured=_structured,
            )
            return (_momentum_prefix + _c) if _momentum_prefix else _c

        if _momentum_prefix:
            logger.info(f"[ReAct] Momentum alert injected into Turn 1 prompt")
        if _structured_on:
            messages[0] = {"role": "system", "content": SYSTEM_PROMPT_REACT_STRUCTURED}
        messages.append({"role": "user", "content": _mk_t1_content(_structured_on)})
        logger.info(
            f"[ReAct] Turn 1/1 — qualitative analysis + direction picks... "
            f"(structured={_structured_on} logprobs={_logprobs_on})"
        )
        if log_queue:
            log_queue.put(f"[ReAct] Menganalisis {home_team} vs {away_team}...\\n")
        t1_start = time.time()

        _t1_obj: dict | None = None
        _t1_dist: dict | None = None
        # ── Observabilitas arm Turn 1 (2026-08-01) ───────────────────────────
        # Jalur Turn 1 bisa TURUN DIAM-DIAM: structured gagal (API menolak sebuah
        # parameter) → fallback legacy regex, output tetap keluar, tak ada jejak
        # apa pun di korpus. Ketemu saat cutover gpt-4o-mini→gpt-5.4-mini: model
        # baru menolak `max_tokens` dan `top_logprobs>5` dengan HTTP 400, dan blok
        # retry-tanpa-logprobs MENELAN error kedua (pesannya memuat "logprob")
        # sehingga conviction diam-diam turun ke self-report. Tanpa penanda ini,
        # A/B model apa pun akan menyalahkan/memuji model untuk efek yang
        # sebenarnya berasal dari arm yang berbeda.
        _t1_arm = "structured" if _structured_on else "legacy"
        _t1_struct_failed = False
        _conv_src = "none"
        # Snapshot pesan request KANONIK — vote sampling harus mengulang request yang
        # PERSIS SAMA. Diambil di sini karena `messages` dimutasi setelahnya (jalur
        # legacy menimpa [0] dan [-1]; balasan assistant di-append), jadi membacanya
        # belakangan akan me-replay prompt yang berbeda dari yang menghasilkan pick.
        _t1_req_messages = [dict(m) for m in messages]
        if _structured_on:
            try:
                _content, _lp = chat_structured_logprobs(
                    model=model,
                    messages=messages,
                    options={"temperature": 0.1, "top_p": 0.90, "num_predict": 600, "num_ctx": 3072},
                    json_schema=_TURN1_SCHEMA,
                    want_logprobs=_logprobs_on,
                    # Turn 1 = jalur yang MENGAMBIL keputusan arah → layak bayar reasoning.
                    allow_thinking=True,
                )
                _t1_obj = json.loads(_content)
                if not (_t1_obj.get("analysis") or "").strip():
                    raise ValueError("structured analysis kosong")
                if _logprobs_on:
                    _t1_dist = _logprob_pick_dist(_content, _lp)
            except Exception as _se:
                logger.warning(f"[Turn1-Structured] gagal ({_se}) → fallback legacy streaming")
                _t1_obj = None
                _t1_dist = None
                _t1_struct_failed = True

        if _t1_obj is not None:
            # Rebuild t1 text format legacy — kompat hilir: logging line-by-line,
            # debug["turn1"] → react_reasoning (UI), dan semua regex extractor lama
            # tetap bisa parse teks ini (belt-and-suspenders).
            t1 = (
                f"{_t1_obj['analysis'].strip()}\n\n"
                f"Overall assessment: {_t1_obj['overall_assessment']}\n"
                f"1X2 pick: {_t1_obj['pick_1x2']} (conviction: {_t1_obj['conviction_1x2']})\n"
                f"AH side: {_t1_obj['ah_side']} (conviction: {_t1_obj['conviction_ah']})\n"
                f"O/U lean: {_t1_obj['ou_lean']} (conviction: {_t1_obj['conviction_ou']})"
            )
            if log_queue:
                # non-streaming — push sekali (UI polling tetap dapat output)
                log_queue.put(t1.replace("\n", "\\n"))
        else:
            # Legacy streaming path (regex) — jalur utama saat TURN1_STRUCTURED=0 /
            # reasoning model, sekaligus fallback bila structured gagal (prompt+system
            # di-rebuild ke versi legacy agar footer 4-baris konsisten dgn extractor).
            messages[0] = {"role": "system", "content": SYSTEM_PROMPT_REACT}
            messages[-1] = {"role": "user", "content": _mk_t1_content(False)}
            t1_raw = ""
            for _tok in chat_stream(
                model=model,
                messages=messages,
                options={"temperature": 0.1, "top_p": 0.90, "num_predict": 600, "num_ctx": 3072},
                think=False,
                allow_thinking=True,   # fallback Turn 1 — tetap jalur keputusan arah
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

        if _t1_obj is not None:
            # Assignment langsung dari field JSON — regex tak diperlukan.
            t1_verdict  = _t1_obj["overall_assessment"]
            t1_1x2      = _t1_obj["pick_1x2"]
            t1_ou       = _t1_obj["ou_lean"]
            t1_ou_conv  = _t1_obj["conviction_ou"]
            t1_ah_side  = _t1_obj["ah_side"]
            t1_ah_conv  = _t1_obj["conviction_ah"]
            _conv_self  = _t1_obj["conviction_1x2"]
            # Guard degenerate: token pick digenerate SETELAH analysis (schema order =
            # CoT dulu) → bila model sudah "komit" di prosa, p_pick kolaps ke ~1.0 =
            # self-consistency textual, BUKAN uncertainty asli (verif: logprobs RAW,
            # test temp 0.1 vs 1.0 identik; 15838 conv_self=lean tapi p=1.00). Distribusi
            # degenerate JANGAN dipakai upgrade conviction — fallback self-report.
            _degen_cap = float(os.getenv("TURN1_CONV_DEGENERATE", "0.995"))
            if _t1_dist is not None and _t1_dist["p_pick"] <= _degen_cap:
                # Conviction 1x2 EMPIRIS dari distribusi logprobs (Framework B upgrade)
                t1_1x2_conv = _p_to_conviction(_t1_dist["p_pick"])
                _conv_src = "logprobs"
            elif _t1_dist is not None:
                t1_1x2_conv = _conv_self
                _conv_src = "logprobs_degenerate"
            else:
                t1_1x2_conv = _conv_self
                _conv_src = "self_report"
            # Arm final: bedakan structured yang benar-benar dapat distribusi
            # logprobs dari yang tidak (API menolak / provider tak mendukung) —
            # keduanya "structured" tapi kualitas sinyal conviction-nya beda.
            _t1_arm = "structured+logprobs" if _t1_dist is not None else "structured"
            # Shadow: simpan distribusi mentah → poisson_probs (persist) utk refit
            # threshold p→conviction & eval "p_pick empiris vs self-report".
            poisson_data["llm_dir_probs"] = {
                **({k: _t1_dist[k] for k in ("home", "draw", "away", "p_pick")} if _t1_dist else {}),
                "pick": t1_1x2,
                # conv_emp = mapping empiris MENTAH (utk eval), conv_applied = yg dipakai routing
                "conv_emp": _p_to_conviction(_t1_dist["p_pick"]) if _t1_dist is not None else None,
                "conv_applied": t1_1x2_conv,
                "conv_self": _conv_self,
                "source": _conv_src,
                "structured": True,
            }
            logger.info(
                "[Turn1-Structured] "
                + (f"p_dist H/D/A={_t1_dist['home']:.2f}/{_t1_dist['draw']:.2f}/{_t1_dist['away']:.2f} "
                   f"p_pick={_t1_dist['p_pick']:.2f} " if _t1_dist else "p_dist n/a ")
                + f"conv_applied={t1_1x2_conv} conv_self={_conv_self} source={_conv_src}"
            )

            # ── Self-consistency vote (SHADOW) ───────────────────────────────
            # HANYA di jalur structured: kalau kanonik saja gagal structured, sampel
            # dengan schema yang sama hampir pasti gagal juga — dan tanpa schema,
            # pick harus di-regex, yang mengukur hal berbeda. Dilewati, bukan dipaksa.
            # TIDAK menyetir apa pun: t1_1x2 & t1_1x2_conv di atas tetap apa adanya.
            if vote_shadow:
                _vt0 = time.time()
                try:
                    _vote = _sample_turn1_votes(
                        model=model, messages=_t1_req_messages,
                        n=_VOTE_N, temperature=_VOTE_TEMP, want_logprobs=_logprobs_on,
                    )
                    _vote["canonical_pick"] = t1_1x2
                    _vote["canonical_conviction"] = t1_1x2_conv
                    _vote["canonical_conv_src"] = _conv_src
                    _vote["vote_share"] = _vote_share_for(
                        _vote["counts"], t1_1x2, _vote["n_ok"])
                    _vote["mapped_conviction"] = (
                        _p_to_conviction(_vote["vote_share"])
                        if _vote["vote_share"] is not None else None
                    )
                    _t1_vote = _vote
                    _c = _vote["counts"]
                    logger.info(
                        f"[Turn1-Vote/shadow] N={_vote['n_samples']} temp={_VOTE_TEMP} "
                        f"H/D/A={_c['Home']}/{_c['Draw']}/{_c['Away']} gagal={_vote['n_failed']} "
                        f"share(canonical={t1_1x2})={_vote['vote_share']} "
                        f"→ conv_shadow={_vote['mapped_conviction']} (self={t1_1x2_conv}, TAK dipakai) "
                        f"{time.time() - _vt0:.1f}s"
                    )
                except Exception as _ve:
                    # Shadow TIDAK BOLEH menjatuhkan prediksi produksi.
                    _t1_vote = {"error": str(_ve), "n_samples": _VOTE_N,
                                "temperature": _VOTE_TEMP, "canonical_pick": t1_1x2,
                                "canonical_conviction": t1_1x2_conv,
                                "canonical_conv_src": _conv_src}
                    logger.warning(f"[Turn1-Vote/shadow] gagal ({_ve}) — prediksi lanjut normal")
        else:
            # Extract Turn 1 direction picks (legacy regex)
            t1_verdict  = _extract_turn1_verdict(t1)
            t1_1x2      = _extract_turn1_1x2(t1)
            t1_ou       = _extract_turn1_ou(t1)
            t1_ou_conv  = _extract_turn1_ou_conv(t1)
            t1_ah_side  = _extract_turn1_ah(t1)
            t1_1x2_conv = _extract_turn1_conviction(t1, "1x2")
            t1_ah_conv  = _extract_turn1_conviction(t1, "ah")
            # `legacy_fallback` = structured DICOBA lalu GAGAL. Ini kelas yang harus
            # bisa dibedakan dari `legacy` (TURN1_STRUCTURED=0 / reasoning model =
            # pilihan sadar): yang pertama adalah degradasi tak disengaja.
            _t1_arm = "legacy_fallback" if _t1_struct_failed else "legacy"
            _conv_src = "regex"
            poisson_data["llm_dir_probs"] = {
                "pick": t1_1x2, "conv_emp": None, "conv_applied": t1_1x2_conv,
                "conv_self": t1_1x2_conv, "source": _conv_src, "structured": False,
            }
            logger.info(
                f"[Turn1-Legacy] arm={_t1_arm} conv_applied={t1_1x2_conv or '-'} source={_conv_src}"
            )
    else:
        # Bypass LLM — Python pipeline runs standalone (no direction override)
        logger.info("[ReAct] Turn 1 SKIPPED (use_llm_turn1=False) — Python-only mode")
        if log_queue:
            log_queue.put(f"[Python] Mode Python-only: {home_team} vs {away_team}...\\n")
        t1 = "llm_skipped"
        t1_verdict = t1_1x2 = t1_ou = t1_ou_conv = t1_ah_side = ""
        t1_1x2_conv = t1_ah_conv = ""
        # `off` mencakup dua sebab yang sengaja TAK dibedakan di sini karena
        # keduanya keputusan sadar caller: _SKIP_LLM_LEAGUES dan use_llm_turn1=False
        # (backtest LLM-off). Yang penting terbaca: arah 1x2 pada baris ini BUKAN
        # dari LLM sama sekali → jangan dihitung sebagai bukti kualitas model.
        _t1_arm = "off"
        _conv_src = "none"
    logger.info(
        f"[ReAct] Turn 1 extracts: verdict='{t1_verdict}' "
        f"1x2='{t1_1x2}'({t1_1x2_conv or '-'}) "
        f"ou='{t1_ou}'({t1_ou_conv or '-'}) "
        f"ah='{t1_ah_side}'({t1_ah_conv or '-'})"
    )

    # ── Python market selection (Opsi A: no Turn 2 LLM call) ──
    def _calc_mom(stats: dict | None) -> tuple[float | None, float | None]:
        if not stats:
            return None, None
        xg_l5  = stats.get("xg_last5")
        xg_pm  = stats.get("xg_per_match")
        xga_l5 = stats.get("xga_last5")
        xga_pm = stats.get("xga_per_match")
        off  = (
            round((xg_l5 - xg_pm) / xg_pm * 100, 1)
            if xg_l5 is not None and xg_pm is not None and xg_pm > 0
            else None
        )
        def_ = (
            round((xga_pm - xga_l5) / xga_pm * 100, 1)
            if xga_l5 is not None and xga_pm is not None and xga_pm > 0
            else None
        )
        return off, def_

    _home_off_mom, _home_def_mom = _calc_mom(home_stats)
    _away_off_mom, _away_def_mom = _calc_mom(away_stats)

    # xGA untuk gate _has_xga / BTTS-xGA-blend di market_service.
    # Prefer WhoScored team-level model xGA (kolom ws_*, sumber TERPISAH) bila:
    #   (a) tersedia, (b) sample cukup (ws_xg_apps≥2), (c) tag kompetisi == match ini.
    # Untuk NT/WC ini menggantikan proxy goals-conceded (avg_ga) yang sering keliru
    # ekstrem (mis. Tunisia avg_ga=0.12 padahal xGA WC riil ≈2.0) → no-xGA gate
    # release dengan benar. NON-gate (lambda Poisson) TIDAK disentuh — tetap proxy lama.
    def _resolve_xga(stats: dict, venue_key: str) -> tuple[float, str]:
        if float(stats.get("xg_estimate_confidence_haircut") or 0.0) > 0:
            # A calibrated prior-season estimate is valid for λ, but must not
            # silently pass the native-xGA BTTS gate as an event/provider model.
            value = stats.get(venue_key) or stats.get("xga_per_match")
            try:
                return float(value), "estimated_non_goal"
            except (TypeError, ValueError):
                return 0.0, "estimated_non_goal"
        ws      = stats.get("ws_xga_per_match")
        ws_apps = stats.get("ws_xg_apps") or 0
        ws_comp = stats.get("ws_xg_competition")
        if (
            ws is not None
            and ws_apps >= 2
            and (not match_league or ws_comp == match_league)
        ):
            return float(ws), "ws"

        # Tag "proxy" DULU terlalu kasar: ia menyatukan xGA venue riil (agregat
        # MatchStatistics Sofascore) dengan proxy gol-kebobolan ala nt_service.
        # Gate xGA di market_service memakai tag ini untuk memutuskan apakah
        # whitelist nama liga boleh dilewati, jadi kekasaran itu men-null xGA RIIL
        # di 13 liga (audit 2026-07-29: Liga Profesional, J1 League, Allsvenskan,
        # Liga BetPlay, dst — nol tim yang xga_per_match-nya sama dengan gol
        # kebobolan). Kini dibedakan tiga tingkat.
        def _num(key):
            value = stats.get(key)
            try:
                value = float(value)
            except (TypeError, ValueError):
                return None
            return value if value == value else None       # NaN guard

        # (1) xGA venue = agregasi MatchStatistics.home_xg → xG model per laga,
        #     riil by construction (lintas-tier: dipakai liga Tier B & C juga).
        venue = _num(venue_key)
        if venue is not None and venue > 0:
            return venue, "xg_model"

        # (2) xGA musim (Understat/TSDL) — RIIL kecuali persis sama dengan
        #     avg_goals_against, yang berarti baris itu memang menyimpan gol
        #     kebobolan sebagai pengganti xGA (nt_service menulis begitu:
        #     215/215 baris season='NT' identik).
        season = _num("xga_per_match")
        if season is not None and season > 0:
            avg_ga = _num("avg_goals_against")
            is_goal_proxy = avg_ga is not None and abs(season - avg_ga) < 0.005
            return season, ("proxy" if is_goal_proxy else "xg_model")

        return 0.0, "proxy"

    _home_xga, _hx_src = _resolve_xga(home_stats, "xga_home_pm")
    _away_xga, _ax_src = _resolve_xga(away_stats, "xga_away_pm")
    if _hx_src != "proxy" or _ax_src != "proxy":
        logger.info(
            f"[gate] xGA source → home={_hx_src}({_home_xga:.2f}) "
            f"away={_ax_src}({_away_xga:.2f}) "
            f"[ws=model WhoScored, xg_model=xGA riil venue/musim, proxy=gol kebobolan]"
        )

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
        turn1_ou_conv=t1_ou_conv,
        turn1_ah_side=t1_ah_side,
        turn1_1x2_conv=t1_1x2_conv,
        turn1_ah_conv=t1_ah_conv,
        turn1_arm=_t1_arm,
        turn1_conv_src=_conv_src,
        turn1_vote_share=(_t1_vote or {}).get("vote_share"),
        home_off_mom=_home_off_mom,
        home_def_mom=_home_def_mom,
        away_off_mom=_away_off_mom,
        away_def_mom=_away_def_mom,
        home_xga_pm=_home_xga,
        away_xga_pm=_away_xga,
        # Tag asal xGA ikut diteruskan: gate whitelist liga di market_service butuh
        # tahu ini xGA model WhoScored atau proxy gol-kebobolan.
        home_xga_source=_hx_src,
        away_xga_source=_ax_src,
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
        home_sc_features=home_stats.get("sc_features"),
        away_sc_features=away_stats.get("sc_features"),
        home_aerial_def=home_stats.get("sc_aerial_duels_won_pct"),
        away_aerial_def=away_stats.get("sc_aerial_duels_won_pct"),
        # DCI inputs (Defensive Convergence Index)
        home_ppda=home_stats.get("ppda"),
        away_ppda=away_stats.get("ppda"),
        home_xg_home_pm=home_stats.get("xg_home_pm"),
        away_xg_away_pm=away_stats.get("xg_away_pm"),
        home_gf_home_pm=home_stats.get("gf_home_pm") or home_stats.get("avg_goals_for"),
        away_gf_away_pm=away_stats.get("gf_away_pm") or away_stats.get("avg_goals_for"),
        home_position=home_stats.get("standing_position"),
        away_position=away_stats.get("standing_position"),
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

    # A prior-season non-goal estimate is intentionally usable in production,
    # but never carries the same certainty as provider-native xG.  Apply the
    # declared haircut only after every market/gate has made its normal choice,
    # keeping pick/edge semantics intact while making the uncertainty visible.
    _xg_estimate_haircut = max(
        float(home_stats.get("xg_estimate_confidence_haircut") or 0.0),
        float(away_stats.get("xg_estimate_confidence_haircut") or 0.0),
    )
    if _xg_estimate_haircut > 0:
        for _market, _data in result.items():
            if isinstance(_data, dict) and isinstance(_data.get("confidence"), (float, int)):
                _data["confidence"] = round(max(0.40, float(_data["confidence"]) - _xg_estimate_haircut), 3)
        _bb_mkt = (result.get("best_bet") or {}).get("market")
        if _bb_mkt and _bb_mkt in result:
            result["best_bet"]["confidence"] = result[_bb_mkt].get("confidence")
        result["xg_estimate_confidence_haircut"] = _xg_estimate_haircut
        logger.info("[PriorXG] non-goal estimate haircut applied: -%.2f confidence", _xg_estimate_haircut)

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
    return result, {"turn1": t1, "turn2": mode_str, "turn1_vote": _t1_vote}


# ─── Prompt Builder (single-shot fallback) ────────────────────────────────────

# Strict JSON schema untuk single-shot fallback — output DIJAMIN valid + flat format
# (OpenAI json_schema strict / Ollama format=schema). Bikin JSON-repair tak perlu.
def _mkt(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_SINGLE_SHOT_SCHEMA = _mkt({
    "summary": {"type": "string"},
    "1x2": _mkt({
        "prediction": {"type": "string"},
        "home_prob": {"type": "number"}, "draw_prob": {"type": "number"}, "away_prob": {"type": "number"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "asian_handicap": _mkt({
        "line": {"type": "string"}, "side": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "over_under": _mkt({
        "line": {"type": "string"}, "prediction": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "btts": _mkt({
        "prediction": {"type": "string"}, "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "eu_handicap": _mkt({
        "line": {"type": "string"}, "side": {"type": "string"},
        "confidence": {"type": "number"}, "reasoning": {"type": "string"},
    }),
    "best_bet": _mkt({
        "market": {"type": "string"}, "selection": {"type": "string"},
        "market_odds": {"type": ["number", "null"]}, "confidence": {"type": "number"},
        "stat_argument": {"type": "string"},
    }),
})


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
    player_module: dict | None = None,
    ws_features: dict | None = None,
    match_league: str | None = None,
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
    player_module_section = _format_player_module_section(player_module)

    # WhoScored/FotMob/H2H section — replaces sc_* Sofascore proxy
    ws_section = ""
    if ws_features:
        try:
            from backend.core.formatters.whoscored import format_ws_features_section
            _is_nt = bool(match_league and match_league in _NT_COMPETITIONS)
            ws_section = format_ws_features_section(
                home_team=home_team,
                away_team=away_team,
                ws_data=ws_features,
                is_nt=_is_nt,
            )
        except Exception as _ws_fmt_err:
            import logging as _lg
            _lg.getLogger(__name__).warning(f"[WS-fmt] {_ws_fmt_err}")

    league = home_stats.get("league", "Unknown")
    fifa_section = ""
    if match_league and match_league in _NT_COMPETITIONS:
        fifa_section = _format_fifa_section(home_team, away_team, home_stats.get("fifa_ranking"))

    # Context brief berita (Opsi A) — paritas dgn builder ReAct.
    ctx_brief_section = ""
    _ctx_text = home_stats.get("context_brief_text")
    if _ctx_text:
        ctx_brief_section = f"\n{_ctx_text}\n"

    return f"""Analisis pertandingan dan return JSON prediksi.

MATCH: {home_team} vs {away_team} | {league}

{home_section}

{away_section}

{lineup_section}{player_section}{player_module_section}{h2h_section}
{ws_section}{fifa_section}{ctx_brief_section}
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

def _to_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_and_validate(raw: str, home_team: str | None = None, away_team: str | None = None) -> dict:
    # Single-shot kini pakai json_schema STRICT (lihat _SINGLE_SHOT_SCHEMA) → output
    # dijamin JSON valid + flat format. Bracket-repair & normalisasi nested-format lama
    # dihapus; cukup strip wrapper (reasoning model/Ollama) + json.loads.
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    raw = re.sub(r"```(?:json)?\s*", "", raw).strip().rstrip("`").strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        logger.error(f"No JSON object found in response. Stripped: '{raw[:200]}'")
        raise json.JSONDecodeError("No JSON object found", raw, 0)
    data = json.loads(raw[start:end + 1])

    # Defensif: normalize "pick" → "prediction" (schema sudah pakai "prediction", tapi
    # provider non-strict/Ollama lama mungkin tetap kirim "pick").
    for _mk in ("1x2", "btts", "over_under", "asian_handicap", "eu_handicap"):
        if isinstance(data.get(_mk), dict) and "pick" in data[_mk] and "prediction" not in data[_mk]:
            data[_mk]["prediction"] = data[_mk]["pick"]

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
    player_module: dict | None = None,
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
    ws_features: dict | None = None,
    vote_shadow: bool = False,
) -> dict:
    def _recent_xg_ready(stats: dict) -> bool:
        recent = (stats.get("seasonal_blend") or {}).get("recent_xg")
        return True if recent is None else bool(recent.get("available"))

    _home_l5_ready = _recent_xg_ready(home_stats)
    _away_l5_ready = _recent_xg_ready(away_stats)

    # 1. Pre-compute ensemble probabilities (Python math, tidak bergantung LLM)
    # Prioritas lambda: opponent-adjusted → venue L5 → venue season → overall L5 → overall season
    lam_home_raw = float(_first_not_none(
        home_stats.get("adj_lambda"),
        home_stats.get("xg_home_last5") if _home_l5_ready else None,
        home_stats.get("xg_home_pm"),
        home_stats.get("xg_last5") if _home_l5_ready else None,
        home_stats.get("xg_per_match"),
        1.3,
    ))
    lam_away_raw = float(_first_not_none(
        away_stats.get("adj_lambda"),
        away_stats.get("xg_away_last5") if _away_l5_ready else None,
        away_stats.get("xg_away_pm"),
        away_stats.get("xg_last5") if _away_l5_ready else None,
        away_stats.get("xg_per_match"),
        1.3,
    ))
    # [Cup-B] Dampen lambda untuk cup/knockout — per-competition calibration.
    # UCL avg 3.26 goals/match → minimal dampening. UEL 2.95, UECL 2.91 → mild.
    # Old flat ×0.88/×0.82 was too aggressive for high-scoring UEFA comps.
    _UEFA_DAMPEN = {
        "Champions League":  (0.97, 0.94),  # Almost no dampen — UCL is attacking
        "Europa League":     (0.95, 0.90),  # Mild dampen
        "Conference League": (0.93, 0.88),  # More dampen — lower quality, defensive
    }
    from backend.core.ablation import disabled as _abl
    if match_league in _UEFA_COMPETITIONS and not _abl("cup_dampen"):
        h_src = home_stats.get("stats_source", home_stats.get("league", ""))
        a_src = away_stats.get("stats_source", away_stats.get("league", ""))
        _factor_home, _factor_away = _UEFA_DAMPEN.get(match_league, (0.93, 0.88))
        if h_src != match_league:
            lam_home_raw = round(lam_home_raw * _factor_home, 3)
            logger.info(f"[Cup-B/C] λ_home ×{_factor_home} ({match_league}, stats from [{h_src}])")
        if a_src != match_league:
            lam_away_raw = round(lam_away_raw * _factor_away, 3)
            logger.info(f"[Cup-B/C] λ_away ×{_factor_away} ({match_league}, stats from [{a_src}])")
    elif match_league in _DOMESTIC_CUPS and not _abl("cup_dampen"):
        # [C] Domestic cup: away team juga lebih defensif
        lam_home_raw = round(lam_home_raw * 0.93, 3)
        lam_away_raw = round(lam_away_raw * 0.90, 3)
        logger.info(f"[Cup-B/C] λ home×0.93 away×0.90 (domestic cup: {match_league})")

    # ── NT Lambda Shrinkage (Gelman & Hill 2006) ────────────────────────────────
    # Goals-as-xG proxy produces extreme lambdas (Japan 2.84, Morocco GA 0.48).
    # Shrink toward global NT mean to regularize — stronger without shots data.
    # Less shrinkage if real shots data available (better parameter quality).
    if match_league and match_league in _NT_COMPETITIONS and not _abl("nt_shrink"):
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
    if (
        _gf_h is not None
        and _xg_h is not None
        and float(_xg_h) > 0
        and home_stats.get("adj_lambda") is None
        and not _abl("off_eff")
    ):
        _off_eff_h = max(0.82, min(1.22, float(_gf_h) / float(_xg_h)))
        if abs(_off_eff_h - 1.0) > 0.05:
            lam_home_raw = round(lam_home_raw * _off_eff_h, 3)
            logger.info(
                f"[OffEff] λ_home ×{_off_eff_h:.3f} "
                f"(goals={_gf_h:.2f}/xG={_xg_h:.2f}, Malikov&Kim 2024)"
            )

    _gf_a = away_stats.get("avg_goals_for")
    _xg_a = away_stats.get("xg_per_match")
    if (
        _gf_a is not None
        and _xg_a is not None
        and float(_xg_a) > 0
        and away_stats.get("adj_lambda") is None
        and not _abl("off_eff")
    ):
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
    _l5_w = 0.0 if _abl("l5_momentum") else (0.50 if match_league in _high_variance_leagues else 0.30)

    lam_home = _apply_l5_momentum(
        lam_home_raw, home_stats.get("xg_home_last5"), home_stats.get("xg_home_pm"),
        l5_weight=_l5_w if _home_l5_ready else 0.0,
    )
    lam_away = _apply_l5_momentum(
        lam_away_raw, away_stats.get("xg_away_last5"), away_stats.get("xg_away_pm"),
        l5_weight=_l5_w if _away_l5_ready else 0.0,
    )
    if not _home_l5_ready or not _away_l5_ready:
        logger.info(
            "[L5Momentum] disabled by current-season xG coverage: home=%s away=%s",
            _home_l5_ready, _away_l5_ready,
        )
    if lam_home != lam_home_raw or lam_away != lam_away_raw:
        logger.info(
            f"[L5Momentum] λ home {lam_home_raw:.3f}→{lam_home:.3f} | "
            f"λ away {lam_away_raw:.3f}→{lam_away:.3f} (l5_w={_l5_w})"
        )

    # ── L5 DEFENSIVE xGA momentum → OPPONENT λ (production capped, env kill-switch) ──
    # xGA L5 tim NAIK vs baseline season → pertahanan bocor → λ LAWAN naik (& sebaliknya).
    # Efek ke OPPONENT lambda (bukan λ tim sendiri). Cap ±3% (NT ±2%). Shadow before/after
    # disimpan. Belum terbukti naikkan akurasi — forward eval wajib.
    _l5def = {"enabled": False, "home_mult": 1.0, "away_mult": 1.0,
              "lam_home_before": lam_home, "lam_away_before": lam_away,
              "lam_home_after": lam_home, "lam_away_after": lam_away,
              "reason": "INSUFFICIENT_CURRENT_SEASON_XG" if not (_home_l5_ready or _away_l5_ready) else None}
    if (os.getenv("L5_DEF_MOMENTUM_ENABLED", "true").lower() in ("1", "true", "yes")
            and (_home_l5_ready or _away_l5_ready)):
        _is_nt_l5 = bool(match_league and match_league in _NT_COMPETITIONS)
        _cap = float(os.getenv("L5_DEF_MOMENTUM_NT_CAP", "0.02") if _is_nt_l5
                     else os.getenv("L5_DEF_MOMENTUM_CAP", "0.03"))
        _beta = 0.03

        def _def_mult(xga_l5, xga_base):
            if xga_l5 is None or xga_base is None or xga_base <= 0:
                return 1.0
            ratio = max(-1.0, min(1.0, (xga_l5 - xga_base) / max(xga_base, 0.25)))
            return max(1 - _cap, min(1 + _cap, math.exp(_beta * ratio)))

        # home defense (xGA home L5 vs baseline) → AWAY λ ; away defense → HOME λ
        _hd = _def_mult(
            _first_not_none(
                home_stats.get("xga_home_last5"),
                home_stats.get("xga_last5"),
            ),
            _first_not_none(
                home_stats.get("xga_home_pm"),
                home_stats.get("xga_per_match"),
                home_stats.get("xga_pm"),
            ),
        )
        _ad = _def_mult(
            _first_not_none(
                away_stats.get("xga_away_last5"),
                away_stats.get("xga_last5"),
            ),
            _first_not_none(
                away_stats.get("xga_away_pm"),
                away_stats.get("xga_per_match"),
                away_stats.get("xga_pm"),
            ),
        )
        _lh_b, _la_b = lam_home, lam_away
        lam_away = round(lam_away * _hd, 3)   # home leaking → away scores more
        lam_home = round(lam_home * _ad, 3)   # away leaking → home scores more
        _l5def.update(enabled=True, home_mult=round(_ad, 4), away_mult=round(_hd, 4),
                      lam_home_after=lam_home, lam_away_after=lam_away)
        if abs(_hd - 1) > 1e-6 or abs(_ad - 1) > 1e-6:
            logger.info(
                f"[L5DefMomentum] cap=±{_cap}: home_def×{_hd:.4f}→away λ {_la_b:.3f}→{lam_away:.3f} | "
                f"away_def×{_ad:.4f}→home λ {_lh_b:.3f}→{lam_home:.3f}")

    # ── DC team-ratings blend (opponent-adjusted MLE, leak-free by construction) ──
    # SATU titik blend sebelum ensemble → semua hilir (NB+DC tau, tabel market,
    # market_service, GAP anchor) otomatis konsisten. dc_lambda diisi
    # prediction_service (liga domestik, cutoff=match_date). w dari
    # dc_ratings.DC_RATINGS_WEIGHT (env / runtime toggle); 0 = identik pipeline lama.
    # Tidak ikut OffEff/L5-momentum (decay DC sudah meng-capture recency — hindari
    # double-counting momentum, lihat audit).
    from backend.core.math import dc_ratings as _dcr
    # Bobot dari stats dict (di-set prediction_service per-request) — fallback global.
    # Mencegah toggle global berubah ANTARA compute dan blend (audit #2).
    _dc_w = home_stats.get("dc_blend_w", _dcr.DC_RATINGS_WEIGHT)
    _dc_lh = home_stats.get("dc_lambda")
    _dc_la = away_stats.get("dc_lambda")

    # ── Adaptive DC-NT weight untuk extreme cross-confed skill gap ──────────────
    # DC-NT MLE lebih akurat dari raw-stats untuk extreme mismatch karena raw-stats
    # mencerminkan lawan di kompetisi biasa (Germany vs France/Spain di Nations League
    # → raw λ ~2.3; Curacao vs Jamaica di CONCACAF → raw λ ~2.2 → hampir sama).
    # DC-NT ratings opponent-adjusted justru menangkap gap 6:1 ini.
    # Threshold: ≥5.0 → +0.15 (extreme, mis. Germany-Curacao 6.27); ≥3.0 → +0.10 (large).
    if home_stats.get("dc_source") == "nt" and _dc_lh and _dc_la:
        _dc_lh_f, _dc_la_f = float(_dc_lh), float(_dc_la)
        if _dc_lh_f > 0 and _dc_la_f > 0:
            _dc_ratio_nt = max(_dc_lh_f, _dc_la_f) / max(0.01, min(_dc_lh_f, _dc_la_f))
            if _dc_ratio_nt >= 5.0:
                _dc_w = min(0.90, _dc_w + 0.15)
                logger.info(f"[DC-AdaptiveW] NT extreme gap dc_ratio={_dc_ratio_nt:.2f} ≥ 5.0 → w={_dc_w:.2f}")
            elif _dc_ratio_nt >= 3.0:
                _dc_w = min(0.85, _dc_w + 0.10)
                logger.info(f"[DC-AdaptiveW] NT large gap dc_ratio={_dc_ratio_nt:.2f} ≥ 3.0 → w={_dc_w:.2f}")

    _dc_guard_trace = {
        "mode": _dcr.DC_LEAGUE_GUARD_MODE,
        "eligible": False,
        "used_guarded": False,
    }
    if _dc_w > 0 and _dc_lh and _dc_la:
        _pre_h, _pre_a = lam_home, lam_away
        _legacy_h = round((1 - _dc_w) * lam_home + _dc_w * float(_dc_lh), 3)
        _legacy_a = round((1 - _dc_w) * lam_away + _dc_w * float(_dc_la), 3)
        _dc_guard_trace["legacy_lambda"] = {"home": _legacy_h, "away": _legacy_a}
        if home_stats.get("dc_source") == "league" and _dcr.DC_LEAGUE_GUARD_MODE != "legacy":
            _guarded_h, _guarded_a, _guard_meta = _dcr.guard_dc_lambdas(
                lam_home,
                lam_away,
                float(_dc_lh),
                float(_dc_la),
                int(home_stats.get("dc_apps") or 0),
                int(away_stats.get("dc_apps") or 0),
                float(_dc_w),
            )
            _dc_guard_trace.update(
                eligible=True,
                guarded_lambda={"home": _guarded_h, "away": _guarded_a},
                diagnostics=_guard_meta,
            )
            if _dcr.DC_LEAGUE_GUARD_MODE == "on":
                lam_home, lam_away = _guarded_h, _guarded_a
                _dc_guard_trace["used_guarded"] = True
            else:
                lam_home, lam_away = _legacy_h, _legacy_a
        else:
            lam_home, lam_away = _legacy_h, _legacy_a
        logger.info(
            f"[DC-Ratings] λ blend w={_dc_w}: home {_pre_h:.3f}→{lam_home:.3f} "
            f"(dc={_dc_lh}) | away {_pre_a:.3f}→{lam_away:.3f} (dc={_dc_la})"
        )
        if _dc_guard_trace["eligible"]:
            logger.info(
                f"[DC-Guard] mode={_dc_guard_trace['mode']} "
                f"guarded={_dc_guard_trace['guarded_lambda']} "
                f"diagnostics={_dc_guard_trace['diagnostics']}"
            )

    # ── NT x-confed market-λ anchor (audit 15769, cacat #1) ──────────────────
    # Ganti pendekatan lama "flip label 1x2 di market_service" (cuma menambal arah
    # 1x2 → EU/O-U/BTTS tetap DC-NT-bias + celah threshold 10-15pp). Kini: shrink λ
    # DC-NT → λ implied pasar SAAT DC-NT menentang PASAR LIKUID soal arah, di lintas-
    # konfederasi → SATU titik sebelum ensemble → p1x2/ou/eu/btts SEMUA koheren.
    # Trigger PASAR-saja (tanpa syarat LLM): pasar efisien adalah anchor yang tepat
    # saat model kita kontradiksi harga likuid (lihat audit DC-NT 54.5% — gagal
    # justru saat lawan pasar). Catatan arsitektur: titik ini SEBELUM LLM Turn 1
    # (_react_predict) → t1_1x2 belum ada; deferral LLM+pasar [0.6a] di market_service
    # jadi FALLBACK utk kasus no-ladder (λ pasar tak bisa diturunkan).
    # Syarat: dc_source=="nt", x-confed, DC-NT favorit ≠ favorit pasar, pasar unggulin
    # favoritnya ≥10pp di atas favorit DC-NT, ladder totals+spreads lengkap.
    # Hanya nyala utk NT x-confed ber-odds penuh (≈5/366) → DC-NT (54.5%) utuh di sisanya.
    _nt_market_anchored = False
    _lam_pre_anchor = None   # (λ_home, λ_away) pra-anchor → skala variance NB (cacat #5)
    _anchor_comp = None      # #8: pre/post-anchor prob+edge+compression (SINGLE_BOOK observasi)
    _market_lambda_meta = None   # #5: joint_lambda_1xbet fit meta (di-set ke poisson_data post-ensemble)
    if (_dc_w > 0 and _dc_lh and _dc_la
            and home_stats.get("dc_source") == "nt"):
        from backend.services.market_service import (
            market_implied_lambdas, market_implied_lambdas_joint_fit, NT_MARKET_ANCHOR_W)
        from backend.core.math.dc_ratings_nt import confederation_of as _conf_of
        _mlam_base = market_implied_lambdas(market_odds)
        # #5 PRODUCTION terbatas: joint_lambda_1xbet jadi anchor utama bila fit OK; fallback
        # ke base (totals+spreads) saat fit BAD / data tak lengkap. Shadow comparison disimpan.
        _jf = market_implied_lambdas_joint_fit(market_odds)
        _joint_on = (os.getenv("JOINT_LAMBDA_1X2_ENABLED", "true").lower() in ("1", "true", "yes")
                     and os.getenv("JOINT_LAMBDA_1X2_MODE", "production") == "production")
        _fb_on_bad = os.getenv("JOINT_LAMBDA_FALLBACK_ON_BAD_FIT", "true").lower() in ("1", "true", "yes")
        _fallback_used, _fallback_reason = False, None
        if _joint_on and _jf and (_jf["market_fit_quality"] != "BAD" or not _fb_on_bad):
            _mlam = (_jf["lambda_home"], _jf["lambda_away"])
        else:
            _mlam = _mlam_base
            _fallback_used = True
            _fallback_reason = ("fit_BAD" if (_jf and _jf["market_fit_quality"] == "BAD")
                                else "joint_unavailable" if not _jf else "joint_disabled")
        _market_lambda_meta = {
            "market_lambda_method": (_jf["market_lambda_method"] if (_jf and not _fallback_used)
                                     else "base_totals_spread"),
            "market_lambda_home": (_mlam[0] if _mlam else None),
            "market_lambda_away": (_mlam[1] if _mlam else None),
            "fit_error_1x2": (_jf or {}).get("fit_error_1x2"),
            "fit_error_totals": (_jf or {}).get("fit_error_totals"),
            "fit_error_spread": (_jf or {}).get("fit_error_spread"),
            "market_fit_quality": (_jf or {}).get("market_fit_quality"),
            "fallback_used": _fallback_used, "fallback_reason": _fallback_reason,
            "shadow_base_lambda": list(_mlam_base) if _mlam_base else None,
        }
        if _mlam_base and _jf:
            logger.info(
                f"[joint_lambda_1xbet] quality={_jf['market_fit_quality']} "
                f"fit(1x2={_jf['fit_error_1x2']},tot={_jf['fit_error_totals']},spr={_jf['fit_error_spread']}) "
                f"→ anchor=({_mlam[0]},{_mlam[1]}) {'FALLBACK('+str(_fallback_reason)+')' if _fallback_used else 'JOINT'} "
                f"| shadow base=({_mlam_base[0]},{_mlam_base[1]})")
        _h2h_o = (market_odds or {}).get("h2h") or {}
        if _mlam and _h2h_o.get("implied_home") is not None and _h2h_o.get("implied_away") is not None:
            _hc, _ac = _conf_of(home_team), _conf_of(away_team)
            _imp = {"Home": _h2h_o.get("implied_home"), "Draw": _h2h_o.get("implied_draw"),
                    "Away": _h2h_o.get("implied_away")}
            _mkt_fav = max((k for k in _imp if _imp[k] is not None), key=lambda k: _imp[k])
            _dc_fav = "Home" if lam_home >= lam_away else "Away"
            _mlam_fav = "Home" if _mlam[0] >= _mlam[1] else "Away"  # arah λ-pasar (spreads/totals)
            _lead_pp = ((_imp.get(_mkt_fav) or 0.0) - (_imp.get(_dc_fav) or 0.0)) * 100
            if (_hc and _ac and _hc != _ac          # lintas-konfederasi
                    and not _abl("nt_anchor")
                    and _dc_fav != _mkt_fav         # DC-NT menentang arah pasar (h2h)
                    and _mkt_fav == _mlam_fav       # cacat #2: h2h & ladder SEPAKAT arah
                    #   (cegah anchor ke arah SALAH saat sumber pasar konflik / ladder
                    #   mis-orientasi; juga skip kasus _mkt_fav=Draw yg semantik anchornya murky)
                    and _lead_pp >= 10.0):          # pasar unggulin favoritnya ≥10pp
                _ah, _aw = lam_home, lam_away
                lam_home = round((1 - NT_MARKET_ANCHOR_W) * lam_home + NT_MARKET_ANCHOR_W * _mlam[0], 3)
                lam_away = round((1 - NT_MARKET_ANCHOR_W) * lam_away + NT_MARKET_ANCHOR_W * _mlam[1], 3)
                _nt_market_anchored = True
                _lam_pre_anchor = (_ah, _aw)
                logger.info(
                    f"[NT-MktAnchor] x-confed DC-NT={_dc_fav} lawan pasar={_mkt_fav} "
                    f"(lead {_lead_pp:+.1f}pp): shrink λ w={NT_MARKET_ANCHOR_W} → mkt=({_mlam[0]:.2f},{_mlam[1]:.2f}); "
                    f"home {_ah:.3f}→{lam_home:.3f} | away {_aw:.3f}→{lam_away:.3f}"
                )
                # #8 anchor-compression: lacak pick PRE-anchor (arah model asli=_dc_fav) —
                # berapa edge-nya ditelan anchor? (jawab "model punya sinyal / cuma dikompres")
                try:
                    from backend.services.market_service import _poisson_hda as _phda
                    _idx = {"Home": 0, "Draw": 1, "Away": 2}[_dc_fav]
                    _pre_p = _phda(_ah, _aw)[_idx]
                    _post_p = _phda(lam_home, lam_away)[_idx]
                    _imp_dc = _imp.get(_dc_fav) or 0.0
                    _anchor_comp = {
                        "pick_pre_anchor": _dc_fav,
                        "pre_anchor_model_prob": round(_pre_p * 100, 2),
                        "post_anchor_model_prob": round(_post_p * 100, 2),
                        "pre_anchor_edge": round((_pre_p - _imp_dc) * 100, 2),
                        "post_anchor_edge": round((_post_p - _imp_dc) * 100, 2),
                        "anchor_compression": round((_pre_p - _post_p) * 100, 2),
                    }
                    logger.info(
                        f"[Anchor-Compression] pick_pre={_dc_fav} "
                        f"pre_edge={_anchor_comp['pre_anchor_edge']:+.1f}pp → "
                        f"post_edge={_anchor_comp['post_anchor_edge']:+.1f}pp "
                        f"(compression={_anchor_comp['anchor_compression']:+.1f}pp) — "
                        f"forward: cek apakah pick pre-anchor menang (sinyal nyata) atau kalah (phantom)"
                    )
                except Exception as _ace:
                    logger.warning(f"[Anchor-Compression] skip (non-critical): {_ace}")

            elif (_hc and _ac and _hc != _ac           # lintas-konfederasi
                    and not _abl("nt_amplify")
                    and _dc_fav == _mlam_fav            # arah model & market SAMA
                    and not _nt_market_anchored):       # belum di-anchor
                # ── NT Dominant-Amplify: arah sama tapi pasar jauh lebih ekstrem ──────
                # NT-MktAnchor hanya nyala saat arah BERLAWANAN (directional flip).
                # Kasus ini: DC-NT dan pasar SETUJU arah favorit, tapi pasar price
                # dominant team jauh lebih tinggi dari model (mis. Germany λ=2.58
                # tapi pasar 4.09 — DC-NT masih conservatif karena raw-stats dari
                # UEFA competitive matches).
                # Fix: nudge λ dominant 25% ke arah market. Satu-sisi (underdog TIDAK
                # disentuh) agar tidak circular full-blend. Blowout-gate di market_service
                # tetap melindungi Under picks jika ratio naik di atas threshold.
                _dom_is_home = lam_home >= lam_away
                _mod_dom = lam_home if _dom_is_home else lam_away
                _mkt_dom = _mlam[0] if _dom_is_home else _mlam[1]
                _mkt_total = _mlam[0] + _mlam[1]
                _mkt_frac = _mkt_dom / _mkt_total if _mkt_total > 0 else 0
                _dom_amp_ratio = _mkt_dom / max(0.01, _mod_dom)
                # Trigger: market fraction ≥65% (clearly lopsided) AND ratio ≥1.40 (≥40% gap)
                if _mkt_frac >= 0.65 and _dom_amp_ratio >= 1.40:
                    _NT_DOM_AMP_W = 0.25
                    _pre_dom = _mod_dom
                    _new_dom = round((1 - _NT_DOM_AMP_W) * _mod_dom + _NT_DOM_AMP_W * _mkt_dom, 3)
                    if _dom_is_home:
                        lam_home = _new_dom
                    else:
                        lam_away = _new_dom
                    logger.info(
                        f"[NT-DomAmplify] {'home' if _dom_is_home else 'away'} "
                        f"λ {_pre_dom:.3f}→{_new_dom:.3f} "
                        f"(mkt={_mkt_dom:.3f} frac={_mkt_frac:.0%} ratio={_dom_amp_ratio:.2f}) "
                        f"w={_NT_DOM_AMP_W} — DC-NT conservative on x-confed extreme gap"
                    )

    # Variance untuk NB: venue-specific fallback ke overall
    var_home = home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")
    var_away = away_stats.get("var_goals_away") or away_stats.get("var_goals_overall")

    # Cacat #5 (surgical): anchor bisa dorong λ sisi favorit > var historis → var<mean
    # → NB diam-diam fallback ke Poisson. Pulihkan HANYA saat itu terjadi, dgn skala
    # overdispersion pra-anchor (var/mean). JANGAN sentuh var yg sudah > mean — scaling
    # tanpa syarat menggelembungkan var (mis. 15769 var 3.09 utuh) → geser ensemble →
    # flip stat_fav di match near-balanced → EU/AH incoherent lagi (regresi cacat #1).
    if _nt_market_anchored and _lam_pre_anchor:
        _pre_h, _pre_a = _lam_pre_anchor
        if var_home and _pre_h > 0 and lam_home >= var_home:
            var_home = round(var_home * lam_home / _pre_h, 3)   # > lam_home (NB valid lagi)
        if var_away and _pre_a > 0 and lam_away >= var_away:
            var_away = round(var_away * lam_away / _pre_a, 3)

    # n_matches: minimum matches kedua tim → gate NB jika < 10 (variance tidak stabil)
    _n_mp_home = home_stats.get("matches_played") or None
    _n_mp_away = away_stats.get("matches_played") or None
    _n_min_matches = (
        min(x for x in [_n_mp_home, _n_mp_away] if x is not None)
        if any([_n_mp_home, _n_mp_away]) else None
    )

    _is_cup_match = bool(cup_context)
    _knockout_factor = 1.0
    if cup_context and cup_context.get("first_leg") is not None:
        _aggregate = cup_context.get("aggregate") or {}
        _knockout_factor = knockout_lambda_factor(
            match_league,
            _aggregate.get("leader"),
        )
        if _knockout_factor != 1.0:
            _pre_ko_lam = (lam_home, lam_away)
            lam_home = round(lam_home * _knockout_factor, 3)
            lam_away = round(lam_away * _knockout_factor, 3)
            logger.info(
                f"[Knockout] λ home {_pre_ko_lam[0]:.3f}→{lam_home:.3f} | "
                f"away {_pre_ko_lam[1]:.3f}→{lam_away:.3f} "
                f"(factor={_knockout_factor:.3f}, leader={_aggregate.get('leader')}, "
                f"{match_league})"
            )
    _is_nt_match = bool(match_league and match_league in _NT_COMPETITIONS)
    poisson_data = _compute_ensemble_markets(
        lam_home, lam_away, var_home, var_away,
        is_cup=_is_cup_match, n_matches=_n_min_matches,
        is_nt=_is_nt_match,
        match_league=match_league,
    )
    # Flag sumber λ DC ("league"/"nt") utk gate hilir — market_service pakai
    # "nt" sebagai syarat NT x-confed override (Poisson terkoreksi > LLM di situ).
    if _dc_w > 0 and _dc_lh and _dc_la:
        poisson_data["dc_source"] = home_stats.get("dc_source")
    poisson_data["nt_market_anchored"] = _nt_market_anchored
    poisson_data["knockout_lambda_factor"] = _knockout_factor
    poisson_data["dc_guard"] = _dc_guard_trace
    poisson_data["anchor_compression"] = _anchor_comp   # #8 SINGLE_BOOK observasi
    poisson_data["l5_def"] = _l5def                       # L5 defensive xGA momentum (shadow before/after)
    poisson_data["l5_adjusted"] = {"home": home_stats.get("l5_adjusted"),
                                   "away": away_stats.get("l5_adjusted")}   # form adj → disagreement flag (conf only)
    poisson_data["market_lambda_joint"] = _market_lambda_meta   # #5 joint_lambda_1xbet fit + fallback meta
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

    # 2. ReAct pipeline: Turn 1 (LLM direction) + Python market selection (no Turn 2 LLM call)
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
            player_module=player_module,
            cup_context=cup_context,
            home_ah_form=home_ah_form,
            away_ah_form=away_ah_form,
            log_queue=log_queue,
            use_llm_turn1=use_llm_turn1,
            match_league=match_league,
            league_ha_ratio=league_ha_ratio,
            home_btts_rate=home_btts_rate,
            away_btts_rate=away_btts_rate,
            ws_features=ws_features,
            vote_shadow=vote_shadow,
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
            # Observabilitas shadow — pemanggil (prediction_service) yang menulis
            # snapshot; None bila vote_shadow off / jalur legacy / sampling gagal total.
            "turn1_vote": debug.get("turn1_vote"),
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
        player_module=player_module,
        ws_features=ws_features,
        match_league=match_league,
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
                json_schema=_SINGLE_SHOT_SCHEMA,
                # Single-shot fallback menghasilkan SELURUH prediksi saat ReAct gagal
                # → jalur keputusan, bukan naratif. Ikut dapat reasoning.
                allow_thinking=True,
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
                    off = (
                        round((xg_l5 - xg_pm) / xg_pm * 100, 1)
                        if xg_l5 is not None and xg_pm is not None and xg_pm > 0
                        else None
                    )
                    def_ = (
                        round((xga_pm - xga_l5) / xga_pm * 100, 1)
                        if xga_l5 is not None and xga_pm is not None and xga_pm > 0
                        else None
                    )
                    return off, def_
                _ss_h_off, _ss_h_def = _calc_mom_ss(home_stats)
                _ss_a_off, _ss_a_def = _calc_mom_ss(away_stats)
                _ss_h_xga = float(_first_not_none(
                    home_stats.get("xga_home_pm"),
                    home_stats.get("xga_per_match"),
                    0,
                ))
                _ss_a_xga = float(_first_not_none(
                    away_stats.get("xga_away_pm"),
                    away_stats.get("xga_per_match"),
                    0,
                ))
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
                    turn1_ou_conv="",
                    turn1_ah_side="",
                    # Jalur single-shot: arah 1x2 datang dari JSON single-shot,
                    # BUKAN Turn 1 ReAct — dan tak ada conviction sama sekali.
                    # Harus terbedakan dari `off` (tak ada arah LLM) maupun dari
                    # arm ReAct mana pun saat mengaudit korpus.
                    turn1_arm="single_shot",
                    turn1_conv_src="none",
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
                    # SC composite features (SPT→BTTS, CAI/TCI→AH)
                    home_sc_features=home_stats.get("sc_features"),
                    away_sc_features=away_stats.get("sc_features"),
                    home_aerial_def=home_stats.get("sc_aerial_duels_won_pct"),
                    away_aerial_def=away_stats.get("sc_aerial_duels_won_pct"),
                    # DCI inputs
                    home_ppda=home_stats.get("ppda"),
                    away_ppda=away_stats.get("ppda"),
                    home_xg_home_pm=home_stats.get("xg_home_pm"),
                    away_xg_away_pm=away_stats.get("xg_away_pm"),
                    home_gf_home_pm=home_stats.get("gf_home_pm") or home_stats.get("avg_goals_for"),
                    away_gf_away_pm=away_stats.get("gf_away_pm") or away_stats.get("avg_goals_for"),
                    home_position=home_stats.get("standing_position"),
                    away_position=away_stats.get("standing_position"),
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
