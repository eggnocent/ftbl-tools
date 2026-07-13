"""
Deep-dive: Kenapa PL underperform?
Hypothesis testing dengan data empiris.
"""
import json, statistics
from collections import defaultdict, Counter
from backend.models.database import SessionLocal, Match, TeamStats, Prediction, AccuracyLog

db = SessionLocal()

LEAGUES = [
    "Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1",
    "Eredivisie", "Süper Lig", "Primeira Liga", "Championship"
]

# ═══════════════════════════════════════════════════════════════
# 1. COMPETITIVE BALANCE — goal diff distribution per league
# ═══════════════════════════════════════════════════════════════
print("="*80)
print("  HYPOTHESIS 1: COMPETITIVE BALANCE (goal diff distribution)")
print("="*80)

for league in LEAGUES:
    matches = db.query(Match).filter(
        Match.league == league,
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    if not matches:
        continue
    
    goal_diffs = [abs(m.home_score - m.away_score) for m in matches]
    draws = sum(1 for m in matches if m.home_score == m.away_score)
    upsets_home = sum(1 for m in matches if m.away_score > m.home_score)  # away win = upset
    total_goals = [m.home_score + m.away_score for m in matches]
    home_wins = sum(1 for m in matches if m.home_score > m.away_score)
    
    avg_diff = statistics.mean(goal_diffs)
    median_diff = statistics.median(goal_diffs)
    draw_pct = draws / len(matches) * 100
    upset_pct = upsets_home / len(matches) * 100
    home_win_pct = home_wins / len(matches) * 100
    avg_goals = statistics.mean(total_goals)
    std_goals = statistics.stdev(total_goals) if len(total_goals) > 1 else 0
    
    # Close matches (goal diff 0 or 1)
    close = sum(1 for d in goal_diffs if d <= 1)
    close_pct = close / len(matches) * 100
    
    print(f"\n  {league} (n={len(matches)})")
    print(f"    Avg goal diff: {avg_diff:.2f} | Median: {median_diff:.1f}")
    print(f"    Avg total goals: {avg_goals:.2f} ± {std_goals:.2f}")
    print(f"    Draw%: {draw_pct:.1f}% | Home win%: {home_win_pct:.1f}% | Away win%: {upset_pct:.1f}%")
    print(f"    Close matches (diff≤1): {close_pct:.1f}%")

# ═══════════════════════════════════════════════════════════════
# 2. xG vs ACTUAL PERFORMANCE — efficiency divergence
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  HYPOTHESIS 2: xG vs ACTUAL — efficiency divergence per league")
print("="*80)

for league in LEAGUES:
    stats = db.query(TeamStats).filter(TeamStats.league == league).all()
    if not stats:
        print(f"\n  {league}: no stats")
        continue
    
    off_effs = []  # Goals / xG
    def_effs = []  # xGA / Goals Conceded
    xg_vals = []
    xga_vals = []
    goal_vals = []
    
    for s in stats:
        if s.xg and s.xg > 0 and s.goals_for and s.goals_for > 0:
            off_eff = s.goals_for / s.xg
            off_effs.append(off_eff)
            xg_vals.append(s.xg)
            goal_vals.append(s.goals_for)
        if s.xga and s.xga > 0 and s.goals_against and s.goals_against > 0:
            def_eff = s.goals_against / s.xga
            def_effs.append(def_eff)
            xga_vals.append(s.xga)
    
    if not off_effs:
        print(f"\n  {league}: no xG data")
        continue
    
    # xG spread = how wide the xG range is (bigger = more inequality)
    xg_spread = max(xg_vals) - min(xg_vals) if xg_vals else 0
    
    print(f"\n  {league} (n={len(stats)} teams)")
    print(f"    Offensive eff (Goals/xG): mean={statistics.mean(off_effs):.3f} std={statistics.stdev(off_effs):.3f}" if len(off_effs) > 1 else f"    Off eff: {statistics.mean(off_effs):.3f}")
    print(f"    Defensive eff (GC/xGA):   mean={statistics.mean(def_effs):.3f} std={statistics.stdev(def_effs):.3f}" if len(def_effs) > 1 else "")
    print(f"    xG range: {min(xg_vals):.1f} — {max(xg_vals):.1f} (spread={xg_spread:.1f})")
    if xga_vals:
        xga_spread = max(xga_vals) - min(xga_vals)
        print(f"    xGA range: {min(xga_vals):.1f} — {max(xga_vals):.1f} (spread={xga_spread:.1f})")

# ═══════════════════════════════════════════════════════════════
# 3. PREDICTION ACCURACY BREAKDOWN — per market per league
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  HYPOTHESIS 3: WHERE EXACTLY DO PL PREDICTIONS FAIL?")
print("="*80)

# Load backtest results
try:
    with open("logs/backtest_full_results.json") as f:
        bt = json.load(f)
    results = bt["results"]
    
    for league in ["Premier League", "La Liga", "Bundesliga", "Serie A"]:
        lr = [r for r in results if r["league"] == league]
        if not lr:
            continue
        
        print(f"\n  {league} (n={len(lr)})")
        
        # BB market distribution
        bb_mkts = Counter(r["best_bet_market"] for r in lr)
        print(f"    BB distribution: {dict(bb_mkts)}")
        
        # Per market: correct/wrong breakdown
        for mkt in ["asian_handicap", "over_under", "btts", "1x2", "eu_handicap"]:
            correct = sum(1 for r in lr if r["markets"].get(mkt, {}).get("correct") is True)
            wrong = sum(1 for r in lr if r["markets"].get(mkt, {}).get("correct") is False)
            total = correct + wrong
            if total == 0:
                continue
            
            # Get picks
            picks = []
            for r in lr:
                m = r["markets"].get(mkt, {})
                if m.get("correct") is not None:
                    pick = m.get("pick", "?")
                    picks.append((pick, m["correct"]))
            
            # Pick distribution
            pick_counts = Counter(p[0] for p in picks)
            pick_acc = {}
            for pick_val in pick_counts:
                pc = sum(1 for p in picks if p[0] == pick_val and p[1])
                pt = sum(1 for p in picks if p[0] == pick_val)
                pick_acc[pick_val] = f"{pc}/{pt}={pc/pt*100:.0f}%" if pt else "?"
            
            acc = correct/total*100 if total else 0
            print(f"    {mkt}: {correct}/{total} = {acc:.0f}% | picks: {pick_acc}")
        
        # BB accuracy by correct/wrong
        bb_correct = sum(1 for r in lr if r["bb_correct"] is True)
        bb_wrong = sum(1 for r in lr if r["bb_correct"] is False)
        bb_total = bb_correct + bb_wrong
        print(f"    BB: {bb_correct}/{bb_total} = {bb_correct/bb_total*100:.0f}%")
        
except FileNotFoundError:
    print("  No backtest results file found")

# ═══════════════════════════════════════════════════════════════
# 4. LAMBDA ANALYSIS — are PL lambdas well-calibrated?
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  HYPOTHESIS 4: LAMBDA CALIBRATION — predicted vs actual goals")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1"]:
    matches = db.query(Match).filter(
        Match.league == league,
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    preds = []
    for m in matches:
        pred_rows = db.query(Prediction).filter(
            Prediction.match_id == m.id,
            Prediction.prediction_type == "over_under"
        ).first()
        if pred_rows and pred_rows.pick:
            preds.append({
                "home_score": m.home_score,
                "away_score": m.away_score,
                "total": m.home_score + m.away_score,
                "pick": pred_rows.pick,
                "confidence": pred_rows.confidence,
            })
    
    if not preds:
        continue
    
    avg_actual_total = statistics.mean(p["total"] for p in preds)
    
    # How often do we predict Over vs Under?
    over_picks = sum(1 for p in preds if "Over" in (p["pick"] or ""))
    under_picks = sum(1 for p in preds if "Under" in (p["pick"] or ""))
    
    # Over accuracy vs Under accuracy  
    over_correct = sum(1 for p in preds if "Over" in (p["pick"] or "") and p["total"] > 2.5)
    under_correct = sum(1 for p in preds if "Under" in (p["pick"] or "") and p["total"] < 2.5)
    
    # High-scoring matches (4+ goals)
    high_scoring = sum(1 for p in preds if p["total"] >= 4)
    low_scoring = sum(1 for p in preds if p["total"] <= 1)
    
    print(f"\n  {league} (n={len(preds)} with O/U predictions)")
    print(f"    Avg actual total goals: {avg_actual_total:.2f}")
    print(f"    Over picks: {over_picks} | Under picks: {under_picks}")
    if over_picks: print(f"    Over accuracy: {over_correct}/{over_picks} = {over_correct/over_picks*100:.0f}%")
    if under_picks: print(f"    Under accuracy: {under_correct}/{under_picks} = {under_correct/under_picks*100:.0f}%")
    print(f"    High-scoring (4+): {high_scoring}/{len(preds)} = {high_scoring/len(preds)*100:.0f}%")
    print(f"    Low-scoring (0-1): {low_scoring}/{len(preds)} = {low_scoring/len(preds)*100:.0f}%")

# ═══════════════════════════════════════════════════════════════
# 5. HOME ADVANTAGE — is PL home advantage different?
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  HYPOTHESIS 5: HOME ADVANTAGE DECAY")
print("="*80)

for league in LEAGUES:
    matches = db.query(Match).filter(
        Match.league == league,
        Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    if len(matches) < 30:
        continue
    
    home_wins = sum(1 for m in matches if m.home_score > m.away_score)
    draws = sum(1 for m in matches if m.home_score == m.away_score)
    away_wins = sum(1 for m in matches if m.away_score > m.home_score)
    
    home_goals = statistics.mean(m.home_score for m in matches)
    away_goals = statistics.mean(m.away_score for m in matches)
    
    print(f"  {league:<22} H:{home_wins/len(matches)*100:.0f}% D:{draws/len(matches)*100:.0f}% A:{away_wins/len(matches)*100:.0f}% | "
          f"Home goals:{home_goals:.2f} Away goals:{away_goals:.2f} | HA ratio:{home_goals/away_goals:.2f}" if away_goals > 0 else f"  {league}")

# ═══════════════════════════════════════════════════════════════
# 6. VARIANCE ANALYSIS — NB model fit
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  HYPOTHESIS 6: GOAL VARIANCE — does NB model capture PL chaos?")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1", "Eredivisie"]:
    stats = db.query(TeamStats).filter(TeamStats.league == league).all()
    if not stats:
        continue
    
    vars_home = [s.var_goals_home for s in stats if s.var_goals_home is not None]
    vars_away = [s.var_goals_away for s in stats if s.var_goals_away is not None]
    vars_all = [s.var_goals_overall for s in stats if s.var_goals_overall is not None]
    
    # Also check L5 form variance
    goals_home = [s.goals_for_home_pm for s in stats if s.goals_for_home_pm is not None]
    goals_away = [s.goals_for_away_pm for s in stats if s.goals_for_away_pm is not None]
    
    print(f"\n  {league} (n={len(stats)})")
    if vars_all:
        print(f"    Goal variance (overall): mean={statistics.mean(vars_all):.3f} std={statistics.stdev(vars_all):.3f}" if len(vars_all)>1 else f"    Var: {vars_all}")
    if vars_home:
        print(f"    Goal variance (home):    mean={statistics.mean(vars_home):.3f}")
    if vars_away:
        print(f"    Goal variance (away):    mean={statistics.mean(vars_away):.3f}")
    if goals_home:
        print(f"    Goals/match home: mean={statistics.mean(goals_home):.2f} std={statistics.stdev(goals_home):.2f}" if len(goals_home)>1 else "")
    if goals_away:
        print(f"    Goals/match away: mean={statistics.mean(goals_away):.2f} std={statistics.stdev(goals_away):.2f}" if len(goals_away)>1 else "")

# ═══════════════════════════════════════════════════════════════
# 7. PL SPECIFIC — which teams cause the most errors?
# ═══════════════════════════════════════════════════════════════
print(f"\n\n{'='*80}")
print("  PL DEEP-DIVE: WHICH TEAMS CAUSE MOST PREDICTION ERRORS?")
print("="*80)

try:
    with open("logs/backtest_full_results.json") as f:
        bt = json.load(f)
    results = bt["results"]
    
    pl = [r for r in results if r["league"] == "Premier League"]
    
    team_errors = defaultdict(lambda: {"bb_correct": 0, "bb_wrong": 0, "matches": 0})
    
    for r in pl:
        match_str = r.get("match", "")
        teams = match_str.split(" vs ")
        if len(teams) != 2:
            continue
        home, away = teams[0].strip(), teams[1].strip()
        
        for team in [home, away]:
            team_errors[team]["matches"] += 1
            if r["bb_correct"] is True:
                team_errors[team]["bb_correct"] += 1
            elif r["bb_correct"] is False:
                team_errors[team]["bb_wrong"] += 1
    
    print(f"\n  {'Team':<30} {'Matches':>7} {'BB✓':>5} {'BB✗':>5} {'Acc':>6}")
    print(f"  {'-'*60}")
    sorted_teams = sorted(team_errors.items(), key=lambda x: x[1]["bb_correct"]/(x[1]["bb_correct"]+x[1]["bb_wrong"]) if (x[1]["bb_correct"]+x[1]["bb_wrong"]) > 0 else 0)
    for team, d in sorted_teams:
        total = d["bb_correct"] + d["bb_wrong"]
        if total < 3:
            continue
        acc = d["bb_correct"]/total*100 if total else 0
        marker = " ← PROBLEM" if acc < 50 else ""
        print(f"  {team:<30} {d['matches']:>7} {d['bb_correct']:>5} {d['bb_wrong']:>5} {acc:>5.0f}%{marker}")

except FileNotFoundError:
    print("  No backtest results")

db.close()
print(f"\n{'='*80}")
print("  DEEP-DIVE COMPLETE")
print(f"{'='*80}")
