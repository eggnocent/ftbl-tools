"""Regression coverage for weak legacy availability and grounded H2H prompts."""
from types import SimpleNamespace


def _absence_only_legacy_row():
    # This is the real storage shape: JSON text ``[]`` is truthy in Python,
    # even though there is no starting XI or formation.
    return SimpleNamespace(
        home_formation=None,
        away_formation=None,
        home_starting="[]",
        away_starting="[]",
        home_bench="[]",
        away_bench="[]",
        home_missing='[{"name": "Home Key Player", "type": "missing", "goals": 5}]',
        away_missing='[{"name": "Away Fringe Player", "type": "missing", "goals": 0}]',
    )


def test_absence_only_legacy_row_is_context_only_not_confirmed_lineup():
    """Empty JSON starter arrays must not promote absences into a strong signal."""
    from backend.services.prediction_service import _legacy_lineup_context
    from backend.core.formatters.lineup import _format_lineup_section

    home, away = _legacy_lineup_context(_absence_only_legacy_row())

    assert home["starting"] == []
    assert home["missing"] == []  # no player/lambda pipeline input
    assert home["availability_confidence"] == "context_only"
    assert home["context_missing"][0]["name"] == "Home Key Player"
    assert away["missing"] == []

    section = _format_lineup_section("Home", "Away", home, away)
    assert "UNCONFIRMED AVAILABILITY" in section
    assert "must not be treated as confirmed absences" in section
    assert "Home Key Player" in section
    assert "⚠ Absen:" not in section


def test_legacy_lineup_with_formation_keeps_absences_as_confirmed_signal():
    from backend.services.prediction_service import _legacy_lineup_context

    row = _absence_only_legacy_row()
    row.home_formation = "4-3-3"
    home, away = _legacy_lineup_context(row)

    assert home["availability_confidence"] == "confirmed_lineup"
    assert home["missing"][0]["name"] == "Home Key Player"
    assert "context_missing" not in home
    # Confirmation is per team: a home formation cannot authenticate the
    # away-side absence-only payload.
    assert away["availability_confidence"] == "context_only"
    assert away["missing"] == []


def test_turn1_prompt_forbids_h2h_venue_inference_outside_listed_matches():
    from backend.services.llm_service import _build_turn1_prompt

    prompt = _build_turn1_prompt(
        "Middlesbrough", "Watford", {}, {},
        [{
            "match_date": "01 Nov 2025", "home_team": "Watford",
            "away_team": "Middlesbrough", "home_score": 3, "away_score": 0,
        }],
        None, None, None, None, "Championship",
    )

    assert "Watford 3–0 Middlesbrough" in prompt
    assert "H2H GROUNDING (mandatory)" in prompt
    assert "only venue/result facts explicitly present" in prompt
    assert "Do not move a score to another venue" in prompt


def test_turn1_prompt_treats_context_only_availability_as_weak():
    from backend.services.llm_service import _build_turn1_prompt

    weak = {
        "formation": None,
        "starting": [],
        "missing": [],
        "context_missing": [{"name": "Unconfirmed Player", "type": "missing"}],
        "availability_confidence": "context_only",
    }
    prompt = _build_turn1_prompt(
        "Home", "Away", {}, {}, [], None, None, None, None, "League",
        home_lineup=weak,
    )

    assert "weak context only, not as a confirmed absence" in prompt
    assert "UNCONFIRMED AVAILABILITY" in prompt
