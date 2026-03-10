from datetime import datetime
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

    scored_in_last_n = 0
    conceded_in_last_n = 0
    clean_sheets = 0
    failed_to_score = 0

    # Consecutive streaks (dari match paling baru, berhenti begitu streak putus)
    no_score_streak = 0       # consecutive matches tanpa gol (paling baru)
    scoring_streak = 0        # consecutive matches dengan gol (paling baru)
    no_concede_streak = 0     # consecutive clean sheets (paling baru)
    _no_score_broken = False
    _scoring_broken = False
    _no_concede_broken = False

    for match in matches:  # ordered desc (newest first)
        is_home = match.home_team == team_name
        gf = match.home_score if is_home else match.away_score
        ga = match.away_score if is_home else match.home_score

        if gf > 0:
            scored_in_last_n += 1
            if not _no_score_broken:
                scoring_streak += 1
            _no_score_broken = True  # no_score streak sudah putus
        else:
            failed_to_score += 1
            if not _no_score_broken:
                no_score_streak += 1
            _scoring_broken = True

        if ga == 0:
            clean_sheets += 1
            if not _no_concede_broken:
                no_concede_streak += 1
        else:
            conceded_in_last_n += 1
            _no_concede_broken = True

    return {
        "scored_in_last_n": scored_in_last_n,
        "clean_sheets_in_last_n": clean_sheets,
        "failed_to_score": failed_to_score,
        "conceded_in_last_n": conceded_in_last_n,
        "last_n": last_n,
        # Consecutive streaks (baru)
        "no_score_streak": no_score_streak,
        "scoring_streak": scoring_streak,
        "no_concede_streak": no_concede_streak,
    }


def calculate_venue_form(team_name: str, league: str, db: Session, venue: str = "home", last_n: int = 5) -> str:
    """
    Form string khusus venue (home/away) — last_n match terakhir di venue tersebut.
    venue='home': hanya match kandang | venue='away': hanya match tandang.
    """
    if venue == "home":
        venue_filter = Match.home_team == team_name
    else:
        venue_filter = Match.away_team == team_name

    matches = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            venue_filter,
        )
        .order_by(Match.match_date.desc())
        .limit(last_n)
        .all()
    )

    form = []
    for match in matches:
        if match.home_team == team_name:
            result = "W" if match.home_score > match.away_score else "D" if match.home_score == match.away_score else "L"
        else:
            result = "W" if match.away_score > match.home_score else "D" if match.home_score == match.away_score else "L"
        form.append(result)

    return " ".join(reversed(form)) if form else None


def calculate_clean_sheet_pct(team_name: str, league: str, db: Session) -> dict:
    """
    Clean sheet percentage season ini: overall, home, away.
    Return {overall: float|None, home: float|None, away: float|None}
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

    def _pct(matches_subset):
        if not matches_subset:
            return None
        cs = sum(
            1 for m in matches_subset
            if (m.away_score == 0 if m.home_team == team_name else m.home_score == 0)
        )
        return round(cs / len(matches_subset) * 100, 1)

    home_matches = [m for m in finished if m.home_team == team_name]
    away_matches = [m for m in finished if m.away_team == team_name]

    return {
        "overall": _pct(finished),
        "home":    _pct(home_matches),
        "away":    _pct(away_matches),
    }


def get_days_since_last_match(team_name: str, league: str, db: Session) -> dict:
    """
    Days since last finished match (any venue, any competition).
    Lintas kompetisi — menghitung kelelahan real (misal UCL Rabu → PL Sabtu = 3 hari).
    Return {"days": int|None, "competition": str|None}.
    """
    last = (
        db.query(Match)
        .filter(
            Match.status == "finished",
            Match.home_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc())
        .first()
    )
    if not last or not last.match_date:
        return {"days": None, "competition": None}
    days = (datetime.utcnow() - last.match_date).days
    # Tandai jika last match dari kompetisi berbeda
    competition = last.league if last.league != league else None
    return {"days": days, "competition": competition}
