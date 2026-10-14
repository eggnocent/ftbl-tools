"""`effective_stats_league`: kompetisi ASAL stats, sadar label provenance arbitrase."""
from backend.services.prediction_service import effective_stats_league


def test_plain_competition_label_is_returned_as_is():
    assert effective_stats_league(
        {"stats_source": "Fortuna Liga"}, "Fortuna Liga"
    ) == "Fortuna Liga"


def test_arbitrated_label_falls_back_to_stats_competition():
    stats = {"stats_source": "arbitrated:sofascore", "stats_competition": "Fortuna Liga"}
    assert effective_stats_league(stats, "Fortuna Liga") == "Fortuna Liga"


def test_arbitrated_label_falls_back_to_league_then_match():
    assert effective_stats_league(
        {"stats_source": "arbitrated:sofascore", "league": "Serie A"}, "Fortuna Liga"
    ) == "Serie A"
    assert effective_stats_league(
        {"stats_source": "arbitrated:sofascore"}, "Fortuna Liga"
    ) == "Fortuna Liga"


def test_diagnostic_arm_label_is_handled_too():
    stats = {"stats_source": "diagnostic:naive_both", "stats_competition": "Liga 1"}
    assert effective_stats_league(stats, "Liga 1") == "Liga 1"


def test_missing_source_falls_back_to_match_league():
    assert effective_stats_league({}, "Fortuna Liga") == "Fortuna Liga"
    assert effective_stats_league({"stats_source": None}, "Fortuna Liga") == "Fortuna Liga"


def test_real_cross_competition_is_still_reported():
    """Cup yang jatuh ke liga domestik tetap terbaca beda dari liga laga."""
    assert effective_stats_league({"stats_source": "Serie A"}, "Coppa Italia") == "Serie A"
