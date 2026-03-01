from sqlalchemy.orm import Session
from backend.models.database import Match


def calculate_form(team_name: str, league: str, db: Session, last_n: int = 5) -> str:
    """
    Hitung form tim dari match history di DB.
    Return string seperti "W W D L W" (oldest → newest).
    """
    matches = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc())
        .limit(last_n)
        .all()
    )

    form = []
    for match in matches:
        if match.home_team == team_name:
            if match.home_score > match.away_score:
                form.append("W")
            elif match.home_score == match.away_score:
                form.append("D")
            else:
                form.append("L")
        else:
            if match.away_score > match.home_score:
                form.append("W")
            elif match.away_score == match.home_score:
                form.append("D")
            else:
                form.append("L")

    # Balik supaya oldest → newest
    return " ".join(reversed(form)) if form else "N/A"


def calculate_record(team_name: str, league: str, db: Session) -> dict:
    """
    Hitung W/D/L keseluruhan, home record, dan away record.
    """
    finished = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
        .all()
    )

    record = {"wins": 0, "draws": 0, "losses": 0}
    home_record = {"wins": 0, "draws": 0, "losses": 0}
    away_record = {"wins": 0, "draws": 0, "losses": 0}

    for match in finished:
        is_home = match.home_team == team_name
        h, a = match.home_score, match.away_score

        if is_home:
            result = "wins" if h > a else "draws" if h == a else "losses"
            home_record[result] += 1
        else:
            result = "wins" if a > h else "draws" if h == a else "losses"
            away_record[result] += 1

        record[result] += 1

    return {
        "overall": record,
        "home": home_record,
        "away": away_record,
    }


def calculate_goal_streaks(team_name: str, league: str, db: Session, last_n: int = 5) -> dict:
    """
    Hitung streak gol tim: berapa match terakhir mencetak gol,
    berapa match terakhir kebobolan.
    """
    matches = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc())
        .limit(last_n)
        .all()
    )

    scored_streak = 0
    conceded_streak = 0
    clean_sheets = 0
    failed_to_score = 0

    for match in matches:
        is_home = match.home_team == team_name
        gf = match.home_score if is_home else match.away_score
        ga = match.away_score if is_home else match.home_score

        if gf > 0:
            scored_streak += 1
        else:
            failed_to_score += 1

        if ga == 0:
            clean_sheets += 1
        else:
            conceded_streak += 1

    return {
        "scored_in_last_n": scored_streak,
        "clean_sheets_in_last_n": clean_sheets,
        "failed_to_score": failed_to_score,
        "conceded_in_last_n": conceded_streak,
        "last_n": last_n,
    }
