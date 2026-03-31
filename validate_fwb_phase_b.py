"""
Phase B: Pipeline simulation without LLM calls.
Calls _python_select_markets() twice per match (Framework B vs Poisson-only)
using existing LLM picks from backtest_llm_results.json + DB data.

Tests: confidence calibration, AH cascade, BB impact, O/U & BTTS independence.

Usage: venv/bin/python -u validate_fwb_phase_b.py
"""
import json
import math
import os
import sys
import time
from collections import defaultdict
from difflib import SequenceMatcher

sys.path.insert(0, os.path.dirname(__file__))

from dotenv import load_dotenv
load_dotenv()

from backend.models.database import (
    SessionLocal, Match, TeamStats, MatchOdds, HeadToHead, Standing,
)
from backend.services.form_calculator import (
    calculate_form, calculate_record, calculate_goal_streaks,
)
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.services.market_service import _python_select_markets

RESULTS_FILE = "backtest_llm_results.json"
OUTPUT_FILE = "validate_fwb_phase_b_results.json"

# ── Name mapping (same as backtest_llm_all.py) ──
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

_CUP_LEAGUES = {
    "Champions League", "Europa League", "Conference League",
    "FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
    "DFB-Pokal", "Coupe de France",
}

_NT_LEAGUES = {
    "FIFA Friendlies", "UEFA WC Qualifiers", "CAF WC Qualifiers",
    "CONCACAF WC Qualifiers", "CONMEBOL WC Qualifiers", "AFC WC Qualifiers",
    "UEFA Nations League", "Copa America", "Euro",
}


def _get_stats(db, team_name: str, league: str):
    """Load TeamStats with fuzzy matching."""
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
        # Try "National Team" fallback for NT competitions
        if league in _NT_LEAGUES:
            stats = db.query(TeamStats).filter(
                TeamStats.team_name == team_name,
                TeamStats.league == "National Team",
            ).first()
    if not stats:
        rows = db.query(TeamStats).filter(TeamStats.league == league).all()
        if not rows and league in _NT_LEAGUES:
            rows = db.query(TeamStats).filter(
                TeamStats.league == "National Team"
            ).all()
        best, best_s = None, 0.0
        for r in rows:
            s = SequenceMatcher(None, team_name.lower(), r.team_name.lower()).ratio()
            if s > best_s:
                best_s, best = s, r
        if best_s >= 0.65:
            stats = best
    return stats


def _get_lambdas(stats, venue: str) -> float:
    """Get lambda for a team at a venue, same priority as prediction_service."""
    if not stats:
        return 1.2
    if venue == "home":
        l5 = getattr(stats, "xg_home_last5", None) or getattr(stats, "gf_home_last5", None)
        pm = getattr(stats, "xg_home_pm", None) or getattr(stats, "gf_home_pm", None)
    else:
        l5 = getattr(stats, "xg_away_last5", None) or getattr(stats, "gf_away_last5", None)
        pm = getattr(stats, "xg_away_pm", None) or getattr(stats, "gf_away_pm", None)
    overall_l5 = getattr(stats, "xg_per_match", None) or getattr(stats, "avg_goals_for", None)
    return float(l5 or pm or overall_l5 or 1.2)


def _get_h2h(db, home: str, away: str) -> list[dict]:
    rows = db.query(HeadToHead).filter(
        HeadToHead.home_team.in_([home, away]),
        HeadToHead.away_team.in_([home, away]),
    ).order_by(HeadToHead.match_date.desc()).limit(10).all()
    return [{"home_team": r.home_team, "away_team": r.away_team,
             "home_score": r.home_score, "away_score": r.away_score,
             "match_date": str(r.match_date), "league": r.competition} for r in rows]


def _get_odds(db, match_id: int) -> dict | None:
    """Load odds from MatchOdds as market_odds dict."""
    rows = db.query(MatchOdds).filter(MatchOdds.match_id == match_id).all()
    if not rows:
        return None
    odds_dict = {}
    for r in rows:
        key = r.market
        if key not in odds_dict:
            odds_dict[key] = []
        odds_dict[key].append({
            "name": r.bookmaker,
            "odds": {"home": r.home_odds, "draw": r.draw_odds, "away": r.away_odds}
            if r.draw_odds else {"home": r.home_odds, "away": r.away_odds},
        })
    return odds_dict if odds_dict else None


def _find_match(db, home: str, away: str, league: str) -> Match | None:
    """Find match in DB by names + league."""
    m = db.query(Match).filter(
        Match.home_team == home,
        Match.away_team == away,
        Match.league == league,
        Match.status == "finished",
    ).order_by(Match.match_date.desc()).first()
    return m


def _eval_1x2(pick: str, hs: int, as_: int) -> bool | None:
    actual = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
    return pick == actual


def _eval_ou(pred_str: str, hs: int, as_: int) -> bool | None:
    parts = pred_str.split()
    if len(parts) != 2:
        return None
    direction, line = parts[0], float(parts[1])
    total = hs + as_
    if direction == "Over":
        return total > line
    elif direction == "Under":
        return total < line
    return None


def _eval_btts(pred_str: str, hs: int, as_: int) -> bool | None:
    btts_actual = hs > 0 and as_ > 0
    return (pred_str == "Yes") == btts_actual


def _eval_ah(pred_str: str, hs: int, as_: int) -> bool | None:
    parts = pred_str.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None

    def _adj(l):
        return (hs + l) - as_ if side == "Home" else (as_ + l) - hs

    frac = abs(abs(line) % 1)
    is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01
    if is_quarter:
        low, high = line - 0.25, line + 0.25
        ad_low, ad_high = _adj(low), _adj(high)
        is_whole_low = abs(low - round(low)) < 1e-9
        is_whole_high = abs(high - round(high)) < 1e-9
        push_low = is_whole_low and abs(ad_low) < 1e-9
        push_high = is_whole_high and abs(ad_high) < 1e-9
        win_low = ad_low > 1e-9
        win_high = ad_high > 1e-9
        if win_low and win_high:
            return True
        if not win_low and not push_low and not win_high and not push_high:
            return False
        if (win_low and push_high) or (push_low and win_high):
            return True
        if (not win_low and not push_low and push_high) or (push_low and not win_high and not push_high):
            return False
        return None
    else:
        adj_diff = _adj(line)
        if abs(adj_diff) < 1e-9:
            return None
        return adj_diff > 0


def _eval_eu(pred_str: str, hs: int, as_: int) -> bool | None:
    parts = pred_str.split()
    if len(parts) != 2:
        return None
    side, line = parts[0], float(parts[1])
    if side not in ("Home", "Away"):
        return None
    adj = (hs + line) - as_ if side == "Home" else (as_ + line) - hs
    return adj > 0


def _classify_scenario(llm: str, poisson: str) -> str:
    if llm == poisson:
        return "AGREE"
    if llm == "Draw" and poisson == "Away":
        return "SCENARIO_D"
    if llm == "Draw" and poisson == "Home":
        return "SCENARIO_C"
    return "DISAGREE_HA"


def _map_verdict(llm_pick: str) -> str:
    if llm_pick == "Home":
        return "Home advantage"
    elif llm_pick == "Away":
        return "Away likely"
    return "Close match"


def wilson_ci(correct: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total == 0:
        return (0.0, 0.0)
    p = correct / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    spread = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return (max(0, centre - spread), min(1, centre + spread))


def mcnemar_test(n_01: int, n_10: int) -> float:
    """McNemar's test p-value (chi-squared approximation)."""
    if n_01 + n_10 == 0:
        return 1.0
    chi2 = (abs(n_01 - n_10) - 1) ** 2 / (n_01 + n_10)
    # Approximate p-value from chi-squared(1)
    from math import erfc, sqrt
    return erfc(sqrt(chi2 / 2))


def main():
    with open(RESULTS_FILE) as f:
        data = json.load(f)
    results = data["results"]

    db = SessionLocal()
    t0 = time.time()

    print(f"\n{'='*80}")
    print(f"  PHASE B: PIPELINE SIMULATION — {len(results)} matches")
    print(f"  Calling _python_select_markets() 2x per match (FwB vs Poi-only)")
    print(f"{'='*80}\n")

    all_records = []
    skipped = 0
    found = 0

    for i, r in enumerate(results):
        if not r["llm"] or r["llm"] == "n/a":
            skipped += 1
            continue

        home, away = r["match"].split(" vs ")
        league = r["league"]

        # Find match in DB
        match = _find_match(db, home, away, league)
        if not match or match.home_score is None:
            skipped += 1
            continue

        hs_db, as_db = match.home_score, match.away_score
        # Verify score matches
        try:
            score_parts = r["score"].split("-")
            hs_r, as_r = int(score_parts[0]), int(score_parts[1])
        except (ValueError, IndexError):
            skipped += 1
            continue

        if hs_db != hs_r or as_db != as_r:
            skipped += 1
            continue

        # Load data
        h_stats = _get_stats(db, home, league)
        a_stats = _get_stats(db, away, league)

        lam_h = _get_lambdas(h_stats, "home")
        lam_a = _get_lambdas(a_stats, "away")

        is_cup = league in _CUP_LEAGUES
        is_nt = league in _NT_LEAGUES
        var_h = getattr(h_stats, "var_goals_home", None) if h_stats else None
        var_a = getattr(a_stats, "var_goals_away", None) if a_stats else None
        n_h = getattr(h_stats, "matches_played", None) if h_stats else None
        n_a = getattr(a_stats, "matches_played", None) if a_stats else None
        min_mp = min(n_h or 0, n_a or 0)

        try:
            poisson_data = _compute_ensemble_markets(
                lam_h, lam_a, var_h, var_a,
                is_cup=is_cup, n_matches=min_mp, is_nt=is_nt,
                match_league=league,
            )
        except Exception:
            skipped += 1
            continue

        # Load supplementary data
        h2h = _get_h2h(db, home, away)
        odds = _get_odds(db, match.id)
        forebet = json.loads(match.forebet_data) if match.forebet_data else None

        h_form = calculate_form(home, league, db)
        a_form = calculate_form(away, league, db)
        h_streaks = calculate_goal_streaks(home, league, db)
        a_streaks = calculate_goal_streaks(away, league, db)

        h_xga = getattr(h_stats, "xga_per_match", None) if h_stats else None
        a_xga = getattr(a_stats, "xga_per_match", None) if a_stats else None
        h_shots = getattr(h_stats, "sc_shots_on_target_per_match", None) if h_stats else None
        a_shots = getattr(a_stats, "sc_shots_on_target_per_match", None) if a_stats else None

        cup_context = {"type": "cup"} if is_cup else None

        # Common kwargs
        common = dict(
            poisson_data=poisson_data,
            market_odds=odds,
            forebet_data=forebet,
            h2h=h2h,
            home_team=home,
            away_team=away,
            home_xga_pm=h_xga,
            away_xga_pm=a_xga,
            home_streaks=h_streaks,
            away_streaks=a_streaks,
            cup_context=cup_context,
            match_league=league,
            home_form=h_form,
            away_form=a_form,
            home_avg_shots=h_shots,
            away_avg_shots=a_shots,
            n_home_matches=n_h,
            n_away_matches=n_a,
        )

        # ── Run 1: Framework B (LLM ON) ──
        try:
            res_fwb = _python_select_markets(
                **common,
                turn1_verdict=_map_verdict(r["llm"]),
                turn1_1x2=r["llm"],
                turn1_ah_side=r["llm"],
            )
        except Exception as e:
            skipped += 1
            continue

        # ── Run 2: Poisson-only (LLM OFF) ──
        try:
            res_poi = _python_select_markets(
                **common,
                turn1_verdict="",
                turn1_1x2="",
                turn1_ah_side="",
            )
        except Exception as e:
            skipped += 1
            continue

        found += 1

        # ── Evaluate ──
        scenario = _classify_scenario(r["llm"], r["poisson"])

        def _extract(res):
            m1x2 = res.get("1x2", {})
            mah = res.get("asian_handicap", {})
            mou = res.get("over_under", {})
            mbtts = res.get("btts", {})
            meu = res.get("eu_handicap", {})
            mbb = res.get("best_bet", {})

            pick_1x2 = m1x2.get("prediction", "")
            ah_pred = f"{mah.get('side', '')} {mah.get('line', '')}".strip()
            ou_pred = f"{mou.get('prediction', '')}".strip()
            btts_pred = mbtts.get("prediction", "")
            eu_pred = f"{meu.get('side', '')} {meu.get('line', '')}".strip()

            return {
                "1x2_pick": pick_1x2,
                "1x2_conf": m1x2.get("confidence", 0),
                "1x2_correct": _eval_1x2(pick_1x2, hs_db, as_db),
                "ah_pred": ah_pred,
                "ah_conf": mah.get("confidence", 0),
                "ah_correct": _eval_ah(ah_pred, hs_db, as_db) if ah_pred and len(ah_pred.split()) == 2 else None,
                "ou_pred": ou_pred,
                "ou_conf": mou.get("confidence", 0),
                "ou_correct": _eval_ou(ou_pred, hs_db, as_db) if ou_pred else None,
                "btts_pred": btts_pred,
                "btts_conf": mbtts.get("confidence", 0),
                "btts_correct": _eval_btts(btts_pred, hs_db, as_db) if btts_pred else None,
                "eu_pred": eu_pred,
                "eu_conf": meu.get("confidence", 0),
                "eu_correct": _eval_eu(eu_pred, hs_db, as_db) if eu_pred and len(eu_pred.split()) == 2 else None,
                "bb_market": mbb.get("market", ""),
                "bb_conf": mbb.get("confidence", 0),
            }

        ext_fwb = _extract(res_fwb)
        ext_poi = _extract(res_poi)

        # BB correct = look up the market it chose
        def _bb_correct(ext, hs, as_):
            mkt = ext["bb_market"]
            if mkt == "1x2":
                return ext["1x2_correct"]
            elif mkt == "asian_handicap":
                return ext["ah_correct"]
            elif mkt == "over_under":
                return ext["ou_correct"]
            elif mkt == "btts":
                return ext["btts_correct"]
            elif mkt == "eu_handicap":
                return ext["eu_correct"]
            return None

        ext_fwb["bb_correct"] = _bb_correct(ext_fwb, hs_db, as_db)
        ext_poi["bb_correct"] = _bb_correct(ext_poi, hs_db, as_db)

        record = {
            "match": r["match"],
            "league": league,
            "score": r["score"],
            "actual_1x2": r["actual"],
            "llm_pick": r["llm"],
            "poisson_pick": r["poisson"],
            "scenario": scenario,
            "fwb": ext_fwb,
            "poi": ext_poi,
        }
        all_records.append(record)

        if (found) % 100 == 0:
            elapsed = time.time() - t0
            print(f"  [{found:>4}] processed ({elapsed:.0f}s)", flush=True)

    db.close()
    elapsed = time.time() - t0
    print(f"\n  Done: {found} matches processed, {skipped} skipped ({elapsed:.0f}s)\n")

    # ── Save results ──
    with open(OUTPUT_FILE, "w") as f:
        json.dump({"total": found, "skipped": skipped, "records": all_records}, f, indent=2)

    # ══════════════════════════════════════════════════════════════════════════
    # ANALYSIS
    # ══════════════════════════════════════════════════════════════════════════

    n = len(all_records)

    # ── 1. Per-market accuracy comparison ──
    print(f"{'='*80}")
    print(f"  MARKET ACCURACY COMPARISON (n={n})")
    print(f"{'='*80}\n")

    markets = ["1x2", "ah", "ou", "btts", "eu", "bb"]
    market_labels = {
        "1x2": "1X2", "ah": "Asian Handicap", "ou": "Over/Under",
        "btts": "BTTS", "eu": "EU Handicap", "bb": "Best Bet",
    }

    print(f"  {'Market':<18} {'Poi-only':>12} {'Framework B':>14} {'Delta':>8} {'p-val':>8}")
    print(f"  {'─'*64}")

    for mkt in markets:
        key_c = f"{mkt}_correct"
        fwb_correct = sum(1 for r in all_records if r["fwb"][key_c] is True)
        fwb_eval = sum(1 for r in all_records if r["fwb"][key_c] is not None)
        poi_correct = sum(1 for r in all_records if r["poi"][key_c] is True)
        poi_eval = sum(1 for r in all_records if r["poi"][key_c] is not None)

        # McNemar: count discordant pairs
        n_01, n_10 = 0, 0  # poi wrong+fwb right, poi right+fwb wrong
        for r in all_records:
            fc, pc = r["fwb"][key_c], r["poi"][key_c]
            if fc is None or pc is None:
                continue
            if fc and not pc:
                n_01 += 1
            elif pc and not fc:
                n_10 += 1
        p_val = mcnemar_test(n_01, n_10)

        fwb_pct = fwb_correct / fwb_eval * 100 if fwb_eval else 0
        poi_pct = poi_correct / poi_eval * 100 if poi_eval else 0
        delta = fwb_pct - poi_pct
        sign = "+" if delta > 0 else ""

        print(
            f"  {market_labels[mkt]:<18} "
            f"{poi_correct:>4}/{poi_eval:<4} ({poi_pct:5.1f}%) "
            f"{fwb_correct:>4}/{fwb_eval:<4} ({fwb_pct:5.1f}%) "
            f"{sign}{delta:>5.1f}pp "
            f"{'*' if p_val < 0.05 else ' '}{p_val:>.3f}"
        )

    # ── 2. O/U and BTTS independence check ──
    print(f"\n{'─'*80}")
    print(f"  O/U & BTTS INDEPENDENCE CHECK")
    print(f"{'─'*80}\n")

    ou_changed = sum(1 for r in all_records if r["fwb"]["ou_pred"] != r["poi"]["ou_pred"])
    btts_changed = sum(1 for r in all_records if r["fwb"]["btts_pred"] != r["poi"]["btts_pred"])
    print(f"  O/U prediction changed:  {ou_changed}/{n} ({ou_changed/n*100:.1f}%)")
    print(f"  BTTS prediction changed: {btts_changed}/{n} ({btts_changed/n*100:.1f}%)")
    if ou_changed == 0 and btts_changed == 0:
        print(f"  ✓ Confirmed: O/U and BTTS fully independent of Framework B")
    else:
        print(f"  ⚠ Unexpected: some O/U or BTTS predictions differ!")

    # ── 3. AH cascade analysis ──
    print(f"\n{'─'*80}")
    print(f"  AH CASCADE ANALYSIS")
    print(f"{'─'*80}\n")

    ah_same_dir = [r for r in all_records if r["fwb"]["ah_pred"].split()[0:1] == r["poi"]["ah_pred"].split()[0:1]]
    ah_diff_dir = [r for r in all_records if r not in ah_same_dir and r["fwb"]["ah_pred"] and r["poi"]["ah_pred"]]

    def _ah_acc(subset, key):
        correct = sum(1 for r in subset if r[key]["ah_correct"] is True)
        evalu = sum(1 for r in subset if r[key]["ah_correct"] is not None)
        return correct, evalu

    sc, se = _ah_acc(ah_same_dir, "fwb")
    dc, de = _ah_acc(ah_diff_dir, "fwb")
    sc_p, se_p = _ah_acc(ah_same_dir, "poi")
    dc_p, de_p = _ah_acc(ah_diff_dir, "poi")

    print(f"  AH direction unchanged:  n={len(ah_same_dir)}")
    print(f"    FwB: {sc}/{se} ({sc/se*100:.1f}%)   Poi: {sc_p}/{se_p} ({sc_p/se_p*100:.1f}%)" if se > 0 and se_p > 0 else "    n/a")
    print(f"  AH direction CHANGED:    n={len(ah_diff_dir)}")
    print(f"    FwB: {dc}/{de} ({dc/de*100:.1f}%)   Poi: {dc_p}/{de_p} ({dc_p/de_p*100:.1f}%)" if de > 0 and de_p > 0 else "    n/a")

    # AH by scenario
    print(f"\n  AH accuracy by scenario:")
    for sc_name in ["AGREE", "SCENARIO_D", "SCENARIO_C", "DISAGREE_HA"]:
        subset = [r for r in all_records if r["scenario"] == sc_name]
        if not subset:
            continue
        fc = sum(1 for r in subset if r["fwb"]["ah_correct"] is True)
        fe = sum(1 for r in subset if r["fwb"]["ah_correct"] is not None)
        pc = sum(1 for r in subset if r["poi"]["ah_correct"] is True)
        pe = sum(1 for r in subset if r["poi"]["ah_correct"] is not None)
        print(
            f"    {sc_name:<15} "
            f"FwB={fc}/{fe} ({fc/fe*100:.1f}%) " if fe > 0 else f"    {sc_name:<15} FwB=n/a ",
            end=""
        )
        print(f"Poi={pc}/{pe} ({pc/pe*100:.1f}%)" if pe > 0 else "Poi=n/a")

    # ── 4. Best bet market distribution ──
    print(f"\n{'─'*80}")
    print(f"  BEST BET MARKET DISTRIBUTION")
    print(f"{'─'*80}\n")

    bb_dist_fwb = defaultdict(int)
    bb_dist_poi = defaultdict(int)
    for r in all_records:
        bb_dist_fwb[r["fwb"]["bb_market"]] += 1
        bb_dist_poi[r["poi"]["bb_market"]] += 1

    all_bb_mkts = sorted(set(list(bb_dist_fwb.keys()) + list(bb_dist_poi.keys())))
    print(f"  {'Market':<20} {'Poi-only':>10} {'Framework B':>12} {'Shift':>8}")
    print(f"  {'─'*54}")
    for mkt in all_bb_mkts:
        p = bb_dist_poi.get(mkt, 0)
        f_ = bb_dist_fwb.get(mkt, 0)
        shift = f_ - p
        sign = "+" if shift > 0 else ""
        print(f"  {mkt:<20} {p:>10} {f_:>12} {sign}{shift:>7}")

    # BB shift analysis: when BB market changed, did accuracy improve?
    bb_shifted = [r for r in all_records if r["fwb"]["bb_market"] != r["poi"]["bb_market"]]
    bb_same = [r for r in all_records if r["fwb"]["bb_market"] == r["poi"]["bb_market"]]
    print(f"\n  BB market shifted in {len(bb_shifted)}/{n} matches ({len(bb_shifted)/n*100:.1f}%)")

    if bb_shifted:
        shift_fwb_c = sum(1 for r in bb_shifted if r["fwb"]["bb_correct"] is True)
        shift_fwb_e = sum(1 for r in bb_shifted if r["fwb"]["bb_correct"] is not None)
        shift_poi_c = sum(1 for r in bb_shifted if r["poi"]["bb_correct"] is True)
        shift_poi_e = sum(1 for r in bb_shifted if r["poi"]["bb_correct"] is not None)
        print(f"  When shifted — FwB BB: {shift_fwb_c}/{shift_fwb_e} ({shift_fwb_c/shift_fwb_e*100:.1f}%)" if shift_fwb_e else "")
        print(f"  When shifted — Poi BB: {shift_poi_c}/{shift_poi_e} ({shift_poi_c/shift_poi_e*100:.1f}%)" if shift_poi_e else "")

    # ── 5. Confidence calibration ──
    print(f"\n{'─'*80}")
    print(f"  CONFIDENCE CALIBRATION (1X2)")
    print(f"{'─'*80}\n")

    # Group by confidence level and agreement
    conf_bins = defaultdict(lambda: {"agree": {"correct": 0, "total": 0}, "disagree": {"correct": 0, "total": 0}, "all": {"correct": 0, "total": 0}})

    for r in all_records:
        conf = r["fwb"]["1x2_conf"]
        correct = r["fwb"]["1x2_correct"]
        if correct is None:
            continue
        # Bin to nearest 0.01
        conf_bin = round(conf, 2)
        group = "agree" if r["scenario"] == "AGREE" else "disagree"
        conf_bins[conf_bin][group]["total"] += 1
        conf_bins[conf_bin]["all"]["total"] += 1
        if correct:
            conf_bins[conf_bin][group]["correct"] += 1
            conf_bins[conf_bin]["all"]["correct"] += 1

    print(f"  {'Conf':>6} {'n(all)':>7} {'Win%(all)':>10} {'n(agr)':>7} {'Win%(agr)':>10} {'n(dis)':>7} {'Win%(dis)':>10}")
    print(f"  {'─'*64}")
    for conf_lvl in sorted(conf_bins.keys()):
        b = conf_bins[conf_lvl]
        a_t, a_c = b["all"]["total"], b["all"]["correct"]
        ag_t, ag_c = b["agree"]["total"], b["agree"]["correct"]
        d_t, d_c = b["disagree"]["total"], b["disagree"]["correct"]
        if a_t < 5:
            continue  # skip tiny bins
        a_pct = f"{a_c/a_t*100:5.1f}%" if a_t else "   - "
        ag_pct = f"{ag_c/ag_t*100:5.1f}%" if ag_t >= 3 else "   - "
        d_pct = f"{d_c/d_t*100:5.1f}%" if d_t >= 3 else "   - "
        print(f"  {conf_lvl:>6.2f} {a_t:>7} {a_pct:>10} {ag_t:>7} {ag_pct:>10} {d_t:>7} {d_pct:>10}")

    # ── 6. Per-league FwB vs Poi ──
    print(f"\n{'─'*80}")
    print(f"  PER-LEAGUE 1X2 ACCURACY")
    print(f"{'─'*80}\n")

    league_groups = defaultdict(list)
    for r in all_records:
        league_groups[r["league"]].append(r)

    print(f"  {'League':<30} {'n':>4} {'FwB 1x2':>10} {'Poi 1x2':>10} {'FwB BB':>10} {'Poi BB':>10}")
    print(f"  {'─'*78}")

    for league, rows in sorted(league_groups.items(), key=lambda x: -len(x[1])):
        n_lg = len(rows)
        fwb_1x2_c = sum(1 for r in rows if r["fwb"]["1x2_correct"] is True)
        poi_1x2_c = sum(1 for r in rows if r["poi"]["1x2_correct"] is True)
        fwb_bb_c = sum(1 for r in rows if r["fwb"]["bb_correct"] is True)
        fwb_bb_e = sum(1 for r in rows if r["fwb"]["bb_correct"] is not None)
        poi_bb_c = sum(1 for r in rows if r["poi"]["bb_correct"] is True)
        poi_bb_e = sum(1 for r in rows if r["poi"]["bb_correct"] is not None)
        print(
            f"  {league:<30} {n_lg:>4} "
            f"{fwb_1x2_c:>3}/{n_lg} ({fwb_1x2_c/n_lg*100:4.0f}%) "
            f"{poi_1x2_c:>3}/{n_lg} ({poi_1x2_c/n_lg*100:4.0f}%) "
            f"{fwb_bb_c:>3}/{fwb_bb_e} ({fwb_bb_c/fwb_bb_e*100:4.0f}%) " if fwb_bb_e else "    n/a ",
            end=""
        )
        print(f"{poi_bb_c:>3}/{poi_bb_e} ({poi_bb_c/poi_bb_e*100:4.0f}%)" if poi_bb_e else "   n/a")

    # ── Summary ──
    print(f"\n{'='*80}")
    print(f"  PHASE B COMPLETE — {n} matches, {elapsed:.0f}s")
    print(f"  Results saved to {OUTPUT_FILE}")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
