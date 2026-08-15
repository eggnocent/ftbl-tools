from datetime import datetime, timezone

from backend.scraper import oneXbet_odds


def test_danish_superliga_alias_resolves_provider_variant(monkeypatch):
    calls = []

    def fake_get(path, params):
        calls.append(params["text"])
        return {
            "Value": [
                {
                    "I": 123456,
                    "SN": "Football",
                    "O1": "FC Copenhagen",
                    "O2": "Viborg",
                    "S": datetime(2026, 8, 15, 16, 0, tzinfo=timezone.utc).timestamp(),
                }
            ]
        }

    monkeypatch.setattr(oneXbet_odds, "_get", fake_get)
    gid, swapped = oneXbet_odds.resolve_game_id(
        "F.C. København",
        "Viborg FF",
        datetime(2026, 8, 15, 18, 0),
        "Danish Superliga",
    )

    assert gid == 123456
    assert swapped is False
    assert calls


def test_danish_resolver_rejects_wrong_date_even_with_matching_names(monkeypatch):
    def fake_get(path, params):
        return {
            "Value": [
                {
                    "I": 123456,
                    "SN": "Football",
                    "O1": "FC Copenhagen",
                    "O2": "Viborg",
                    "S": datetime(2026, 8, 25, 16, 0, tzinfo=timezone.utc).timestamp(),
                }
            ]
        }

    monkeypatch.setattr(oneXbet_odds, "_get", fake_get)
    gid, swapped = oneXbet_odds.resolve_game_id(
        "F.C. København",
        "Viborg FF",
        datetime(2026, 8, 15, 18, 0, tzinfo=timezone.utc),
        "Danish Superliga",
    )

    assert gid is None
    assert swapped is False

