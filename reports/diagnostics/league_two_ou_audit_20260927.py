"""Read-only reproduction of the six analysis-only O/U decisions under audit.

Run from the repository root. This deliberately reproduces the earlier
in-memory pre-kickoff clock bypass; it is NOT a genuine forward backtest.
No provider calls, prediction writes, or production policy changes are made.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv

load_dotenv(ROOT / ".env")  # Values are never printed or included in artifacts.
os.environ["PREMATCH_TEMPORAL_GATE_OFF"] = "1"
logging.basicConfig(level=logging.ERROR)

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from backend.models.database import Match
import backend.services.prediction_service as service_module

MATCH_IDS = (49107, 49110, 49111, 49112, 49113, 49114)
EXPECTED_PICKS = (("Under", 2.5), ("Over", 2.5), ("Under", 3.5),
                  ("Over", 2.5), ("Over", 2.5), ("Over", 2.5))
OUTPUT = Path(__file__).with_suffix(".json")


def main() -> None:
    engine = create_engine(f"sqlite:///file:{ROOT / 'football.db'}?mode=ro&uri=true")
    actual_predict = service_module.predict_match
    rows = []
    for match_id, expected in zip(MATCH_IDS, EXPECTED_PICKS):
        with Session(engine) as db:
            match = db.get(Match, match_id)
            if match is None:
                raise RuntimeError(f"Missing fixture {match_id}")
            name = f"{match.home_team} - {match.away_team}"
            score = [match.home_score, match.away_score]
            fake_now = match.match_date - timedelta(seconds=1)
            captured = {}

            def capture(**kwargs):
                for key in ("home_stats", "away_stats", "h2h", "home_record", "away_record",
                            "market_odds", "league_ha_ratio", "ws_features", "prediction_as_of",
                            "historical_evidence_strict", "kickoff_at", "use_llm_turn1"):
                    captured[key] = copy.deepcopy(kwargs.get(key))
                out = actual_predict(**kwargs)
                captured["pre_readiness_ou"] = copy.deepcopy((out.get("predictions") or {}).get("over_under"))
                captured["poisson_probs"] = copy.deepcopy(out.get("poisson_probs"))
                captured["prediction_mode"] = out.get("prediction_mode")
                return out

            svc = service_module.PredictionService(db=db)
            set_committed_value(match, "status", "scheduled")
            with patch.object(service_module, "_now_wib_naive", return_value=fake_now), \
                 patch.object(service_module, "predict_match", side_effect=capture):
                for method in ("_write_llm_runtime_audit", "_write_llm_counterfactual_snapshot",
                               "_write_llm_market_candidate_snapshots", "_write_paper_trading_snapshot",
                               "_schedule_consensus_snapshot"):
                    setattr(svc, method, lambda *args, **kwargs: None)
                result = svc.predict_by_match_id(
                    match_id, backtest=False, use_llm_turn1=False, persist=False,
                    analysis_only=True, prediction_requested_at=fake_now,
                )
            if result.get("error"):
                raise RuntimeError(f"{name}: {result['error']}")
            ou = (result.get("predictions") or {}).get("over_under") or {}
            pick = (ou.get("prediction"), float(ou.get("line")))
            total = sum(score)
            win = (total > pick[1]) if pick[0] == "Over" else (total < pick[1])
            row = {
                "match_id": match_id, "match": name, "score": score, "total_goals": total,
                "reproduces_previous_pick": pick == expected, "settlement": "win" if win else "loss",
                "over_under": ou, "captured": captured,
                "lambda_trace": result.get("lambda_trace"),
                "data_quality": result.get("data_quality"),
                "source_arbitration": result.get("source_arbitration"),
                "feature_snapshot": result.get("feature_snapshot"),
            }
            rows.append(row)
            OUTPUT.write_text(json.dumps({"audit_only": True, "matches": rows}, indent=2, default=str))
            probs = captured.get("poisson_probs") or {}
            print(json.dumps({"match": name, "pick": pick, "score": score,
                              "settlement": row["settlement"], "reproduced": pick == expected,
                              "lambda": [probs.get("lambda_home"), probs.get("lambda_away")],
                              "model_pct": ou.get("model_pct")}), flush=True)
            db.rollback()
    engine.dispose()
    assert all(row["reproduces_previous_pick"] for row in rows), "Replay drifted from previous output"
    assert sum(row["settlement"] == "loss" for row in rows) == 5, "Five-loss symptom not reproduced"
    print(f"REPRODUCED: 5 losses / 6 picks. Evidence: {OUTPUT}", flush=True)


if __name__ == "__main__":
    main()
