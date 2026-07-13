"""
Backtest LLM 1x2 direction picks vs Poisson vs actual.
Bypass full prediction pipeline — call Ollama directly for speed.
Usage: venv/bin/python -u backtest_llm_1x2.py [--limit 20] [--model qwen3.5:4b]
"""
import argparse
import os
import re
import sys
import time
import json

# Setup path
sys.path.insert(0, os.path.dirname(__file__))

from backend.models.database import SessionLocal, Match, TeamStats, Standing, HeadToHead
from backend.services.form_calculator import calculate_form, calculate_record, calculate_goal_streaks
from backend.core.formatters.team import _format_team_section
from backend.core.formatters.h2h import _format_h2h
from backend.core.math.ensemble import _compute_ensemble_markets

# ── Ollama client ──
from dotenv import load_dotenv
load_dotenv()
import ollama
_OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
_client = ollama.Client(host=_OLLAMA_HOST)

SYSTEM_PROMPT = (
    "You are a football analyst. Read the match data and give a short analysis "
    "(max 80 words). Then output exactly these 3 lines:\n"
    "Overall assessment: [Home advantage / Close match / Away likely]\n"
    "1X2 pick: [Home / Draw / Away]\n"
    "AH side: [Home / Away]"
)

# ── ESPN→TeamStats name map (copied from prediction_service.py) ──
_ESPN_TO_TS = {
    "Wolverhampton Wanderers": "Wolves",
    "Brighton & Hove Albion": "Brighton",
    "AFC Bournemouth": "Bournemouth",
    "Nottingham Forest": "Nott'ham Forest",
    "Leeds United": "Leeds",
    "West Ham United": "West Ham",
    "Newcastle United": "Newcastle",
    "Tottenham Hotspur": "Spurs",
    "Leicester City": "Leicester",
    "Manchester United": "Manchester Utd",
    "Manchester City": "Manchester City",
    "Sheffield United": "Sheffield Utd",
}


def _get_stats(db, team_name: str, league: str) -> dict:
    """Simplified stat loader."""
    stats = db.query(TeamStats).filter(
        TeamStats.team_name == team_name, TeamStats.league == league
    ).first()
    if not stats and team_name in _ESPN_TO_TS:
        mapped = _ESPN_TO_TS[team_name]
        if mapped:
            stats = db.query(TeamStats).filter(
                TeamStats.team_name == mapped, TeamStats.league == league
            ).first()
    if not stats:
        from difflib import SequenceMatcher
        rows = db.query(TeamStats).filter(TeamStats.league == league).all()
        best, best_s = None, 0.0
        for r in rows:
            s = SequenceMatcher(None, team_name.lower(), r.team_name.lower()).ratio()
            if s > best_s:
                best_s, best = s, r
        if best_s >= 0.75:
            stats = best
    if not stats:
        return {}
    d = {c.key: getattr(stats, c.key) for c in stats.__table__.columns}
    # Standing
    standing = db.query(Standing).filter(
        Standing.team_name == (stats.team_name or team_name),
        Standing.league == league,
    ).first()
    if standing:
        d["standing_position"] = standing.position
        d["standing_points"] = standing.points
    return d


def _get_h2h(db, home: str, away: str) -> list[dict]:
    rows = db.query(HeadToHead).filter(
        HeadToHead.home_team.in_([home, away]),
        HeadToHead.away_team.in_([home, away]),
    ).order_by(HeadToHead.match_date.desc()).limit(10).all()
    return [{"home_team": r.home_team, "away_team": r.away_team,
             "home_score": r.home_score, "away_score": r.away_score,
             "match_date": str(r.match_date), "league": r.competition} for r in rows]


def _build_prompt(home: str, away: str, league: str,
                  home_stats: dict, away_stats: dict,
                  home_record: dict, away_record: dict,
                  home_streaks: dict, away_streaks: dict,
                  h2h: list[dict]) -> str:
    hs = _format_team_section(home, home_stats, home_record, home_streaks, "HOME")
    aws = _format_team_section(away, away_stats, away_record, away_streaks, "AWAY")
    h2h_s = _format_h2h(home, away, h2h)
    return (
        f"MATCH: {home} vs {away} | {league}\n"
        f"{hs}\n\n{aws}\n\n{h2h_s}\n"
        f"Write max 80 words. Then output exactly:\n"
        f"Overall assessment: [Home advantage / Close match / Away likely]\n"
        f"1X2 pick: [Home / Draw / Away]\n"
        f"AH side: [Home / Away]"
    )


def _call_llm(prompt: str, model: str) -> str:
    resp = ""
    for chunk in _client.chat(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        stream=True,
        think=False,
        options={"temperature": 0.1, "top_p": 0.90, "num_predict": 250, "num_ctx": 2048},
    ):
        resp += chunk["message"]["content"]
    # Strip think blocks
    resp = re.sub(r"<think>.*?</think>", "", resp, flags=re.DOTALL).strip()
    return resp


def _parse_1x2(text: str) -> str:
    m = re.search(r"1[Xx]2\s+pick\s*:\s*(\w+)", text, re.IGNORECASE)
    if not m:
        return ""
    v = m.group(1).strip().lower()
    if v == "home": return "Home"
    if v == "away": return "Away"
    if v in ("draw", "x"): return "Draw"
    return ""


def _poisson_direction(db, match, home_stats, away_stats) -> str:
    """Get Poisson 1x2 direction from ensemble model."""
    h_xg = home_stats.get("xg_home_last5") or home_stats.get("xg_home_pm") or home_stats.get("xg_per_match")
    a_xg = away_stats.get("xg_away_last5") or away_stats.get("xg_away_pm") or away_stats.get("xg_per_match")
    h_gf = home_stats.get("gf_home_pm") or home_stats.get("avg_goals_for") or 1.3
    a_gf = away_stats.get("gf_away_pm") or away_stats.get("avg_goals_for") or 1.1
    lam_h = float(h_xg or h_gf)
    lam_a = float(a_xg or a_gf)
    try:
        poisson = _compute_ensemble_markets(lam_h, lam_a)
        p1x2 = poisson.get("p1x2", {})
        ph = float(p1x2.get("home", 33.3))
        pa = float(p1x2.get("away", 33.3))
        return "Home" if ph >= pa else "Away"
    except Exception:
        return "Home" if lam_h >= lam_a else "Away"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--model", type=str, default="qwen3.5:4b")
    parser.add_argument("--league", type=str, default="Premier League")
    args = parser.parse_args()

    db = SessionLocal()
    all_matches = db.query(Match).filter(
        Match.league == args.league,
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.match_date >= "2025-08-01",
    ).order_by(Match.match_date.desc()).all()
    # De-duplicate (DB can have duplicate rows for same fixture)
    seen = set()
    matches = []
    for m in all_matches:
        key = (m.home_team, m.away_team, str(m.match_date))
        if key not in seen:
            seen.add(key)
            matches.append(m)
    matches = matches[:args.limit]

    print(f"\n{'='*70}")
    print(f"  LLM 1x2 BACKTEST — {len(matches)} matches | model={args.model}")
    print(f"{'='*70}\n")

    results = []
    for i, m in enumerate(matches, 1):
        home, away = m.home_team, m.away_team
        actual_total = (m.home_score or 0) + (m.away_score or 0)
        actual = "Home" if m.home_score > m.away_score else ("Draw" if m.home_score == m.away_score else "Away")

        # Load data
        hs = _get_stats(db, home, m.league)
        aws = _get_stats(db, away, m.league)
        hr = calculate_record(home, m.league, db)
        ar = calculate_record(away, m.league, db)
        h_streaks = calculate_goal_streaks(home, m.league, db)
        a_streaks = calculate_goal_streaks(away, m.league, db)
        h2h = _get_h2h(db, home, away)

        # Form string for stats dict
        form_h = calculate_form(home, m.league, db)
        form_a = calculate_form(away, m.league, db)
        hs["form"] = form_h
        aws["form"] = form_a

        # Poisson direction
        poisson_dir = _poisson_direction(db, m, hs, aws)

        # Build prompt & call LLM
        prompt = _build_prompt(home, away, m.league, hs, aws, hr, ar, h_streaks, a_streaks, h2h)
        t0 = time.time()
        try:
            llm_raw = _call_llm(prompt, args.model)
            elapsed = time.time() - t0
        except Exception as e:
            print(f"[{i:3d}/{len(matches)}] {home} vs {away} — LLM error: {e}")
            continue

        llm_pick = _parse_1x2(llm_raw)
        if not llm_pick:
            # Try fallback: look for Home/Away/Draw as standalone word at end
            lines = llm_raw.strip().split("\n")
            for line in reversed(lines):
                for w in ["Home", "Away", "Draw"]:
                    if w.lower() in line.lower():
                        llm_pick = w
                        break
                if llm_pick:
                    break

        llm_ok = "✓" if llm_pick == actual else "✗"
        poi_ok = "✓" if poisson_dir == actual else "✗"

        results.append({
            "match": f"{home} vs {away}",
            "score": f"{m.home_score}-{m.away_score}",
            "actual": actual,
            "llm": llm_pick or "n/a",
            "poisson": poisson_dir,
            "llm_correct": llm_pick == actual,
            "poisson_correct": poisson_dir == actual,
            "elapsed": elapsed,
        })

        print(
            f"[{i:3d}/{len(matches)}] {home} vs {away} {m.home_score}-{m.away_score} "
            f"| LLM={llm_pick or 'n/a'}({llm_ok}) Poi={poisson_dir}({poi_ok}) "
            f"actual={actual} [{elapsed:.0f}s]"
        )

    db.close()

    # Summary
    if not results:
        print("No results.")
        return

    n = len(results)
    llm_c = sum(1 for r in results if r["llm_correct"])
    poi_c = sum(1 for r in results if r["poisson_correct"])
    llm_na = sum(1 for r in results if r["llm"] == "n/a")
    avg_t = sum(r["elapsed"] for r in results) / n

    print(f"\n{'='*70}")
    print(f"  RESULTS ({n} matches)")
    print(f"{'='*70}")
    print(f"  LLM ({args.model}):  {llm_c}/{n} ({llm_c/n*100:.1f}%) — {llm_na} n/a")
    print(f"  Poisson:           {poi_c}/{n} ({poi_c/n*100:.1f}%)")
    print(f"  Avg LLM time:      {avg_t:.0f}s")
    print(f"  Winner:            {'LLM' if llm_c > poi_c else 'Poisson' if poi_c > llm_c else 'TIE'} "
          f"({'+' if llm_c > poi_c else ''}{llm_c - poi_c})")

    # Disagreements detail
    disagree = [r for r in results if r["llm"] != r["poisson"] and r["llm"] != "n/a"]
    if disagree:
        print(f"\n  Disagreements ({len(disagree)}):")
        llm_wins = sum(1 for r in disagree if r["llm_correct"] and not r["poisson_correct"])
        poi_wins = sum(1 for r in disagree if r["poisson_correct"] and not r["llm_correct"])
        print(f"    LLM right, Poisson wrong: {llm_wins}")
        print(f"    Poisson right, LLM wrong: {poi_wins}")
        for r in disagree:
            l_tag = "✓" if r["llm_correct"] else "✗"
            p_tag = "✓" if r["poisson_correct"] else "✗"
            print(f"    {r['match']:<40} {r['score']} LLM={r['llm']}({l_tag}) Poi={r['poisson']}({p_tag}) act={r['actual']}")

    print(f"{'='*70}\n")


if __name__ == "__main__":
    main()
