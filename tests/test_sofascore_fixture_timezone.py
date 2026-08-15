from datetime import datetime, timezone

from backend.scraper.sofascore import _parse_event_fixture


def _event(ts: int) -> dict:
    return {
        "id": 48264,
        "startTimestamp": ts,
        "status": {"type": "notstarted"},
        "homeTeam": {"name": "FK Čukarički"},
        "awayTeam": {"name": "OFK Beograd"},
        "tournament": {"uniqueTournament": {"id": 210}},
        "season": {"name": "Superliga 26/27"},
        "homeScore": {},
        "awayScore": {},
    }


def test_sofascore_start_timestamp_is_stored_as_wib_naive():
    # 18:00 UTC = 01:00 WIB on the following day.
    ts = int(datetime(2026, 8, 15, 18, 0, tzinfo=timezone.utc).timestamp())
    parsed = _parse_event_fixture(_event(ts), "SuperLiga")

    assert parsed["match_date"] == datetime(2026, 8, 16, 1, 0)

