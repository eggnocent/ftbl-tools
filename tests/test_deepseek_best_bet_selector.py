import pytest

from backend.services.deepseek_best_bet_service import (
    NoBetAbstention,
    select_validated_candidate,
)


def _diagnostic():
    return {
        "selector_arm": "robust_ev_production",
        "candidates": [
            {
                "market": "over_under",
                "selection": "Under 3.5",
                "contract_key": "ou:under:3.50",
                "market_candidate_id": "ou-id",
                "odds": 1.58,
                "entry_odds": 1.58,
                "robust_expected_value": 0.04,
                "expected_value": 0.12,
                "eligible": True,
                "economics_status": "AVAILABLE",
            },
            {
                "market": "double_chance",
                "selection": "X2",
                "contract_key": "dc:x2",
                "market_candidate_id": "dc-id",
                "odds": 1.69,
                "entry_odds": 1.69,
                "robust_expected_value": 0.065,
                "expected_value": 0.15,
                "eligible": True,
                "economics_status": "AVAILABLE",
            },
            {
                "market": "btts",
                "selection": "Yes",
                "market_candidate_id": "missing-id",
                "odds": None,
                "entry_odds": None,
                "eligible": False,
                "economics_status": "UNAVAILABLE_MISSING_EXACT_QUOTE",
            },
        ],
    }


def test_deepseek_selection_accepts_only_an_eligible_candidate():
    result = {
        "best_bet": {"market": "over_under", "selection": "Under 3.5"},
        "over_under": {"confidence": 0.60},
        "double_chance": {"confidence": 0.60},
    }

    selected = select_validated_candidate(
        result,
        _diagnostic(),
        chooser=lambda candidates: {"selected_candidate_id": "dc-id", "reasoning": "best robust value"},
    )

    assert selected["market_candidate_id"] == "dc-id"
    assert result["best_bet"]["market"] == "double_chance"
    assert result["best_bet"]["selection"] == "X2"
    assert result["best_bet"]["selector_arm"] == "deepseek"
    assert result["deepseek_best_bet"]["validated"] is True


def test_deepseek_invalid_or_missing_candidate_fails_closed():
    result = {"best_bet": {"market": "over_under", "selection": "Under 3.5"}}
    diagnostic = _diagnostic()

    with pytest.raises(ValueError, match="not an eligible executable candidate"):
        select_validated_candidate(
            result,
            diagnostic,
            chooser=lambda candidates: {"selected_candidate_id": "missing-id"},
        )

    assert result["best_bet"] is None
    assert result["deepseek_best_bet"]["validated"] is False


def test_deepseek_no_bet_fails_closed():
    """DeepSeek menolak semua kandidat → abstain, best_bet lama dibersihkan.

    DIPERKUAT 2026-08-17: dulu test ini mencocokkan PESAN
    "no executable candidate selected". Dua alasan menggantinya dengan kontrak
    TIPE + `.reason`:

      * pesannya keliru untuk kasus ini — kandidatnya ADA, DeepSeek yang
        menolak; "no executable candidate" menggambarkan kasus yang berbeda,
      * mencocokkan teks error itu rapuh, dan `NoBetAbstention.reason` adalah
        kontrak yang memang dibaca pemanggil di `prediction_service`.

    `NoBetAbstention` tetap turunan `ValueError`, jadi ini penguatan, bukan
    pelonggaran.
    """
    result = {"best_bet": {"market": "over_under", "selection": "Under 3.5"}}

    with pytest.raises(NoBetAbstention) as exc:
        select_validated_candidate(
            result,
            _diagnostic(),
            chooser=lambda candidates: {"no_bet": True, "selected_candidate_id": None},
        )

    assert isinstance(exc.value, ValueError)
    assert exc.value.reason == "DEEPSEEK_NO_BET"
    assert result["best_bet"] is None
    assert result["deepseek_best_bet"]["reason"] == "DEEPSEEK_NO_BET"
