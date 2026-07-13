"""
Deep-dive PL Part 3: Venue split quality + draw prediction gap + lambda analysis
"""
import json, statistics
from collections import Counter
from backend.models.database import SessionLocal, Match, TeamStats, Prediction

db = SessionLocal()

# ═══════════════════════════════════════════════════════════════
# 1. VENUE SPLIT — Home/Away per-match averages
# ═══════════════════════════════════════════════════════════════
print("="*80)
print("  VENUE SPLIT — GF/GA per match (home vs away)")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1"]:
    stats = db.query(TeamStats).filter(TeamStats.league == league).all()
    if not stats:
        continue
    
    gf_h = [s.gf_home_pm for s in stats if s.gf_home_pm]
    gf_a = [s.gf_away_pm for s in stats if s.gf_away_pm]
    ga_h = [s.ga_home_pm for s in stats if s.ga_home_pm]
    ga_a = [s.ga_away_pm for s in stats if s.ga_away_pm]
    
    if not gf_h:
        continue
    
    ha_attack = statistics.mean(gf_h) - statistics.mean(gf_a) if gf_h and gf_a else 0
    ha_defense = statistics.mean(ga_a) - statistics.mean(ga_h) if ga_h and ga_a else 0
    
    print(f"\n  {league}")
    print(f"    GF/match home: {statistics.mean(gf_h):.2f} (std {statistics.stdev(gf_h):.2f})" if len(gf_h)>1 else "")
    print(f"    GF/match away: {statistics.mean(gf_a):.2f} (std {statistics.stdev(gf_a):.2f})" if len(gf_a)>1 else "")
    print(f"    GA/match home: {statistics.mean(ga_h):.2f} (std {statistics.stdev(ga_h):.2f})" if len(ga_h)>1 else "")
    print(f"    GA/match away: {statistics.mean(ga_a):.2f} (std {statistics.stdev(ga_a):.2f})" if len(ga_a)>1 else "")
    print(f"    ► Home advantage attack:  {ha_attack:+.3f} goals/match")
    print(f"    ► Home advantage defense: {ha_defense:+.3f} goals/match")
    print(f"    ► Total HA factor:        {ha_attack + ha_defense:+.3f}")

# ═══════════════════════════════════════════════════════════════
# 2. DRAW PREDICTION GAP
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  DRAW PREDICTION GAP — model underestimation")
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
    
    draw_preds = 0
    total_1x2 = 0
    for m in matches:
        pred = db.query(Prediction).filter(
            Prediction.match_id == m.id,
            Prediction.prediction_type == "1x2"
        ).first()
        if pred and pred.prediction_value:
            total_1x2 += 1
            val = pred.prediction_value.lower()
            if "draw" in val or val == "x":
                draw_preds += 1
    
    pred_draw_pct = draw_preds / total_1x2 * 100 if total_1x2 else 0
    gap = actual_draw_pct - pred_draw_pct
    
    flag = " ◄◄ MASSIVE GAP" if gap > 10 else (" ◄ SIGNIFICANT" if gap > 5 else "")
    print(f"  {league:<22} Actual: {actual_draw_pct:5.1f}% | Predicted: {pred_draw_pct:5.1f}% | "
          f"Gap: {gap:+5.1f}pp{flag}")

# ═══════════════════════════════════════════════════════════════
# 3. PL O/U WRONG ANALYSIS — under or over?
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  PL O/U WRONG PICKS — direction breakdown")
print("="*80)

try:
    with open("logs/backtest_full_results.json") as f:
        bt = json.load(f)
    results = bt["results"]
    
    for league in ["Premier League", "La Liga", "Bundesliga", "Serie A"]:
        lr = [r for r in results if r["league"] == league]
        
        ou_wrong = []
        ou_right = []
        for r in lr:
            ou = r["markets"].get("over_under", {})
            if ou.get("correct") is True:
                ou_right.append(r)
            elif ou.get("correct") is False:
                ou_wrong.append(r)
        
        if not ou_wrong:
            continue
        
        # Parse scores
        wrong_totals = []
        for r in ou_wrong:
            parts = r["score"].split("-")
            if len(parts) == 2:
                wrong_totals.append(int(parts[0]) + int(parts[1]))
        
        right_totals = []
        for r in ou_right:
            parts = r["score"].split("-")
            if len(parts) == 2:
                right_totals.append(int(parts[0]) + int(parts[1]))
        
        print(f"\n  {league}")
        print(f"    O/U correct: {len(ou_right)} | wrong: {len(ou_wrong)}")
        if wrong_totals:
            print(f"    Wrong picks avg total goals: {statistics.mean(wrong_totals):.2f}")
        if right_totals:
            print(f"    Right picks avg total goals: {statistics.mean(right_totals):.2f}")
        
        # Score distribution in wrong O/U
        wrong_score_dist = Counter(r["score"] for r in ou_wrong)
        print(f"    Wrong scores: {dict(wrong_score_dist.most_common(8))}")

except FileNotFoundError:
    print("  No backtest results")

# ═══════════════════════════════════════════════════════════════
# 4. PL BTTS ANALYSIS — why 50% accuracy?
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  PL BTTS ANALYSIS — BTTS Yes vs No accuracy")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A"]:
    matches = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    btts_yes_actual = sum(1 for m in matches if m.home_score > 0 and m.away_score > 0)
    btts_pct = btts_yes_actual / len(matches) * 100
    
    # Check predictions
    btts_yes_pred = 0
    btts_no_pred = 0
    btts_yes_correct = 0
    btts_no_correct = 0
    
    for m in matches:
        pred = db.query(Prediction).filter(
            Prediction.match_id == m.id,
            Prediction.prediction_type == "btts"
        ).first()
        if not pred or not pred.prediction_value:
            continue
        
        actual_btts = m.home_score > 0 and m.away_score > 0
        
        if "yes" in pred.prediction_value.lower():
            btts_yes_pred += 1
            if actual_btts:
                btts_yes_correct += 1
        elif "no" in pred.prediction_value.lower():
            btts_no_pred += 1
            if not actual_btts:
                btts_no_correct += 1
    
    total_pred = btts_yes_pred + btts_no_pred
    if total_pred == 0:
        continue
    
    print(f"\n  {league} (actual BTTS Yes: {btts_pct:.1f}%)")
    if btts_yes_pred:
        print(f"    Predicted BTTS Yes: {btts_yes_pred} → correct: {btts_yes_correct} ({btts_yes_correct/btts_yes_pred*100:.0f}%)")
    if btts_no_pred:
        print(f"    Predicted BTTS No:  {btts_no_pred} → correct: {btts_no_correct} ({btts_no_correct/btts_no_pred*100:.0f}%)")
    print(f"    Bias: {'over-predicting Yes' if btts_yes_pred/total_pred*100 > btts_pct+5 else 'under-predicting Yes' if btts_yes_pred/total_pred*100 < btts_pct-5 else 'balanced'}")

# ═══════════════════════════════════════════════════════════════
# 5. PL 1X2 — direction accuracy: Home vs Away picks
# ═══════════════════════════════════════════════════════════════
print(f"\n{'='*80}")
print("  1X2 DIRECTION ACCURACY — Home vs Away picks per league")
print("="*80)

for league in ["Premier League", "La Liga", "Bundesliga", "Serie A", "Ligue 1",
               "Eredivisie", "Championship"]:
    matches = db.query(Match).filter(
        Match.league == league, Match.status == "finished",
        Match.home_score.isnot(None),
    ).all()
    
    home_picks = 0; home_correct = 0
    away_picks = 0; away_correct = 0
    draw_picks = 0; draw_correct = 0
    
    for m in matches:
        pred = db.query(Prediction).filter(
            Prediction.match_id == m.id,
            Prediction.prediction_type == "1x2"
        ).first()
        if not pred or not pred.prediction_value:
            continue
        
        val = pred.prediction_value.lower()
        actual_result = "home" if m.home_score > m.away_score else ("away" if m.away_score > m.home_score else "draw")
        
        if "home" in val or val == "1":
            home_picks += 1
            if actual_result == "home": home_correct += 1
        elif "away" in val or val == "2":
            away_picks += 1
            if actual_result == "away": away_correct += 1
        elif "draw" in val or val == "x":
            draw_picks += 1
            if actual_result == "draw": draw_correct += 1
    
    total = home_picks + away_picks + draw_picks
    if total == 0:
        continue
    
    print(f"\n  {league}")
    if home_picks:
        print(f"    Home picks: {home_correct}/{home_picks} = {home_correct/home_picks*100:.0f}%")
    if away_picks:
        print(f"    Away picks: {away_correct}/{away_picks} = {away_correct/away_picks*100:.0f}%")
    if draw_picks:
        print(f"    Draw picks: {draw_correct}/{draw_picks} = {draw_correct/draw_picks*100:.0f}%")
    print(f"    Home bias: {home_picks/total*100:.0f}% of all picks")

db.close()
print(f"\n{'='*80}")
print("  ANALYSIS COMPLETE")
print(f"{'='*80}")
