from __future__ import annotations

from backend.services.whoscored_match_context_service import (
    extract_previous_meetings_from_dom,
    extract_team_fixtures_from_dom,
)


def sample_dom_html() -> str:
    previous = "\n".join(
        f"""
        <div class="divtable-row" data-id="{1000 + idx}">
          <div class="date-long"><div>{date}</div></div>
          <a class="tournament-link" title="{comp_full}">{comp}</a>
          <div class="stacked-teams-display">
            <a class="team-link" title="{home}">{home}</a>
            <a class="team-link" title="{away}">{away}</a>
          </div>
          <span class="home-score">{hs}</span>
          <span class="away-score">{as_}</span>
        </div>
        """
        for idx, (date, comp, comp_full, home, away, hs, as_) in enumerate(
            [
                ("13-06-2021", "UEC", "UEFA European Championship", "England", "Croatia", 1, 0),
                ("18-11-2018", "UNL", "UEFA Nations League", "England", "Croatia", 2, 1),
                ("12-10-2018", "UNL", "UEFA Nations League", "Croatia", "England", 0, 0),
                ("11-07-2018", "WOC", "FIFA World Cup", "Croatia", "England", 2, 1),
                ("09-09-2009", "WQE", "World Cup Qualification UEFA", "England", "Croatia", 5, 1),
                ("10-09-2008", "WQE", "World Cup Qualification UEFA", "Croatia", "England", 1, 4),
            ]
        )
    )
    home_rows = "\n".join(
        fixture_row("England", opponent, score, result, date=f"{13 + idx:02d}-11-25")
        for idx, (opponent, score, result) in enumerate(
            [
                ("Serbia", "2 : 0", "w"),
                ("Albania", "2 : 1", "w"),
                ("Slovenia", "0 : 0", "d"),
                ("France", "1 : 2", "l"),
                ("Latvia", "3 : 0", "w"),
                ("USA", "1 : 1", "d"),
                ("Czechia", "4 : 2", "w"),
            ]
        )
    )
    away_rows = "\n".join(
        fixture_row(home, "Croatia", score, result, date=f"{14 + idx:02d}-11-25")
        for idx, (home, score, result) in enumerate(
            [
                ("F. Islands", "1 : 3", "w"),
                ("Montenegro", "2 : 3", "w"),
                ("Czech Republic", "1 : 1", "d"),
                ("Spain", "1 : 0", "l"),
                ("Gibraltar", "0 : 4", "w"),
                ("Turkey", "2 : 2", "d"),
                ("USA", "1 : 2", "w"),
            ]
        )
    )
    return f"""
    <html>
      <body>
        <div id="previous-meetings-grid">{previous}</div>
        <div id="team-fixtures-content-home-matches"><table><tbody>{home_rows}</tbody></table></div>
        <div id="team-fixtures-content-away-matches"><table><tbody>{away_rows}</tbody></table></div>
      </body>
    </html>
    """


def fixture_row(home: str, away: str, score: str, result: str, *, date: str) -> str:
    return f"""
    <tr>
      <td>
        <ul>
          <li class="tournament"><a class="tournament-link" title="World Cup Qualification UEFA">WCQ</a></li>
          <li class="team home"><a class="team-link" title="{home}">{home}</a></li>
        </ul>
      </td>
      <td class="result"><a>{score}</a></td>
      <td>
        <ul>
          <li class="date">{date}</li>
          <li class="team away"><a class="team-link" title="{away}">{away}</a></li>
        </ul>
      </td>
      <td class="form"><a class="box {result}">{result.upper()}</a></td>
    </tr>
    """


def test_parse_previous_meetings_grid_rows():
    rows = extract_previous_meetings_from_dom(sample_dom_html())

    assert len(rows) == 6
    assert rows[0]["date"] == "13-06-2021"
    assert rows[0]["competition"] == "UEC"
    assert rows[0]["home_team"] == "England"
    assert rows[0]["away_team"] == "Croatia"
    assert rows[0]["score"] == "1:0"
    assert rows[0]["home_score"] == 1
    assert rows[0]["away_score"] == 0


def test_parse_home_away_fixtures_selectors_do_not_mix():
    fixtures = extract_team_fixtures_from_dom(sample_dom_html())

    assert len(fixtures["home"]) == 7
    assert len(fixtures["away"]) == 7
    assert {row["home_team"] for row in fixtures["home"]} == {"England"}
    assert {row["away_team"] for row in fixtures["away"]} == {"Croatia"}
    assert fixtures["away"][1]["home_team"] == "Montenegro"
    assert fixtures["away"][1]["away_score"] == 3
    assert fixtures["away"][1]["result"] == "W"
