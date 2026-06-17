from __future__ import annotations

from backend.tools.probe_whoscored_match_context_page import (
    build_probe_result,
    fetch_url_normal,
    parse_whoscored_match_context_from_html,
)


def sample_html() -> str:
    meetings = "\n".join(
        f"""
        <tr>
          <td>{code}</td><td>{date}</td><td>{home}</td><td>{score}</td><td>{away}</td>
        </tr>
        """
        for code, date, home, score, away in [
            ("UEC", "13-06-2021", "England", "1:0", "Croatia"),
            ("UNL", "18-11-2018", "England", "2:1", "Croatia"),
            ("UNL", "12-10-2018", "Croatia", "0:0", "England"),
            ("WOC", "11-07-2018", "Croatia", "2:1", "England"),
            ("WQE", "09-09-2009", "England", "5:1", "Croatia"),
            ("WQE", "10-09-2008", "Croatia", "1:4", "England"),
        ]
    )
    home_fixtures = "\n".join(
        f"<tr><td>WCQ</td><td>13-11-25</td><td>England</td><td>{score}</td><td>{opp}</td></tr>"
        for score, opp in [("2:0", "Serbia"), ("2:1", "Albania"), ("0:0", "Slovenia"), ("1:2", "France"), ("3:0", "Latvia")]
    )
    away_fixtures = "\n".join(
        f"<tr><td>WCQ</td><td>14-11-25</td><td>Croatia</td><td>{score}</td><td>{opp}</td></tr>"
        for score, opp in [("3:1", "F. Islands"), ("2:0", "Montenegro"), ("1:1", "Czech Republic"), ("0:1", "Spain"), ("4:0", "Gibraltar")]
    )
    return f"""
    <html>
      <body>
        <div class="match-header" data-home-team="England" data-away-team="Croatia">
          <span class="competition">International FIFA World Cup 2026</span>
          <span>Wed, 17-Jun-26</span>
          <span>21:00</span>
        </div>
        <section id="h2h">
          <h2>Previous Meetings (Last 6 matches)</h2>
          <table><tbody>{meetings}</tbody></table>
        </section>
        <section id="fixtures">
          <h2>Fixtures</h2>
          <div data-side="home"><h3>England Fixtures</h3><table>{home_fixtures}</table></div>
          <div data-side="away"><h3>Croatia Fixtures</h3><table>{away_fixtures}</table></div>
        </section>
      </body>
    </html>
    """


def test_parse_header_from_dom_and_url_match_id():
    parsed = parse_whoscored_match_context_from_html(
        sample_html(),
        "https://www.whoscored.com/matches/1953900/show/international-fifa-world-cup-2026-england-croatia",
    )
    header = parsed["match_header"]

    assert header["whoscored_match_id"] == "1953900"
    assert header["home_team_name"] == "England"
    assert header["away_team_name"] == "Croatia"
    assert header["kickoff_time"] == "21:00"


def test_parse_previous_meetings_six_rows_and_score():
    parsed = parse_whoscored_match_context_from_html(sample_html())
    rows = parsed["previous_meetings"]

    assert len(rows) == 6
    assert rows[0]["home_team_name"] == "England"
    assert rows[0]["home_score"] == 1
    assert rows[0]["away_score"] == 0
    assert rows[0]["raw_score"] == "1:0"


def test_parse_fixtures_home_away_not_mixed_and_result_computed():
    parsed = parse_whoscored_match_context_from_html(sample_html())
    fixtures = parsed["fixtures"]

    assert len(fixtures["home"]) == 5
    assert len(fixtures["away"]) == 5
    assert {row["team_name"] for row in fixtures["home"]} == {"England"}
    assert {row["team_name"] for row in fixtures["away"]} == {"Croatia"}
    assert fixtures["home"][0]["result"] == "W"
    assert fixtures["home"][2]["result"] == "D"
    assert fixtures["home"][3]["result"] == "L"


def test_missing_venue_returns_neutral_unknown():
    parsed = parse_whoscored_match_context_from_html(sample_html())
    venue = parsed["venue_context"]

    assert venue["venue_name"] is None
    assert venue["venue_country"] is None
    assert venue["is_neutral"] is None
    assert venue["neutral_reason"] == "NOT_PRESENT_IN_PARSED_DOM"


def test_probe_result_pass_criteria():
    fetch = {"status": "SUCCESS", "mode": "html_file", "http_status": None, "url": "sample", "html": sample_html()}
    result = build_probe_result(fetch)

    assert result["parse"]["status"] == "PASS"
    assert result["parse"]["counts"] == {"previous_meetings": 6, "home_fixtures": 5, "away_fixtures": 5}


def test_fetch_403_returns_structured_failure(monkeypatch):
    class Response:
        status_code = 403
        text = "forbidden"

    monkeypatch.setattr("backend.tools.probe_whoscored_match_context_page.requests.get", lambda *a, **k: Response())

    fetch = fetch_url_normal("https://www.whoscored.com/matches/1953900/show/x")
    result = build_probe_result(fetch)

    assert fetch["status"] == "FAILED"
    assert fetch["http_status"] == 403
    assert fetch["reason"] == "WHOSCORED_PROVIDER_FORBIDDEN"
    assert result["parse"]["status"] == "SKIPPED_NO_HTML"
