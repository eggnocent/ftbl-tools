import logging
from sqlalchemy.orm import Session
from datetime import datetime, timedelta

from backend.models.database import Match, TeamStats, HeadToHead, Prediction, AccuracyLog, Standing, MatchStatistics, MatchLineup
from backend.services.ollama_service import predict_match
from backend.services.form_calculator import calculate_form, calculate_record, calculate_goal_streaks
from backend.services import odds_service

logger = logging.getLogger(__name__)


class PredictionService:
    def __init__(self, db: Session, model: str = "mistral"):
        self.db = db
        self.model = model

    def predict_by_match_id(self, match_id: int, backtest: bool = False) -> dict:
        """
        Full pipeline: ambil data → hitung form → call Ollama → simpan prediksi.
        backtest=True: izinkan predict finished match, langsung evaluate vs hasil aktual.
        """
        match = self.db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return {"error": f"Match {match_id} not found"}

        if match.status == "finished" and not backtest:
            return {"error": "Match already finished, no prediction needed"}

        tag = f"[{match.home_team} vs {match.away_team}]"
        logger.info(f"{'─'*60}")
        logger.info(f"▶ PREDICT {tag} [{match.league}] (match_id={match_id})")

        # 1. Ambil & enrich stats
        logger.info(f"  [1/8] Loading team stats...")
        home_stats = self._get_enriched_stats(match.home_team, match.league)
        away_stats = self._get_enriched_stats(match.away_team, match.league)
        h_xg = home_stats.get("xg_home_last5") or home_stats.get("xg_home_pm") or home_stats.get("xg_per_match")
        a_xg = away_stats.get("xg_away_last5") or away_stats.get("xg_away_pm") or away_stats.get("xg_per_match")
        logger.info(f"       xG/M → {match.home_team}: {h_xg} | {match.away_team}: {a_xg}")

        # 2. Hitung record & streaks dari match history di DB
        logger.info(f"  [2/8] Calculating form & records...")
        home_record = calculate_record(match.home_team, match.league, self.db)
        away_record = calculate_record(match.away_team, match.league, self.db)
        home_streaks = calculate_goal_streaks(match.home_team, match.league, self.db)
        away_streaks = calculate_goal_streaks(match.away_team, match.league, self.db)

        # 3. Update form di stats
        home_form = calculate_form(match.home_team, match.league, self.db)
        away_form = calculate_form(match.away_team, match.league, self.db)
        home_stats["form"] = home_form
        away_stats["form"] = away_form
        logger.info(f"       Form → {match.home_team}: {home_form or '—'} | {match.away_team}: {away_form or '—'}")

        # 4. Standings position
        logger.info(f"  [3/8] Loading standings...")
        home_standing = self._get_standing(match.home_team, match.league)
        away_standing = self._get_standing(match.away_team, match.league)
        if home_standing:
            home_stats["standing_position"] = home_standing.get("position")
            home_stats["standing_points"] = home_standing.get("points")
        if away_standing:
            away_stats["standing_position"] = away_standing.get("position")
            away_stats["standing_points"] = away_standing.get("points")
        h_pos = home_standing.get("position") if home_standing else "?"
        a_pos = away_standing.get("position") if away_standing else "?"
        logger.info(f"       Rank → {match.home_team}: #{h_pos} | {match.away_team}: #{a_pos}")

        # 5. Ambil H2H
        logger.info(f"  [4/8] Loading H2H...")
        h2h = self._get_h2h(match.home_team, match.away_team)
        logger.info(f"       H2H → {len(h2h)} matches found")

        # 6. Fetch odds dari The Odds API / API-Football
        logger.info(f"  [5/8] Fetching odds...")
        try:
            odds_service.fetch_and_save_odds(match_id, self.db)
            market_odds = odds_service.get_odds_summary(match_id, self.db)
            logger.info(f"       Odds → {'found' if market_odds else 'none'}")
        except Exception as e:
            logger.warning(f"       Odds fetch failed (non-critical): {e}")
            market_odds = None

        # 7. Load lineup dari Sofascore (jika sudah discrape)
        logger.info(f"  [6/8] Loading lineup...")
        home_lineup, away_lineup = None, None
        try:
            lineup_row = self.db.query(MatchLineup).filter(MatchLineup.match_id == match_id).first()
            if lineup_row:
                import json as _json
                home_lineup = {
                    "formation": lineup_row.home_formation,
                    "starting":  _json.loads(lineup_row.home_starting or "[]"),
                    "missing":   _json.loads(lineup_row.home_missing  or "[]"),
                }
                away_lineup = {
                    "formation": lineup_row.away_formation,
                    "starting":  _json.loads(lineup_row.away_starting or "[]"),
                    "missing":   _json.loads(lineup_row.away_missing  or "[]"),
                }
                logger.info(
                    f"       Lineup → {match.home_team} [{home_lineup['formation']}] absen={len(home_lineup['missing'])} | "
                    f"{match.away_team} [{away_lineup['formation']}] absen={len(away_lineup['missing'])}"
                )
            else:
                logger.info(f"       Lineup → not available")
        except Exception as e:
            logger.warning(f"       Lineup load failed (non-critical): {e}")

        # 8. Load Forebet data (jika sudah discrape)
        logger.info(f"  [7/8] Loading Forebet data...")
        forebet_data = None
        try:
            if match.forebet_data:
                forebet_data = _json.loads(match.forebet_data)
                logger.info(
                    f"       Forebet → 1X2={forebet_data.get('prob_home')}/{forebet_data.get('prob_draw')}/{forebet_data.get('prob_away')} "
                    f"pred={forebet_data.get('prediction_1x2')} score={forebet_data.get('predicted_score')}"
                )
            else:
                logger.info(f"       Forebet → not available")
        except Exception as e:
            logger.warning(f"       Forebet load failed (non-critical): {e}")

        # 9. Call Ollama (dengan market odds + lineup + forebet jika tersedia)
        logger.info(f"  [8/8] Calling LLM ({self.model})...")
        result = predict_match(
            home_team=match.home_team,
            away_team=match.away_team,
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
            forebet_data=forebet_data,
            model=self.model,
        )

        if "error" in result:
            logger.error(f"✗ PREDICT FAILED {tag}: {result['error']}")
            return result

        mode = result.get("prediction_mode", "single_shot")
        logger.info(f"       LLM → done (mode={mode})")

        # 10. Hapus prediksi lama untuk match ini (jika ada)
        # Hapus AccuracyLog terkait dulu agar tidak jadi orphan / double-count
        old_pred_ids = [
            p.id for p in self.db.query(Prediction.id).filter(Prediction.match_id == match_id).all()
        ]
        if old_pred_ids:
            self.db.query(AccuracyLog).filter(AccuracyLog.prediction_id.in_(old_pred_ids)).delete(
                synchronize_session=False
            )
        self.db.query(Prediction).filter(Prediction.match_id == match_id).delete()

        # 9. Simpan prediksi baru
        saved_types = self._save_predictions(match_id, result)

        # 10. Simpan best_bet ke kolom Match
        import json as _json
        best_bet = result.get("best_bet")
        if best_bet and isinstance(best_bet, dict):
            match.best_bet = _json.dumps(best_bet, ensure_ascii=False)
            self.db.commit()

        best_bet_str = ""
        if best_bet and isinstance(best_bet, dict):
            best_bet_str = f" | best_bet={best_bet.get('market')} {best_bet.get('selection')} ({best_bet.get('confidence')})"
        logger.info(f"       Saved {len(saved_types)} predictions: {saved_types}{best_bet_str}")

        # 11. Deteksi value bets (setelah prediksi tersimpan)
        try:
            value_bets = odds_service.detect_value_bets(match_id, self.db)
            if value_bets:
                logger.info(f"       Value bets → {len(value_bets)} found: {[v.get('market') for v in value_bets]}")
        except Exception as e:
            logger.warning(f"Value bet detection failed (non-critical): {e}")
            value_bets = []

        out = {
            "match_id": match_id,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "league": match.league,
            "match_date": match.match_date.isoformat() if match.match_date else None,
            "predictions_saved": saved_types,
            "summary": result.get("summary"),
            "predictions": self._extract_predictions(result),
            "best_bet": best_bet,
            "model_used": self.model,
            "has_odds": market_odds is not None,
            "value_bets": value_bets,
            "react_reasoning": result.get("react_reasoning"),
            "prediction_mode": result.get("prediction_mode", "single_shot"),
        }

        # 12. Backtest: langsung evaluasi vs hasil aktual
        if backtest and match.home_score is not None and match.away_score is not None:
            bt = self._evaluate_backtest(match_id, match)
            out["backtest"] = bt
            tag = f"[{match.home_team} vs {match.away_team}]"
            logger.info(
                f"  [Backtest] {tag} skor aktual {bt['actual_score']} | "
                f"{bt['correct']}/{bt['evaluable']} benar ({bt['accuracy_pct']}%)"
            )

        return out

    def predict_batch(self, days_ahead: int = 3, league: str | None = None) -> dict:
        """
        Predict semua upcoming matches dalam X hari ke depan.
        """
        cutoff = datetime.utcnow() + timedelta(days=days_ahead)
        query = self.db.query(Match).filter(
            Match.status == "scheduled",
            Match.match_date <= cutoff,
        )
        if league:
            query = query.filter(Match.league == league)

        matches = query.order_by(Match.match_date.asc()).all()

        if not matches:
            return {"message": "No upcoming matches found", "processed": 0}

        results = []
        errors = []

        for match in matches:
            try:
                result = self.predict_by_match_id(match.id)
                if "error" in result:
                    errors.append({"match_id": match.id, "error": result["error"]})
                else:
                    results.append({
                        "match_id": match.id,
                        "match": f"{match.home_team} vs {match.away_team}",
                        "predictions_saved": result["predictions_saved"],
                    })
            except Exception as e:
                logger.error(f"Error predicting match {match.id}: {e}")
                errors.append({"match_id": match.id, "error": str(e)})

        return {
            "processed": len(results),
            "errors": len(errors),
            "results": results,
            "error_details": errors,
        }

    def check_accuracy(self) -> dict:
        """
        Bandingkan prediksi yang sudah ada dengan hasil aktual.
        Update accuracy_log.
        """
        finished_matches = (
            self.db.query(Match)
            .filter(Match.status == "finished", Match.home_score.isnot(None))
            .all()
        )

        checked = 0
        correct = 0

        for match in finished_matches:
            predictions = (
                self.db.query(Prediction)
                .filter(Prediction.match_id == match.id)
                .all()
            )
            for pred in predictions:
                # Skip jika sudah dicek
                existing_log = (
                    self.db.query(AccuracyLog)
                    .filter(AccuracyLog.prediction_id == pred.id)
                    .first()
                )
                if existing_log:
                    if existing_log.was_correct:
                        correct += 1
                    checked += 1
                    continue

                was_correct = self._evaluate_prediction(match, pred)
                log = AccuracyLog(
                    prediction_id=pred.id,
                    was_correct=was_correct,
                    checked_at=datetime.utcnow(),
                )
                self.db.add(log)
                checked += 1
                if was_correct:
                    correct += 1

        self.db.commit()

        accuracy = round(correct / checked, 3) if checked > 0 else None
        return {
            "checked": checked,
            "correct": correct,
            "accuracy": accuracy,
            "accuracy_pct": f"{accuracy * 100:.1f}%" if accuracy else "N/A",
        }

    # ─── Private helpers ──────────────────────────────────────────────────────

    def _get_enriched_stats(self, team_name: str, league: str) -> dict:
        stats = (
            self.db.query(TeamStats)
            .filter(TeamStats.team_name == team_name, TeamStats.league == league)
            .first()
        )
        if not stats:
            return {"league": league}

        return {
            "league": stats.league,
            "matches_played": stats.matches_played,
            "goals_for": stats.goals_for,
            "goals_against": stats.goals_against,
            "xg": stats.xg,
            "xga": stats.xga,
            "xg_per_match": stats.xg_per_match,
            "xga_per_match": stats.xga_per_match,
            "avg_goals_for": stats.avg_goals_for,
            "avg_goals_against": stats.avg_goals_against,
            "form": stats.form,
            # Last 5 match stats
            "xg_last5":            stats.xg_last5,
            "xga_last5":           stats.xga_last5,
            "goals_for_last5":     stats.goals_for_last5,
            "goals_against_last5": stats.goals_against_last5,
            # Venue split stats (home vs away separate)
            "xg_home_pm":       stats.xg_home_pm,
            "xga_home_pm":      stats.xga_home_pm,
            "gf_home_pm":       stats.gf_home_pm,
            "ga_home_pm":       stats.ga_home_pm,
            "xg_away_pm":       stats.xg_away_pm,
            "xga_away_pm":      stats.xga_away_pm,
            "gf_away_pm":       stats.gf_away_pm,
            "ga_away_pm":       stats.ga_away_pm,
            "xg_home_last5":    stats.xg_home_last5,
            "xga_home_last5":   stats.xga_home_last5,
            "xg_away_last5":    stats.xg_away_last5,
            "xga_away_last5":   stats.xga_away_last5,
            # Sofascore stats
            "avg_possession": stats.avg_possession,
            "avg_shots": stats.avg_shots,
            "avg_shots_on_target": stats.avg_shots_on_target,
            "avg_corners": stats.avg_corners,
        }

    def _get_standing(self, team_name: str, league: str) -> dict | None:
        standing = (
            self.db.query(Standing)
            .filter(Standing.team_name == team_name, Standing.league == league)
            .first()
        )
        if not standing:
            return None
        return {
            "position": standing.position,
            "points": standing.points,
            "goal_difference": standing.goal_difference,
        }

    def _get_h2h(self, home_team: str, away_team: str) -> list[dict]:
        records = (
            self.db.query(HeadToHead)
            .filter(
                ((HeadToHead.home_team == home_team) & (HeadToHead.away_team == away_team))
                | ((HeadToHead.home_team == away_team) & (HeadToHead.away_team == home_team))
            )
            .order_by(HeadToHead.match_date.desc())
            .limit(5)
            .all()
        )
        return [
            {
                "home_team": r.home_team,
                "away_team": r.away_team,
                "match_date": r.match_date,
                "home_score": r.home_score,
                "away_score": r.away_score,
            }
            for r in records
        ]

    def _save_predictions(self, match_id: int, result: dict) -> list[str]:
        mapping = {
            "1x2": lambda d: d.get("prediction", ""),
            "asian_handicap": lambda d: f"{d.get('side', '')} {d.get('line', '')}",
            "over_under": lambda d: f"{d.get('prediction', '')} {d.get('line', '')}",
            "btts": lambda d: d.get("prediction", ""),
            "eu_handicap": lambda d: f"{d.get('side', '')} {d.get('line', '')}",
        }

        saved = []
        for pred_type, value_fn in mapping.items():
            pred_data = result.get(pred_type)
            if not pred_data:
                continue

            prediction = Prediction(
                match_id=match_id,
                prediction_type=pred_type,
                prediction_value=value_fn(pred_data).strip(),
                confidence=pred_data.get("confidence"),
                reasoning=pred_data.get("reasoning"),
                ollama_model=self.model,
            )
            self.db.add(prediction)
            saved.append(pred_type)

        self.db.commit()
        return saved

    def _extract_predictions(self, result: dict) -> dict:
        keys = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap"]
        return {k: result[k] for k in keys if k in result}

    def get_backtest_summary(self, league: str | None = None) -> dict:
        """
        Evaluasi semua finished matches yang punya predictions di DB.
        Return: per-market accuracy + overall + match-by-match list.
        """
        q = self.db.query(Match).filter(Match.status == "finished")
        if league:
            q = q.filter(Match.league == league)
        finished = q.all()

        results = []
        per_market: dict[str, dict] = {}

        for match in finished:
            if match.home_score is None or match.away_score is None:
                continue
            preds = self.db.query(Prediction).filter(Prediction.match_id == match.id).all()
            if not preds:
                continue

            bt = self._evaluate_backtest(match.id, match)
            results.append({
                "match_id":     match.id,
                "home_team":    match.home_team,
                "away_team":    match.away_team,
                "match_date":   match.match_date.isoformat() if match.match_date else None,
                "league":       match.league,
                "actual_score": bt["actual_score"],
                "correct":      bt["correct"],
                "evaluable":    bt["evaluable"],
                "accuracy_pct": bt["accuracy_pct"],
                "markets":      bt["markets"],
            })

            for mkt, mdata in bt["markets"].items():
                if mkt not in per_market:
                    per_market[mkt] = {"correct": 0, "evaluable": 0}
                if mdata["correct"] is not None:
                    per_market[mkt]["evaluable"] += 1
                    if mdata["correct"]:
                        per_market[mkt]["correct"] += 1

        for mkt in per_market:
            ev = per_market[mkt]["evaluable"]
            c  = per_market[mkt]["correct"]
            per_market[mkt]["accuracy_pct"] = round(c / ev * 100) if ev > 0 else None

        total_correct   = sum(r["correct"] for r in results)
        total_evaluable = sum(r["evaluable"] for r in results)

        return {
            "total_matches":         len(results),
            "total_evaluable":       total_evaluable,
            "total_correct":         total_correct,
            "overall_accuracy_pct":  round(total_correct / total_evaluable * 100) if total_evaluable > 0 else None,
            "per_market":            per_market,
            "matches":               sorted(results, key=lambda r: r.get("match_date") or "", reverse=True),
            "league_filter":         league,
        }

    def _evaluate_backtest(self, match_id: int, match: Match) -> dict:
        """
        Evaluasi semua prediksi vs hasil aktual untuk satu match.
        Return dict lengkap: per-market result + summary.
        """
        hs  = match.home_score
        as_ = match.away_score
        actual_1x2    = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
        actual_total  = hs + as_
        actual_btts   = hs > 0 and as_ > 0

        predictions = (
            self.db.query(Prediction)
            .filter(Prediction.match_id == match_id)
            .all()
        )

        markets = {}
        correct = 0
        evaluable = 0

        for pred in predictions:
            was = self._evaluate_prediction(match, pred)
            markets[pred.prediction_type] = {
                "predicted":  pred.prediction_value,
                "confidence": pred.confidence,
                "correct":    was,
                "reasoning":  pred.reasoning,
            }
            if was is not None:
                evaluable += 1
                if was:
                    correct += 1

        return {
            "actual_score": f"{hs}-{as_}",
            "actual_1x2":   actual_1x2,
            "actual_total": actual_total,
            "actual_btts":  actual_btts,
            "markets":      markets,
            "correct":      correct,
            "evaluable":    evaluable,
            "accuracy_pct": round(correct / evaluable * 100) if evaluable > 0 else None,
        }

    def _evaluate_prediction(self, match: Match, pred: Prediction) -> bool | None:
        """Evaluasi apakah prediksi benar berdasarkan hasil aktual."""
        hs = match.home_score
        as_ = match.away_score

        if hs is None or as_ is None:
            return None

        actual_1x2 = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
        total_goals = hs + as_
        btts_actual = hs > 0 and as_ > 0

        if pred.prediction_type == "1x2":
            return pred.prediction_value == actual_1x2

        if pred.prediction_type == "over_under":
            # Format: "Over 2.5" atau "Under 3"
            parts = pred.prediction_value.split()
            if len(parts) == 2:
                direction, line = parts[0], float(parts[1])
                if direction == "Over":
                    return total_goals > line
                elif direction == "Under":
                    return total_goals < line
            return None

        if pred.prediction_type == "btts":
            return (pred.prediction_value == "Yes") == btts_actual

        if pred.prediction_type in ("asian_handicap", "eu_handicap"):
            # Format: "Home -1" / "Away +0.5" / "Home -0.75" / "Away +0.25"
            parts = pred.prediction_value.split()
            if len(parts) != 2:
                return None
            side = parts[0]
            try:
                line = float(parts[1])
            except ValueError:
                return None
            if side not in ("Home", "Away"):
                return None

            def _adj(l):
                return (hs + l) - as_ if side == "Home" else (as_ + l) - hs

            if pred.prediction_type == "asian_handicap":
                # Deteksi quarter ball: desimal .25 atau .75
                frac = abs(abs(line) % 1)
                is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01

                if is_quarter:
                    # Quarter ball = half bet pada (line-0.25) dan (line+0.25)
                    low, high = line - 0.25, line + 0.25
                    ad_low, ad_high = _adj(low), _adj(high)
                    is_whole_low  = abs(low  - round(low))  < 1e-9
                    is_whole_high = abs(high - round(high)) < 1e-9
                    push_low  = is_whole_low  and abs(ad_low)  < 1e-9
                    push_high = is_whole_high and abs(ad_high) < 1e-9
                    win_low   = ad_low  > 1e-9
                    win_high  = ad_high > 1e-9

                    if win_low  and win_high:  return True   # full win
                    if not win_low and not push_low and not win_high and not push_high:
                        return False  # full lose
                    # Half win / half lose → tidak evaluable
                    return None
                else:
                    # Half line (-0.5, -1.5) atau whole line (-1, -2)
                    adj_diff = _adj(line)
                    if abs(adj_diff) < 1e-9:
                        return None  # push (whole line)
                    return adj_diff > 0
            else:  # eu_handicap (3-way): draw setelah handicap = prediksi salah
                return _adj(line) > 0

        return None
