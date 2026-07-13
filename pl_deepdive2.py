"""
Deep-dive PL — Part 2: Lambda calibration, home advantage, team-level errors,
score pattern analysis.
"""
import json, statistics, math
from collections import defaultdict, Counter
from backend.models.database import SessionLocal, Match, TeamStats, Prediction, AccuracyLog

db = SessionLocal()

# ═══════════════════════════════════════════════════════════════
# 1. HOME ADVANTAGE — detailed
# ═══════════════════════════════════════════════════════════════
print("="*80)
print("  HOME ADVANTAGE — DETAILED")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1",
               "Eredivisie", "Süper Lig", "Primeira Liga", "Championship"]:
    matches = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    if len(matches) < 30:
        continue
    
    home_wins = sum(1 for m in matches if m.home_score > m.away_score)
    draws = sum(1 for m in matches if m.home_score == m.away_score)
    away_wins = sum(1 for m in matches if m.away_score > m.home_score)
    home_goals = statistics.mean(m.home_score for m in matches)
    away_goals = statistics.mean(m.away_score for m in matches)
    ha_ratio = home_goals / away_goals if away_goals > 0 else 999
    
    print(f"  {league:<22} H:{home_wins/len(matches)*100:4.0f}% D:{draws/len(matches)*100:4.0f}% "
          f"A:{away_wins/len(matches)*100:4.0f}% | HG:{home_goals:.2f} AG:{away_goals:.2f} | "
          f"HA_ratio:{ha_ratio:.3f}")

# ═══════════════════════════════════════════════════════════════
# 2. PL TEAM-LEVEL DEEP DIVE — which teams cause errors?
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  PL TEAM-LEVEL — WHO CAUSES ERRORS?")
print("="*80)

try:
    with open("logs/backtest_full_results.json") as f:
        bt = json.load(f)
    results = bt["results"]
    
    pl = [r for r in results if r["league"] == "Premier League"]
    
    team_data = defaultdict(lambda: {"bb_correct": 0, "bb_wrong": 0, "matches": 0,
                                      "as_home_bb_c": 0, "as_home_bb_w": 0,
                                      "as_away_bb_c": 0, "as_away_bb_w": 0})
    
    for r in pl:
        match_str = r.get("match", "")
        teams = match_str.split(" vs ")
        if len(teams) != 2:
            continue
        home, away = teams[0].strip(), teams[1].strip()
        
        for i, team in enumerate([home, away]):
            team_data[team]["matches"] += 1
            if r["bb_correct"] is True:
                team_data[team]["bb_correct"] += 1
                if i == 0: team_data[team]["as_home_bb_c"] += 1
                else: team_data[team]["as_away_bb_c"] += 1
            elif r["bb_correct"] is False:
                team_data[team]["bb_wrong"] += 1
                if i == 0: team_data[team]["as_home_bb_w"] += 1
                else: team_data[team]["as_away_bb_w"] += 1
    
    print(f"\n  {'Team':<28} {'N':>3} {'BB✓':>4} {'BB✗':>4} {'Acc':>5} | {'H✓':>3} {'H✗':>3} {'A✓':>3} {'A✗':>3}")
    print(f"  {'-'*72}")
    sorted_teams = sorted(team_data.items(), 
        key=lambda x: x[1]["bb_correct"]/(x[1]["bb_correct"]+x[1]["bb_wrong"]) 
            if (x[1]["bb_correct"]+x[1]["bb_wrong"]) > 0 else 0)
    for team, d in sorted_teams:
        total = d["bb_correct"] + d["bb_wrong"]
        if total < 3:
            continue
        acc = d["bb_correct"]/total*100 if total else 0
        marker = " ◄◄ PROBLEM" if acc < 50 else (" ◄ WEAK" if acc < 60 else "")
        print(f"  {team:<28} {d['matches']:>3} {d['bb_correct']:>4} {d['bb_wrong']:>4} {acc:>4.0f}% | "
              f"{d['as_home_bb_c']:>3} {d['as_home_bb_w']:>3} {d['as_away_bb_c']:>3} {d['as_away_bb_w']:>3}{marker}")

except FileNotFoundError:
    print("  No backtest results")

# ═══════════════════════════════════════════════════════════════
# 3. PL SCORE PATTERN — actual vs Poisson expected
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  SCORE PATTERN ANALYSIS — PL vs OTHER LEAGUES")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A"]:
    matches = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    scores = Counter()
    for m in matches:
        scores[(m.home_score, m.away_score)] += 1
    
    n = len(matches)
    
    # Top 10 most common scores
    top = scores.most_common(10)
    
    # Scores that break models
    high_away = sum(1 for m in matches if m.away_score >= 3)  # 3+ away goals
    both_score = sum(1 for m in matches if m.home_score > 0 and m.away_score > 0)
    nil_nil = scores.get((0, 0), 0)
    one_nil = scores.get((1, 0), 0) + scores.get((0, 1), 0)
    
    print(f"\n  {league} (n={n})")
    print(f"    BTTS Yes: {both_score/n*100:.1f}% | 3+ away goals: {high_away/n*100:.1f}% | 0-0: {nil_nil/n*100:.1f}% | 1-0/0-1: {one_nil/n*100:.1f}%")
    print(f"    Top scores: {', '.join(f'{h}-{a}({c})' for (h,a),c in top[:8])}")

# ═══════════════════════════════════════════════════════════════
# 4. xG MODEL FIT — how much does xG explain actual goals in PL?
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  xG PREDICTION ACCURACY — per league (xG spread vs goal spread)")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1",
               "Eredivisie", "Süper Lig", "Primeira Liga"]:
    stats = db.query(TeamStats).filter(TeamStats.league == league).all()
    if not stats:
        continue
    
    pairs = [(s.xg, s.goals_for, s.xga, s.goals_against, s.team_name) 
             for s in stats if s.xg and s.goals_for and s.xga and s.goals_against]
    if len(pairs) < 5:
        continue
    
    # xG → Goals residual
    off_residuals = [(g - xg) for xg, g, _, _, _ in pairs]
    def_residuals = [(ga - xga) for _, _, xga, ga, _ in pairs]
    
    # R² proxy: 1 - var(residual)/var(actual)
    goal_vals = [g for _, g, _, _, _ in pairs]
    ga_vals = [ga for _, _, _, ga, _ in pairs]
    
    var_goals = statistics.variance(goal_vals) if len(goal_vals) > 1 else 1
    var_res_off = statistics.variance(off_residuals) if len(off_residuals) > 1 else 1
    r2_off = 1 - var_res_off / var_goals if var_goals > 0 else 0
    
    var_ga = statistics.variance(ga_vals) if len(ga_vals) > 1 else 1
    var_res_def = statistics.variance(def_residuals) if len(def_residuals) > 1 else 1
    r2_def = 1 - var_res_def / var_ga if var_ga > 0 else 0
    
    # Mean absolute error
    mae_off = statistics.mean(abs(r) for r in off_residuals)
    mae_def = statistics.mean(abs(r) for r in def_residuals)
    
    # Biggest outliers
    outliers = sorted(pairs, key=lambda p: abs(p[0]-p[1]), reverse=True)[:3]
    
    print(f"\n  {league} (n={len(pairs)})")
    print(f"    Offensive: R²={r2_off:.3f} MAE={mae_off:.1f} goals")
    print(f"    Defensive: R²={r2_def:.3f} MAE={mae_def:.1f} goals")
    print(f"    Biggest xG outliers: ", end="")
    for xg, g, xga, ga, name in outliers:
        print(f"{name}(xG={xg:.1f},G={g}) ", end="")
    print()

# ═══════════════════════════════════════════════════════════════
# 5. PL UPSET PATTERNS — when model picks wrong, what happened?
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  PL UPSET ANALYSIS — WRONG BB PICKS DETAIL")
print("="*80)

try:
    with open("logs/backtest_full_results.json") as f:
        bt = json.load(f)
    results = bt["results"]
    
    pl_wrong = [r for r in results if r["league"] == "Premier League" and r["bb_correct"] is False]
    pl_right = [r for r in results if r["league"] == "Premier League" and r["bb_correct"] is True]
    
    print(f"\n  Wrong BB picks: {len(pl_wrong)}")
    print(f"  Correct BB picks: {len(pl_right)}")
    
    # Breakdown by BB market
    wrong_by_mkt = Counter(r["best_bet_market"] for r in pl_wrong)
    right_by_mkt = Counter(r["best_bet_market"] for r in pl_right)
    print(f"\n  Wrong by market: {dict(wrong_by_mkt)}")
    print(f"  Right by market: {dict(right_by_mkt)}")
    
    # Score patterns in wrong picks
    wrong_scores = Counter(r["score"] for r in pl_wrong)
    print(f"\n  Most common scores in WRONG BB:")
    for score, count in wrong_scores.most_common(10):
        print(f"    {score}: {count}x")
    
    # List all wrong picks
    print(f"\n  {'Match':<45} {'Score':>5} {'BB Market':<16}")
    print(f"  {'-'*70}")
    for r in sorted(pl_wrong, key=lambda x: x.get("match_id", 0)):
        mkt_label = {"over_under": "O/U", "asian_handicap": "AH", "btts": "BTTS", 
                     "1x2": "1X2", "eu_handicap": "EU"}.get(r["best_bet_market"], r["best_bet_market"])
        print(f"  {r['match']:<45} {r['score']:>5} {mkt_label:<16}")

except FileNotFoundError:
    print("  No backtest results")

# ═══════════════════════════════════════════════════════════════
# 6. LAMBDA vs ACTUAL — TeamStats venue split quality
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  VENUE SPLIT QUALITY — Home/Away per-match averages")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A"]:
    stats = db.query(TeamStats).filter(TeamStats.league == league).all()
    if not stats:
        continue
    
    home_pms = [s.goals_for_home_pm for s in stats if s.goals_for_home_pm]
    away_pms = [s.goals_for_away_pm for s in stats if s.goals_for_away_pm]
    home_ga_pms = [s.goals_against_home_pm for s in stats if s.goals_against_home_pm]
    away_ga_pms = [s.goals_against_away_pm for s in stats if s.goals_against_away_pm]
    
    if not home_pms:
        continue
    
    print(f"\n  {league} (n={len(stats)})")
    print(f"    GF/match home: mean={statistics.mean(home_pms):.2f} std={statistics.stdev(home_pms):.2f}" if len(home_pms)>1 else "")
    print(f"    GF/match away: mean={statistics.mean(away_pms):.2f} std={statistics.stdev(away_pms):.2f}" if len(away_pms)>1 else "")
    print(f"    GA/match home: mean={statistics.mean(home_ga_pms):.2f} std={statistics.stdev(home_ga_pms):.2f}" if len(home_ga_pms)>1 else "")
    print(f"    GA/match away: mean={statistics.mean(away_ga_pms):.2f} std={statistics.stdev(away_ga_pms):.2f}" if len(away_ga_pms)>1 else "")
    
    # Home advantage = home GF/match - away GF/match
    ha_attack = statistics.mean(home_pms) - statistics.mean(away_pms) if home_pms and away_pms else 0
    ha_defense = statistics.mean(away_ga_pms) - statistics.mean(home_ga_pms) if home_ga_pms and away_ga_pms else 0
    print(f"    Home advantage (attack): {ha_attack:+.3f} goals/match")
    print(f"    Home advantage (defense): {ha_defense:+.3f} goals/match")

# ═══════════════════════════════════════════════════════════════
# 7. DRAW RATE IMPACT — model's draw probability vs actual
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  DRAW RATE — implied by model vs actual per league")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1",
               "Eredivisie", "Süper Lig", "Championship"]:
    matches = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    if len(matches) < 30:
        continue
    
    actual_draws = sum(1 for m in matches if m.home_score == m.away_score)
    actual_draw_pct = actual_draws / len(matches) * 100
    
    # Check predictions — how many predicted Draw?
    draw_preds = 0
    total_1x2 = 0
    for m in matches:
        pred = db.query(Prediction).filter(
            Prediction.match_id == m.id,
            Prediction.prediction_type == "1x2"
        ).first()
        if pred and pred.prediction_value:
            total_1x2 += 1
            if "draw" in pred.prediction_value.lower() or pred.prediction_value == "X":
                draw_preds += 1
    
    pred_draw_pct = draw_preds / total_1x2 * 100 if total_1x2 else 0
    gap = actual_draw_pct - pred_draw_pct
    
    print(f"  {league:<22} Actual draw: {actual_draw_pct:5.1f}% | Predicted draw: {pred_draw_pct:5.1f}% | "
          f"Gap: {gap:+.1f}pp {'◄◄ UNDER-PREDICTING' if gap > 5 else ''}")

db.close()
print(f"\n{'='*80}")
print("  DEEP-DIVE PART 2 COMPLETE")
print(f"{'='*80}")
