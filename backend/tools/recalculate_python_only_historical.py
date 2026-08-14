"""Persist a PIT-safe, Python-only historical backtest in isolated tables.

No LLM is called, and production Prediction/AccuracyLog/Match rows are never
mutated.  The runner is resumable by run id and records explicit skips/errors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter
from datetime import datetime
from typing import Any
from uuid import uuid4

from backend.core.prediction.prior_xg_resolver import resolve_prior_xg
from backend.core.prediction.seasonal_stats_blend import (
    applied_confidence_haircut,
    blend_lambda_inputs,
    prior_season_key,
)
from backend.core.eval.forward_eval_metrics import brier_1x2, brier_ou, log_loss_1x2, log_loss_ou
from backend.models.database import BacktestRun, BacktestRunMatch, Match, SessionLocal, TeamStats
from backend.scraper.espn import season_date_bounds
from backend.services.form_calculator import calculate_form, calculate_record
from backend.services.llm_service import predict_match
from backend.services.prediction_service import PredictionService
from backend.services.team_identity_service import resolve_team_stats_row


CONTRACT_VERSION = "python_only_pit_safe_historical_v1"
MODE = "python_only_pit_safe"
DEFAULT_SEASONS = ("2025", "2025-2026")


def _prior_ended_before_kickoff(match: Match) -> bool:
    prior = prior_season_key(match.season)
    if not prior or not match.match_date:
        return False
    try:
        _, prior_end = season_date_bounds(prior)
        target_start, _ = season_date_bounds(match.season)
    except (TypeError, ValueError):
        return False
    return prior_end < target_start and prior_end < match.match_date


def _prior_row(db: Any, match: Match, team_name: str, canonical_id: int | None) -> TeamStats | None:
    prior = prior_season_key(match.season)
    if not prior:
        return None
    row = resolve_team_stats_row(
        db, team_name, match.league, canonical_team_id=canonical_id,
        preferred_season=prior, excluded_seasons=("PIT", "NT_PIT"),
    )
    if row and row.season == prior:
        return row
    return (
        db.query(TeamStats)
        .filter(
            TeamStats.team_name == team_name, TeamStats.league == match.league,
            TeamStats.season == prior, TeamStats.matches_played > 0,
        ).order_by(TeamStats.id).first()
    )


def _candidate_baseline(db: Any, stats: TeamStats) -> tuple[dict[str, float] | None, dict[str, Any]]:
    rates, provenance = resolve_prior_xg(db, stats)
    return rates, provenance


def _pit_stats(service: PredictionService, match: Match, team_name: str, canonical_id: int | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    row = _prior_row(service.db, match, team_name, canonical_id)
    if row is None:
        return None, {"reason": "PIT_PRIOR_TEAM_STATS_MISSING"}
    baseline, provenance = _candidate_baseline(service.db, row)
    if baseline is None:
        return None, {"reason": "PIT_PRIOR_XG_MISSING"}
    completed, current = service._seasonal_observed_rates(match, team_name, match.season)
    blended = blend_lambda_inputs(
        current, baseline, completed_matches=completed,
        prior_source=str(provenance.get("source")), prior_matches=row.matches_played,
    )
    current_stats = service._get_match_stats_avg(
        team_name, match.league, season=match.season,
        cutoff_at=match.match_date, exclude_match_id=match.id,
    )
    # Only as-of match-history aggregates are admitted.  Do not bring live
    # TeamStats shot/form aggregates from the target season into replay.
    blended.update({
        "avg_shots": current_stats.get("ms_avg_shots"),
        "avg_shots_on_target": current_stats.get("ms_avg_shots_on_target"),
        "avg_corners": current_stats.get("ms_avg_corners"),
        "ppda": None,
        "stats_source": "pit_match_history",
        # Same rule as production: a prior that carries no weight carries no
        # penalty.  Replay must not disagree with the pipeline it replays.
        "xg_estimate_confidence_haircut": applied_confidence_haircut(
            blended.get("seasonal_blend"), provenance.get("confidence_haircut"),
        ),
        "seasonal_blend": {
            **(blended.get("seasonal_blend") or {}),
            "prior_xg": provenance,
            "recent_xg": {
                "available": bool(current.get("_current_xg_matches", 0) >= 3),
                "overall_matches": int(current.get("_current_xg_matches") or 0),
                "reason": "PIT_MATCH_HISTORY_ONLY",
            },
        },
    })
    return blended, provenance


def _eligible_matches(db: Any, seasons: tuple[str, ...]) -> list[Match]:
    return (
        db.query(Match)
        .filter(
            Match.season.in_(seasons), Match.status == "finished",
            Match.home_score.isnot(None), Match.away_score.isnot(None), Match.match_date.isnot(None),
        ).order_by(Match.match_date, Match.id).all()
    )


def _config_hash(seasons: tuple[str, ...]) -> str:
    payload = json.dumps({"contract": CONTRACT_VERSION, "mode": MODE, "seasons": seasons}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _create_or_resume_run(db: Any, seasons: tuple[str, ...], run_id: str | None, requested: int) -> BacktestRun:
    config_hash = _config_hash(seasons)
    if run_id:
        run = db.get(BacktestRun, run_id)
        if not run:
            raise ValueError(f"backtest run not found: {run_id}")
        if run.config_hash != config_hash:
            raise ValueError("run configuration mismatch; cannot resume")
        return run
    run = BacktestRun(
        id=f"bt-{uuid4().hex[:20]}", contract_version=CONTRACT_VERSION, mode=MODE,
        seasons_json=list(seasons), config_hash=config_hash, status="PENDING", requested_matches=requested,
    )
    db.add(run)
    db.commit()
    return run


def _result_provenance(home: dict[str, Any], away: dict[str, Any]) -> dict[str, Any]:
    return {
        "home": (home.get("seasonal_blend") or {}).get("prior_xg", {}),
        "away": (away.get("seasonal_blend") or {}).get("prior_xg", {}),
        "policy": "match_history_current_plus_completed_prior_baseline",
    }


def _process_match(db: Any, service: PredictionService, match: Match) -> tuple[str, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    if not _prior_ended_before_kickoff(match):
        return "SKIPPED", "SKIPPED_PIT_PRIOR_SEASON_NOT_COMPLETE", None, None
    home, home_meta = _pit_stats(service, match, match.home_team, match.home_canonical_team_id)
    away, away_meta = _pit_stats(service, match, match.away_team, match.away_canonical_team_id)
    if home is None or away is None:
        reason = (home_meta if home is None else away_meta).get("reason", "PIT_INPUT_UNAVAILABLE")
        return "SKIPPED", str(reason), None, {"home": home_meta, "away": away_meta}
    home_record = calculate_record(match.home_team, match.league, db, season=match.season, cutoff_at=match.match_date)
    away_record = calculate_record(match.away_team, match.league, db, season=match.season, cutoff_at=match.match_date)
    home["form"] = calculate_form(match.home_team, match.league, db, season=match.season, cutoff_at=match.match_date)
    away["form"] = calculate_form(match.away_team, match.league, db, season=match.season, cutoff_at=match.match_date)
    # Calling predict_match with this flag takes the Python selector path and
    # never initializes an LLM client.  Odds, lineups, web/WS features, and
    # current-season aggregate TeamStats are deliberately absent.
    result = predict_match(
        home_team=match.home_team, away_team=match.away_team,
        home_stats=home, away_stats=away, h2h=[], home_record=home_record,
        away_record=away_record, market_odds=None, match_league=match.league,
        use_llm_turn1=False,
    )
    return "PROCESSED", None, result, _result_provenance(home, away)


def _refresh_run_summary(db: Any, run: BacktestRun) -> dict[str, Any]:
    records = db.query(BacktestRunMatch).filter(BacktestRunMatch.run_id == run.id).all()
    counts = Counter(record.status for record in records)
    reasons = Counter(record.reason_code for record in records if record.reason_code)
    run.processed_matches = counts["PROCESSED"]
    run.skipped_matches = counts["SKIPPED"]
    run.error_matches = counts["ERROR"]
    run.aggregate_json = {
        "status_counts": dict(counts),
        "reason_counts": dict(reasons),
        "metrics": _metrics_summary(records),
    }
    return run.aggregate_json


def _as_probability(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1.0:
        number /= 100.0
    return number if 0.0 <= number <= 1.0 else None


def _empty_metrics() -> dict[str, dict[str, float | int]]:
    return {
        "1x2": {"n": 0, "brier_total": 0.0, "logloss_total": 0.0, "hits": 0},
        "over_under_2_5": {"n": 0, "brier_total": 0.0, "logloss_total": 0.0, "bias_total": 0.0, "hits": 0},
        "btts": {"n": 0, "brier_total": 0.0, "logloss_total": 0.0, "bias_total": 0.0, "hits": 0},
    }


def _finalize_metrics(totals: dict[str, dict[str, float | int]]) -> dict[str, dict[str, float | int | None]]:
    result: dict[str, dict[str, float | int | None]] = {}
    for market, values in totals.items():
        n = int(values["n"])
        payload: dict[str, float | int | None] = {"n": n}
        for source, target in (("brier_total", "brier"), ("logloss_total", "logloss"), ("bias_total", "calibration_bias")):
            if source in values:
                payload[target] = round(float(values[source]) / n, 6) if n else None
        if "hits" in values:
            payload["hit_rate"] = round(int(values["hits"]) / n, 6) if n else None
        result[market] = payload
    return result


def _accumulate_metrics(totals: dict[str, dict[str, float | int]], record: BacktestRunMatch) -> None:
    """Score raw Poisson probabilities; picks remain separately auditable.

    The score is deliberately based on the persisted ensemble probabilities,
    not on market confidence, because confidence may be capped/gated after the
    probability calculation and is not a calibrated event probability.
    """
    if record.status != "PROCESSED" or record.actual_home_score is None or record.actual_away_score is None:
        return
    result = record.result_json or {}
    poisson = result.get("poisson_probs") or {}
    home_goals, away_goals = int(record.actual_home_score), int(record.actual_away_score)
    outcome = "home_win" if home_goals > away_goals else "draw" if home_goals == away_goals else "away_win"

    p1x2 = poisson.get("p1x2") or {}
    ph, pd, pa = (_as_probability(p1x2.get(key)) for key in ("home", "draw", "away"))
    score_brier = brier_1x2(ph, pd, pa, outcome)
    score_logloss = log_loss_1x2(ph, pd, pa, outcome)
    if score_brier is not None and score_logloss is not None:
        entry = totals["1x2"]
        entry["n"] += 1
        entry["brier_total"] += score_brier
        entry["logloss_total"] += score_logloss
        pick = str((result.get("1x2") or {}).get("prediction") or "").lower()
        entry["hits"] += int((pick in {"home", "1"} and outcome == "home_win") or (pick in {"draw", "x"} and outcome == "draw") or (pick in {"away", "2"} and outcome == "away_win"))

    p_over = _as_probability((poisson.get("ou_table") or {}).get("2.5"))
    over_brier = brier_ou(p_over, home_goals, away_goals)
    over_logloss = log_loss_ou(p_over, None, home_goals, away_goals)
    if over_brier is not None and over_logloss is not None:
        entry = totals["over_under_2_5"]
        actual_over = home_goals + away_goals > 2.5
        entry["n"] += 1
        entry["brier_total"] += over_brier
        entry["logloss_total"] += over_logloss
        entry["bias_total"] += float(p_over) - float(actual_over)
        pick = str((result.get("over_under") or {}).get("prediction") or "").lower()
        entry["hits"] += int((pick == "over") == actual_over)

    p_yes = _as_probability((poisson.get("p_btts") or {}).get("yes"))
    if p_yes is not None:
        entry = totals["btts"]
        actual_yes = home_goals > 0 and away_goals > 0
        p_pick = p_yes if actual_yes else 1.0 - p_yes
        import math
        entry["n"] += 1
        entry["brier_total"] += (p_yes - float(actual_yes)) ** 2
        entry["logloss_total"] += -math.log(max(1e-7, min(1 - 1e-7, p_pick)))
        entry["bias_total"] += p_yes - float(actual_yes)
        pick = str((result.get("btts") or {}).get("prediction") or "").lower()
        entry["hits"] += int((pick == "yes") == actual_yes)


def _metrics_summary(records: list[BacktestRunMatch]) -> dict[str, Any]:
    overall = _empty_metrics()
    by_league: dict[str, dict[str, dict[str, float | int]]] = {}
    for record in records:
        _accumulate_metrics(overall, record)
        league_totals = by_league.setdefault(record.league or "UNKNOWN", _empty_metrics())
        _accumulate_metrics(league_totals, record)
    return {
        "probability_source": "persisted_poisson_ensemble_pre_market_caps",
        "overall": _finalize_metrics(overall),
        "by_league": {league: _finalize_metrics(values) for league, values in sorted(by_league.items())},
        "market_settlement": _market_settlement_summary(records),
    }


_SIX_MARKETS = ("1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance")


def _line(value: Any) -> float | None:
    try:
        return float(str(value).replace("−", "-"))
    except (TypeError, ValueError):
        return None


def _asian_result(value: float) -> float:
    """Return unit result before odds: 1 win, 0 push, -1 loss.

    Quarter lines settle as two adjacent half-stakes, so +/-0.5 represents a
    half win/loss.  The helper is used for both Asian Handicap and O/U.
    """
    rounded = round(value * 4) / 4
    if abs((rounded * 4) % 2) == 1:
        lower = rounded - 0.25
        upper = rounded + 0.25
        return (_asian_result(lower) + _asian_result(upper)) / 2
    if rounded > 0:
        return 1.0
    if rounded < 0:
        return -1.0
    return 0.0


def _empty_settlement() -> dict[str, dict[str, float | int]]:
    return {market: {"n": 0, "wins": 0, "half_wins": 0, "pushes": 0, "half_losses": 0, "losses": 0, "unit_total": 0.0} for market in _SIX_MARKETS}


def _add_settlement(bucket: dict[str, float | int], result: float | None) -> None:
    if result is None:
        return
    bucket["n"] += 1
    bucket["unit_total"] += result
    if result == 1:
        bucket["wins"] += 1
    elif result == 0.5:
        bucket["half_wins"] += 1
    elif result == 0:
        bucket["pushes"] += 1
    elif result == -0.5:
        bucket["half_losses"] += 1
    else:
        bucket["losses"] += 1


def _settlement_for_record(record: BacktestRunMatch, market: str) -> float | None:
    if record.status != "PROCESSED" or record.actual_home_score is None or record.actual_away_score is None:
        return None
    payload = ((record.result_json or {}).get(market) or {})
    home, away = int(record.actual_home_score), int(record.actual_away_score)
    if market == "1x2":
        pick = str(payload.get("prediction") or "").lower()
        if pick not in {"home", "away", "draw"}:
            return None
        return float((pick == "home" and home > away) or (pick == "away" and away > home) or (pick == "draw" and home == away)) * 2 - 1
    if market == "btts":
        pick = str(payload.get("prediction") or "").lower()
        actual = home > 0 and away > 0
        return float((pick == "yes") == actual) * 2 - 1 if pick in {"yes", "no"} else None
    if market == "double_chance":
        selection = str(payload.get("prediction") or payload.get("selection") or "").upper().replace(" ", "")
        actual = "1" if home > away else "2" if away > home else "X"
        return float(actual in selection) * 2 - 1 if selection in {"1X", "X2", "12"} else None
    if market == "over_under":
        line = _line(payload.get("line"))
        direction = str(payload.get("prediction") or "").lower()
        if line is None or direction not in {"over", "under"}:
            return None
        signed = (home + away - line) if direction == "over" else (line - home - away)
        return _asian_result(signed)
    side = str(payload.get("side") or payload.get("prediction") or "").lower()
    line = _line(payload.get("line"))
    if line is None or side not in {"home", "away"}:
        return None
    signed = (home - away if side == "home" else away - home) + line
    if market == "asian_handicap":
        return _asian_result(signed)
    if market == "eu_handicap":
        # EU handicap has no refund state: an adjusted draw is a losing side bet.
        return 1.0 if signed > 0 else -1.0
    return None


def _finalize_settlement(totals: dict[str, dict[str, float | int]]) -> dict[str, dict[str, float | int | None]]:
    result: dict[str, dict[str, float | int | None]] = {}
    for market, values in totals.items():
        n = int(values["n"])
        result[market] = {
            "n": n,
            "wins": int(values["wins"]),
            "half_wins": int(values["half_wins"]),
            "pushes": int(values["pushes"]),
            "half_losses": int(values["half_losses"]),
            "losses": int(values["losses"]),
            "positive_settlement_rate": round((int(values["wins"]) + int(values["half_wins"])) / n, 6) if n else None,
            "mean_unit_return_before_odds": round(float(values["unit_total"]) / n, 6) if n else None,
        }
    return result


def _market_settlement_summary(records: list[BacktestRunMatch]) -> dict[str, Any]:
    totals = _empty_settlement()
    for record in records:
        for market in _SIX_MARKETS:
            _add_settlement(totals[market], _settlement_for_record(record, market))
    return {
        "definition": "settlement at the exact persisted market line; unit return excludes odds/commission",
        "overall": _finalize_settlement(totals),
    }


def run(*, seasons: tuple[str, ...] = DEFAULT_SEASONS, run_id: str | None = None, batch_size: int = 100, limit: int | None = None) -> dict[str, Any]:
    db = SessionLocal()
    try:
        matches = _eligible_matches(db, seasons)
        if limit is not None:
            matches = matches[:limit]
        backtest = _create_or_resume_run(db, seasons, run_id, len(matches))
        done = {item[0] for item in db.query(BacktestRunMatch.match_id).filter(BacktestRunMatch.run_id == backtest.id).all()}
        backtest.status = "RUNNING"
        backtest.started_at = backtest.started_at or datetime.utcnow()
        db.commit()
        service = PredictionService(db, read_season=None)
        writes = 0
        for match in matches:
            if match.id in done:
                continue
            started = time.monotonic()
            try:
                status, reason, result, provenance = _process_match(db, service, match)
            except Exception as exc:
                status, reason, result, provenance = "ERROR", f"ERROR:{type(exc).__name__}", None, {"error": str(exc)[:500]}
            db.add(BacktestRunMatch(
                run_id=backtest.id, match_id=match.id, status=status, reason_code=reason,
                season=match.season, league=match.league, kickoff_at=match.match_date,
                actual_home_score=match.home_score, actual_away_score=match.away_score,
                prediction_mode="python_only", result_json=result, provenance_json=provenance,
                runtime_ms=round((time.monotonic() - started) * 1000),
            ))
            writes += 1
            if writes % batch_size == 0:
                db.flush()
                _refresh_run_summary(db, backtest)
                db.commit()
        db.flush()
        _refresh_run_summary(db, backtest)
        completed = db.query(BacktestRunMatch).filter(BacktestRunMatch.run_id == backtest.id).count()
        backtest.status = "COMPLETE" if completed == len(matches) else "PARTIAL"
        backtest.completed_at = datetime.utcnow() if backtest.status == "COMPLETE" else None
        db.commit()
        return {"run_id": backtest.id, "status": backtest.status, "requested": len(matches), **(backtest.aggregate_json or {})}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", action="append", default=[])
    parser.add_argument("--run-id", help="resume an existing run")
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--limit", type=int, help="diagnostic cap; omit for all matches")
    args = parser.parse_args()
    seasons = tuple(args.season or DEFAULT_SEASONS)
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    print(json.dumps(run(seasons=seasons, run_id=args.run_id, batch_size=args.batch_size, limit=args.limit), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
