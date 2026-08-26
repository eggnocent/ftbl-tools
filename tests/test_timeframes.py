from datetime import datetime

from backend.core.timeframes import (
    availability_cutoff_utc,
    event_cutoff_wib,
    wib_naive_to_utc_naive,
)


def test_wib_kickoff_is_converted_before_availability_comparison():
    kickoff = datetime(2026, 8, 26, 1, 45)

    assert wib_naive_to_utc_naive(kickoff) == datetime(2026, 8, 25, 18, 45)
    assert availability_cutoff_utc(
        kickoff,
        now_utc=datetime(2026, 8, 26, 12, 0),
    ) == datetime(2026, 8, 25, 18, 45)


def test_event_cutoff_stays_in_wib_wall_time():
    kickoff = datetime(2026, 8, 26, 1, 45)

    assert event_cutoff_wib(
        kickoff,
        now_wib=datetime(2026, 8, 25, 20, 0),
    ) == datetime(2026, 8, 25, 20, 0)
