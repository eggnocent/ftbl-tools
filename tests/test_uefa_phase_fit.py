from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core.prediction.uefa_phase_fit import (
    fit_uefa_phase_artifact,
    reconstruct_sofascore_rows,
)
from backend.core.prediction.uefa_phase_policy import artifact_checksum


def _event(event_id, timestamp, round_info, hg, ag, *, previous=None, home=1, away=2):
    return {
        "id": event_id,
        "startTimestamp": timestamp,
        "status": {"type": "finished"},
        "roundInfo": round_info,
        "homeTeam": {"id": home},
        "awayTeam": {"id": away},
        "homeScore": {"normaltime": hg},
        "awayScore": {"normaltime": ag},
        "previousLegEventId": previous,
    }


def test_reconstruction_distinguishes_both_playoff_namespaces_and_orients_aggregate():
    # Jul 2024 and Feb 2025 deliberately share Sofa's ambiguous round=636.
    q1 = _event(1, 1721768400, {"round": 636, "name": "Playoff round"}, 2, 0)
    q2 = _event(2, 1722373200, {"round": 636, "name": "Playoff round"}, 1, 0,
                previous=1, home=2, away=1)
    k1 = _event(3, 1739912400, {"round": 636, "name": "Playoff round"}, 1, 1)
    k2 = _event(4, 1740517200, {"round": 636, "name": "Playoff round"}, 2, 0,
                previous=3, home=2, away=1)
    rows = reconstruct_sofascore_rows([{
        "competition_code": "UCL", "season_key": "2024-2025",
        "events": [q1, q2, k1, k2],
    }])
    assert {row["stage_code"] for row in rows} == {"QUALIFYING", "KNOCKOUT_PHASE"}
    leg2 = {row["event_id"]: row for row in rows}["2"]
    assert leg2["aggregate_home_before"] == 0
    assert leg2["aggregate_away_before"] == 2
    assert leg2["evidence_mode"] == "RECONSTRUCTED"
    assert leg2["prediction_eligible"] is False


def test_fitter_is_deterministic_and_checksum_valid():
    rows = []
    for season_index, season in enumerate(("2024-2025", "2025-2026")):
        for competition_index, competition in enumerate(("UCL", "UEL", "UECL")):
            for index in range(180):
                hg = (index + competition_index) % 4
                ag = (index * 2 + season_index) % 3
                rows.append({
                    "competition_code": competition,
                    "season_key": season,
                    "event_id": f"{season}-{competition}-{index}",
                    "occurred_at": f"{2024 + season_index}-{9 + index // 90:02d}-{index % 28 + 1:02d}T12:00:00",
                    "phase_key": "LEAGUE_PHASE",
                    "family_key": "LEAGUE_PHASE",
                    "home_goals": hg,
                    "away_goals": ag,
                    "result_1x2": "home" if hg > ag else ("away" if ag > hg else "draw"),
                    "btts": hg > 0 and ag > 0,
                    "over_2_5": hg + ag > 2,
                })
    first = fit_uefa_phase_artifact(rows)
    second = fit_uefa_phase_artifact(reversed(rows))
    assert first["dataset_fingerprint"] == second["dataset_fingerprint"]
    assert first["artifact_checksum"] == artifact_checksum(first)
    assert first["dataset"]["training_rows"] == 540
    assert first["dataset"]["holdout_rows"] == 540
