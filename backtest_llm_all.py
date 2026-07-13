"""
Backtest LLM 1x2 across ALL leagues — top 5, European cups, international.
Saves results to backtest_llm_results.json for later analysis.
Usage: venv/bin/python -u backtest_llm_all.py [--model qwen3.5:4b]
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))

from backend.models.database import SessionLocal, Match, TeamStats, Standing, HeadToHead
from backend.services.form_calculator import calculate_form, calculate_record, calculate_goal_streaks
from backend.core.formatters.team import _format_team_section
from backend.core.formatters.h2h import _format_h2h
from backend.core.math.ensemble import _compute_ensemble_markets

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

ALL_LEAGUES = [
    # Top 5
    "Premier League",
    "La Liga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    # European cups
    "Champions League",
    "Europa League",
    "Conference League",
    # International
    "UEFA WC Qualifiers",
    "FIFA Friendlies",
    "CAF WC Qualifiers",
    "CONCACAF WC Qualifiers",
    "CONMEBOL WC Qualifiers",
    "AFC WC Qualifiers",
]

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

RESULTS_FILE = "backtest_llm_results.json"


def _get_stats(db, team_name: str, league: str) -> dict:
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


def _build_prompt(home, away, league, hs, aws, hr, ar, h_str, a_str, h2h):
    hs_txt = _format_team_section(home, hs, hr, h_str, "HOME")
    aws_txt = _format_team_section(away, aws, ar, a_str, "AWAY")
    h2h_txt = _format_h2h(home, away, h2h)
    return (
        f"MATCH: {home} vs {away} | {league}\n"
        f"{hs_txt}\n\n{aws_txt}\n\n{h2h_txt}\n"
        f"Write max 80 words. Then output exactly:\n"
        f"Overall assessment: [Home advantage / Close match / Away likely]\n"
        f"1X2 pick: [Home / Draw / Away]\n"
        f"AH side: [Home / Away]"
    )


def _call_llm(prompt: str, model: str, timeout: int = 120) -> str:
    import threading

    result_holder = {"resp": "", "error": None, "done": False}

    def _run():
        try:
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
            result_holder["resp"] = resp
        except Exception as e:
            result_holder["error"] = e
        finally:
            result_holder["done"] = True

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=timeout)

    if not result_holder["done"]:
        raise TimeoutError(f"LLM call exceeded {timeout}s")
    if result_holder["error"]:
        raise result_holder["error"]

    resp = result_holder["resp"]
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


def _parse_1x2_fallback(text: str) -> str:
    pick = _parse_1x2(text)
    if pick:
        return pick
    lines = text.strip().split("\n")
    for line in reversed(lines):
        for w in ["Home", "Away", "Draw"]:
            if w.lower() in line.lower():
                return w
    return ""


def _poisson_direction(home_stats, away_stats) -> str:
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


def _get_unique_matches(db, league: str) -> list:
    all_m = db.query(Match).filter(
        Match.league == league,
        Match.status == "finished",
        Match.home_score.isnot(None),
        Match.match_date >= "2025-08-01",
    ).order_by(Match.match_date.desc()).all()
    seen = set()
    unique = []
    for m in all_m:
        key = (m.home_team, m.away_team, str(m.match_date))
        if key not in seen:
            seen.add(key)
            unique.append(m)
    return unique


def run_league(db, league: str, model: str, global_idx: int, global_total: int) -> list[dict]:
    matches = _get_unique_matches(db, league)
    if not matches:
        print(f"\n  [{league}] No finished matches, skipping.", flush=True)
        return []

    print(f"\n{'─'*70}", flush=True)
    print(f"  {league} — {len(matches)} matches", flush=True)
    print(f"{'─'*70}", flush=True)

    results = []
    for i, m in enumerate(matches, 1):
        global_idx += 1
        home, away = m.home_team, m.away_team
        actual = "Home" if m.home_score > m.away_score else ("Draw" if m.home_score == m.away_score else "Away")

        hs = _get_stats(db, home, m.league)
        aws = _get_stats(db, away, m.league)
        hr = calculate_record(home, m.league, db)
        ar = calculate_record(away, m.league, db)
        h_str = calculate_goal_streaks(home, m.league, db)
        a_str = calculate_goal_streaks(away, m.league, db)
        h2h = _get_h2h(db, home, away)
        hs["form"] = calculate_form(home, m.league, db)
        aws["form"] = calculate_form(away, m.league, db)

        poisson_dir = _poisson_direction(hs, aws)
        has_stats = bool(hs.get("xg_per_match") or hs.get("avg_goals_for"))

        prompt = _build_prompt(home, away, m.league, hs, aws, hr, ar, h_str, a_str, h2h)
        t0 = time.time()
        try:
            llm_raw = _call_llm(prompt, model)
            elapsed = time.time() - t0
        except Exception as e:
            print(f"  [{global_idx:4d}/{global_total}] {home} vs {away} — LLM error: {e}", flush=True)
            global_idx_holder[0] = global_idx
            continue

        llm_pick = _parse_1x2_fallback(llm_raw)

        llm_ok = "✓" if llm_pick == actual else "✗"
        poi_ok = "✓" if poisson_dir == actual else "✗"

        results.append({
            "league": league,
            "match": f"{home} vs {away}",
            "score": f"{m.home_score}-{m.away_score}",
            "actual": actual,
            "llm": llm_pick or "n/a",
            "poisson": poisson_dir,
            "llm_correct": llm_pick == actual,
            "poisson_correct": poisson_dir == actual,
            "has_stats": has_stats,
            "elapsed": round(elapsed, 1),
        })

        print(
            f"  [{global_idx:4d}/{global_total}] {home} vs {away} {m.home_score}-{m.away_score} "
            f"| LLM={llm_pick or 'n/a'}({llm_ok}) Poi={poisson_dir}({poi_ok}) "
            f"act={actual} [{elapsed:.0f}s]",
            flush=True
        )

    global_idx_holder[0] = global_idx
    return results


# Mutable holder for global index across leagues
global_idx_holder = [0]


def print_league_summary(league: str, results: list[dict]):
    n = len(results)
    if n == 0:
        return
    llm_c = sum(1 for r in results if r["llm_correct"])
    poi_c = sum(1 for r in results if r["poisson_correct"])
    llm_na = sum(1 for r in results if r["llm"] == "n/a")
    llm_pct = llm_c / n * 100
    poi_pct = poi_c / n * 100
    diff = llm_c - poi_c
    sign = "+" if diff > 0 else ""

    disagree = [r for r in results if r["llm"] != r["poisson"] and r["llm"] != "n/a"]
    d_llm = sum(1 for r in disagree if r["llm_correct"] and not r["poisson_correct"])
    d_poi = sum(1 for r in disagree if r["poisson_correct"] and not r["llm_correct"])

    bar_l = "█" * int(llm_pct / 5) + "░" * (20 - int(llm_pct / 5))
    bar_p = "█" * int(poi_pct / 5) + "░" * (20 - int(poi_pct / 5))

    print(f"  {league:<30} n={n:>4}")
    print(f"    LLM:     {llm_c:>4}/{n:<4} {llm_pct:5.1f}%  {bar_l}  na={llm_na}")
    print(f"    Poisson: {poi_c:>4}/{n:<4} {poi_pct:5.1f}%  {bar_p}")
    print(f"    Δ={sign}{diff}  disagree={len(disagree)} (LLM:{d_llm} Poi:{d_poi})")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=str, default="qwen3.5:4b")
    args = parser.parse_args()

    db = SessionLocal()

    # Count total matches across all leagues
    total = 0
    league_counts = {}
    for league in ALL_LEAGUES:
        matches = _get_unique_matches(db, league)
        league_counts[league] = len(matches)
        total += len(matches)

    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n{'='*70}")
    print(f"  LLM 1x2 BACKTEST — ALL LEAGUES")
    print(f"  Model: {args.model} | Total: {total} matches | ETA: ~{total*21//3600}h{(total*21%3600)//60}m")
    print(f"  Started: {started}")
    print(f"{'='*70}")
    for league in ALL_LEAGUES:
        print(f"    {league:<35} {league_counts[league]:>4} matches")
    print(f"    {'─'*40}")
    print(f"    {'TOTAL':<35} {total:>4} matches")
    print(f"{'='*70}\n", flush=True)

    # ── Resume: load previous results and skip completed leagues ──
    all_results = {}
    flat_results = []
    completed_leagues = set()

    if os.path.exists(RESULTS_FILE):
        try:
            with open(RESULTS_FILE) as f:
                prev = json.load(f)
            prev_results = prev.get("results", [])
            # Group by league, count expected vs actual
            from collections import Counter
            prev_league_counts = Counter(r["league"] for r in prev_results)
            for league, count in prev_league_counts.items():
                if league in league_counts and count >= league_counts[league]:
                    # This league was fully completed
                    completed_leagues.add(league)
                    league_results = [r for r in prev_results if r["league"] == league]
                    all_results[league] = league_results
                    flat_results.extend(league_results)
            if completed_leagues:
                print(f"  ▶ Resuming — {len(completed_leagues)} leagues already done: {', '.join(completed_leagues)}")
                print(f"  ▶ {len(flat_results)} matches loaded from previous run", flush=True)
            started = prev.get("started", started)
        except Exception:
            pass

    global_idx_holder[0] = len(flat_results)

    for league in ALL_LEAGUES:
        if league_counts[league] == 0:
            continue
        if league in completed_leagues:
            continue
        results = run_league(db, league, args.model, global_idx_holder[0], total)
        all_results[league] = results
        flat_results.extend(results)

        # Save intermediate results after each league
        _save_results(flat_results, args.model, started)

    db.close()

    # ── Grand Summary ──
    print(f"\n\n{'='*70}")
    print(f"  GRAND SUMMARY — {len(flat_results)} matches across {len(all_results)} leagues")
    print(f"{'='*70}\n")

    # Per-league table
    for league in ALL_LEAGUES:
        if league in all_results and all_results[league]:
            print_league_summary(league, all_results[league])
            print()

    # Category summaries
    cats = {
        "Top 5 Domestic": ["Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1"],
        "European Cups": ["Champions League", "Europa League", "Conference League"],
        "International": ["UEFA WC Qualifiers", "FIFA Friendlies", "CAF WC Qualifiers",
                          "CONCACAF WC Qualifiers", "CONMEBOL WC Qualifiers", "AFC WC Qualifiers"],
    }

    print(f"{'─'*70}")
    print(f"  BY CATEGORY")
    print(f"{'─'*70}\n")

    for cat_name, cat_leagues in cats.items():
        cat_results = [r for r in flat_results if r["league"] in cat_leagues]
        if not cat_results:
            continue
        n = len(cat_results)
        llm_c = sum(1 for r in cat_results if r["llm_correct"])
        poi_c = sum(1 for r in cat_results if r["poisson_correct"])
        disagree = [r for r in cat_results if r["llm"] != r["poisson"] and r["llm"] != "n/a"]
        d_llm = sum(1 for r in disagree if r["llm_correct"] and not r["poisson_correct"])
        d_poi = sum(1 for r in disagree if r["poisson_correct"] and not r["llm_correct"])
        diff = llm_c - poi_c
        sign = "+" if diff > 0 else ""
        print(f"  {cat_name:<20} LLM={llm_c}/{n} ({llm_c/n*100:.1f}%)  Poi={poi_c}/{n} ({poi_c/n*100:.1f}%)  Δ={sign}{diff}  disagree LLM:{d_llm} Poi:{d_poi}")

    # With stats vs without stats
    with_stats = [r for r in flat_results if r["has_stats"]]
    no_stats = [r for r in flat_results if not r["has_stats"]]

    print(f"\n{'─'*70}")
    print(f"  BY DATA AVAILABILITY")
    print(f"{'─'*70}\n")

    for label, subset in [("With TeamStats", with_stats), ("No TeamStats", no_stats)]:
        if not subset:
            continue
        n = len(subset)
        llm_c = sum(1 for r in subset if r["llm_correct"])
        poi_c = sum(1 for r in subset if r["poisson_correct"])
        diff = llm_c - poi_c
        sign = "+" if diff > 0 else ""
        print(f"  {label:<20} n={n:>4}  LLM={llm_c}/{n} ({llm_c/n*100:.1f}%)  Poi={poi_c}/{n} ({poi_c/n*100:.1f}%)  Δ={sign}{diff}")

    # Overall
    n = len(flat_results)
    llm_c = sum(1 for r in flat_results if r["llm_correct"])
    poi_c = sum(1 for r in flat_results if r["poisson_correct"])
    llm_na = sum(1 for r in flat_results if r["llm"] == "n/a")
    avg_t = sum(r["elapsed"] for r in flat_results) / n if n else 0
    diff = llm_c - poi_c
    sign = "+" if diff > 0 else ""

    print(f"\n{'='*70}")
    print(f"  OVERALL: {n} matches")
    print(f"{'='*70}")
    print(f"  LLM ({args.model}):  {llm_c}/{n} ({llm_c/n*100:.1f}%) — {llm_na} n/a")
    print(f"  Poisson:           {poi_c}/{n} ({poi_c/n*100:.1f}%)")
    print(f"  Avg LLM time:      {avg_t:.0f}s")
    print(f"  Winner:            {'LLM' if llm_c > poi_c else 'Poisson' if poi_c > llm_c else 'TIE'} ({sign}{diff})")
    print(f"  Finished:          {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*70}\n")

    _save_results(flat_results, args.model, started)
    print(f"  Results saved to {RESULTS_FILE}", flush=True)


def _save_results(results: list[dict], model: str, started: str):
    n = len(results)
    llm_c = sum(1 for r in results if r["llm_correct"])
    poi_c = sum(1 for r in results if r["poisson_correct"])
    output = {
        "model": model,
        "started": started,
        "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_matches": n,
        "llm_correct": llm_c,
        "poisson_correct": poi_c,
        "llm_pct": round(llm_c / n * 100, 1) if n else 0,
        "poisson_pct": round(poi_c / n * 100, 1) if n else 0,
        "results": results,
    }
    with open(RESULTS_FILE, "w") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
