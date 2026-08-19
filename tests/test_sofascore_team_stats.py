from __future__ import annotations

from backend.scraper import sofascore_team_stats as scraper


class _Session:
    pass


def test_scraper_uses_latest_started_season_and_reads_expected_goals(monkeypatch) -> None:
    season_calls: list[int] = []

    def fake_api_get(_session, path: str):
        if path == "/unique-tournament/45/seasons":
            return {
                "seasons": [
                    {"id": 97043, "name": "Bundesliga 26/27"},
                    {"id": 77382, "name": "Bundesliga 25/26"},
                ]
            }
        if path == "/unique-tournament/45/season/97043/events/last/0":
            return {"events": [{"id": 1}, {"id": 2}, {"id": 3}]}
        if path == "/unique-tournament/45/season/77382/events/last/0":
            return {"events": [{"id": i} for i in range(30)]}
        if path == "/unique-tournament/45/season/97043/teams":
            return {"teams": [{"id": 2046, "name": "Red Bull Salzburg"}]}
        if path == "/unique-tournament/45/season/77382/teams":
            raise AssertionError("mature previous season must not be selected")
        if path == "/team/2046/unique-tournament/45/season/97043/statistics/overall":
            season_calls.append(97043)
            return {
                "statistics": {
                        "matches": 1,
                        "expectedGoals": 4.2282,
                        "expectedGoalsAgainst": 0.7034,
                        "goalsScored": 1,
                    "goalsConceded": 0,
                }
            }
        raise AssertionError(f"unexpected Sofascore path: {path}")

    def fake_api_get_detailed(_session, path: str, retries: int = 2):
        """Seam BARU untuk stats per-tim (2026-08-18).

        Sejak coverage memisahkan "tim memang tak punya statistik" (HTTP 404)
        dari "data hilang", panggilan statistik per-tim lewat `api_get_detailed`.
        Fake-nya sengaja MENDELEGASIKAN ke `fake_api_get` yang sama supaya tak
        ada dua definisi respons yang bisa saling menyimpang.
        """
        payload = fake_api_get(_session, path)
        return payload, (scraper.OUTCOME_ABSENT if payload is None else "ok")

    monkeypatch.setattr(scraper, "api_get", fake_api_get)
    monkeypatch.setattr(scraper, "api_get_detailed", fake_api_get_detailed)

    rows = scraper.scrape_league_team_stats(
        "Austrian Bundesliga",
        session=_Session(),
    )

    assert season_calls == [97043]
    assert rows[0]["season_name"] == "Bundesliga 26/27"
    assert rows[0]["sc_xg_per_match"] == 4.23
    assert rows[0]["sc_xga_per_match"] == 0.7
