import math
from datetime import datetime
from sqlalchemy.orm import Session
from backend.models.database import Match, Prediction
from backend.scraper.espn import season_date_bounds


def _apply_pit_season_scope(query, *, season: str | None = None,
                            cutoff_at: datetime | None = None):
    """Constrain match-history helpers to a season and strict pre-match cutoff."""
    if season:
        try:
            start, end = season_date_bounds(season)
        except (TypeError, ValueError):
            start = end = None
        if start is not None:
            query = query.filter(Match.match_date >= start, Match.match_date <= end)
    if cutoff_at is not None:
        query = query.filter(Match.match_date < cutoff_at)
    return query


def calculate_form(team_name: str, league: str, db: Session, last_n: int = 5,
                   *, season: str | None = None,
                   cutoff_at: datetime | None = None) -> str:
    """
    Hitung form tim dari match history di DB.
    Return string seperti "W W D L W" (oldest → newest).
    """
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(last_n).all()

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


def calculate_form_detail(team_name: str, league: str, db: Session, last_n: int = 5,
                          *, season: str | None = None,
                          cutoff_at: datetime | None = None) -> list[dict]:
    """Form per-laga (oldest → newest) — versi kaya dari `calculate_form`.

    `calculate_form` MENGAMBIL baris match lengkap lalu membuang semuanya kecuali
    satu huruf W/D/L. Yang hilang: kualitas lawan, margin, venue, dan jarak waktu.
    Bagi LLM itu perbedaan antara "L L L L D" dan "kalah 0-3 di kandang lawan juru
    kunci" — informasi yang SUDAH diambil dari DB, cuma dibuang sebelum sampai.

    Kontrak PIT sama persis `calculate_form`: `season` + `cutoff_at` diteruskan ke
    `_apply_pit_season_scope` yang sama. Tidak ada jalur baca kedua — kalau ada, ia
    akan bocor terpisah (kelas bug yang berulang: `get_team_btts_rate` dan
    `get_team_ah_form` dua-duanya pernah bocor karena tak punya cutoff).

    xG per-laga disertakan HANYA bila ada (`MatchStatistics.home_xg > 0`, doktrin
    zero-sentinel). Terukur di jendela form nyata: **7,7%** (14/181 laga) — jarang,
    tapi itu satu-satunya bagian yang ORTOGONAL terhadap `dc_ratings` yang fit-nya
    goals-only, sehingga "menang 1-0 padahal kalah xG 0.4-2.1" adalah informasi yang
    tak dimiliki sisi statistik sama sekali.
    """
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(last_n).all()
    if not matches:
        return []

    # xG di-batch dalam SATU query — N+1 di jalur prediksi yang dipanggil per-tim
    # per-match akan terasa (dan `MatchStatistics` bisa punya >1 baris per match).
    from backend.models.database import MatchStatistics
    xg_by_match: dict[int, tuple[float, float]] = {}
    for st in db.query(MatchStatistics).filter(
        MatchStatistics.match_id.in_([m.id for m in matches])
    ).all():
        if (st.home_xg or 0) > 0 or (st.away_xg or 0) > 0:
            xg_by_match.setdefault(st.match_id, (st.home_xg, st.away_xg))

    out: list[dict] = []
    for m in matches:
        is_home = m.home_team == team_name
        gf, ga = (m.home_score, m.away_score) if is_home else (m.away_score, m.home_score)
        xg = xg_by_match.get(m.id)
        xg_f, xg_a = (None, None)
        if xg:
            xg_f, xg_a = (xg[0], xg[1]) if is_home else (xg[1], xg[0])
        out.append({
            "date": m.match_date,
            "opponent": m.away_team if is_home else m.home_team,
            "venue": "H" if is_home else "A",
            "gf": gf, "ga": ga,
            "result": "W" if gf > ga else ("D" if gf == ga else "L"),
            "xg_for": round(float(xg_f), 2) if xg_f else None,
            "xg_against": round(float(xg_a), 2) if xg_a else None,
        })
    out.reverse()   # oldest → newest, konsisten dgn `calculate_form`
    return out


# ── L5 adjusted form (recency + competition weighted) — CONFIDENCE/REPORT ONLY ──
# Bukan untuk lambda. Friendly bobot rendah, qualifier sedang, tournament/league tinggi.
# Opponent-strength: best-effort; bila tak ada sumber → fallback raw + label (leak-safe:
# semua dari match finished < sekarang).
def _competition_weight(league: str | None) -> float:
    lg = (league or "").lower()
    if "friendl" in lg:
        return 0.35
    if "nations league" in lg:
        return 0.75
    if "qualif" in lg:
        return 0.80
    return 1.0   # tournament (WC/EURO/Copa/...) + liga domestik


def calculate_l5_adjusted(team_name: str, league: str, db: Session,
                          last_n: int = 5, cross_competition: bool = False,
                          *, season: str | None = None,
                          cutoff_at: datetime | None = None) -> dict:
    """L5 form ter-adjust → confidence/report (BUKAN lambda).

    cross_competition=True (NT): tarik N terakhir lintas kompetisi NT (friendly+qualifier+
    tournament campur) lalu bobot per-kompetisi. False: filter ke `league` (domestik).
    """
    q = db.query(Match).filter(
        Match.status == "finished",
        Match.home_score.isnot(None), Match.away_score.isnot(None),
        (Match.home_team == team_name) | (Match.away_team == team_name),
    )
    if not cross_competition:
        q = q.filter(Match.league == league)
    matches = _apply_pit_season_scope(q, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(last_n).all()
    if not matches:
        return {"n": 0, "wdl": "N/A", "raw_l5_points": 0, "recency_weighted_l5_points": 0.0,
                "competition_weighted_l5_points": 0.0, "adjusted_l5_points": 0.0,
                "form_adjustment_source": "no_data", "opponent_adjusted": False}

    w = d = l = 0
    raw_pts = 0
    rec_num = rec_den = 0.0       # recency-weighted (newest=index0)
    comp_num = comp_den = 0.0     # recency × competition
    for i, m in enumerate(matches):   # i=0 newest
        gf, ga = (m.home_score, m.away_score) if m.home_team == team_name else (m.away_score, m.home_score)
        pts = 3 if gf > ga else (1 if gf == ga else 0)
        if pts == 3: w += 1
        elif pts == 1: d += 1
        else: l += 1
        raw_pts += pts
        rw = math.exp(-0.15 * i)            # recency decay
        cw = _competition_weight(m.league)
        rec_num += pts * rw; rec_den += 3 * rw
        comp_num += pts * rw * cw; comp_den += 3 * rw * cw
    n = len(matches)
    recency_pts = round(rec_num / rec_den * (3 * n), 2) if rec_den else 0.0   # skala ke poin (max 3n)
    comp_pts = round(comp_num / comp_den * (3 * n), 2) if comp_den else 0.0
    return {
        "n": n, "wdl": f"{w}W-{d}D-{l}L",
        "raw_l5_points": raw_pts,
        "recency_weighted_l5_points": recency_pts,
        "competition_weighted_l5_points": comp_pts,
        "adjusted_l5_points": comp_pts,                       # dipakai disagreement flag
        "ppg_adjusted": round(comp_pts / n, 2) if n else None,
        # opponent-strength: belum ada sumber per-match reliabel (Standing tak cover NT) →
        # fallback ke recency+competition, di-label jujur.
        "form_adjustment_source": "recency+competition" if not cross_competition else "recency+competition(NT)",
        "opponent_adjusted": False,
    }


def calculate_record(team_name: str, league: str, db: Session, *,
                     season: str | None = None,
                     cutoff_at: datetime | None = None) -> dict:
    """
    Hitung W/D/L keseluruhan, home record, dan away record.
    """
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
    )
    finished = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).all()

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


def calculate_goal_streaks(team_name: str, league: str, db: Session, last_n: int = 5,
                           *, season: str | None = None,
                           cutoff_at: datetime | None = None) -> dict:
    """
    Hitung streak gol tim: berapa match terakhir mencetak gol,
    berapa match terakhir kebobolan.
    """
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(last_n).all()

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


def calculate_venue_form(team_name: str, league: str, db: Session, venue: str = "home", last_n: int = 5,
                         *, season: str | None = None,
                         cutoff_at: datetime | None = None) -> str:
    """
    Form string khusus venue (home/away) — last_n match terakhir di venue tersebut.
    venue='home': hanya match kandang | venue='away': hanya match tandang.
    """
    if venue == "home":
        venue_filter = Match.home_team == team_name
    else:
        venue_filter = Match.away_team == team_name

    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            venue_filter,
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(last_n).all()

    form = []
    for match in matches:
        if match.home_team == team_name:
            result = "W" if match.home_score > match.away_score else "D" if match.home_score == match.away_score else "L"
        else:
            result = "W" if match.away_score > match.home_score else "D" if match.home_score == match.away_score else "L"
        form.append(result)

    return " ".join(reversed(form)) if form else None


def calculate_clean_sheet_pct(team_name: str, league: str, db: Session, *,
                              season: str | None = None,
                              cutoff_at: datetime | None = None) -> dict:
    """
    Clean sheet percentage season ini: overall, home, away.
    Return {overall: float|None, home: float|None, away: float|None}
    """
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
    )
    finished = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).all()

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


def _compute_ah_cover(gf: int, ga: int, line: float) -> bool | None:
    """
    Hitung apakah tim cover AH dari perspektif tim itu sendiri.
    gf/ga = goals for/against.
    line = handicap dari perspektif tim ini (negatif = tim ini kasih voor).
    Return True (cover), False (tidak cover), None (push / half result).
    """
    frac = abs(abs(line) % 1)
    is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01

    def adj(l):
        return gf + l - ga

    if is_quarter:
        low, high = line - 0.25, line + 0.25
        ad_low, ad_high = adj(low), adj(high)
        is_whole_low  = abs(low  - round(low))  < 1e-9
        is_whole_high = abs(high - round(high)) < 1e-9
        push_low  = is_whole_low  and abs(ad_low)  < 1e-9
        push_high = is_whole_high and abs(ad_high) < 1e-9
        win_low   = ad_low  > 1e-9
        win_high  = ad_high > 1e-9
        if win_low and win_high:
            return True
        if not win_low and not push_low and not win_high and not push_high:
            return False
        return None  # half win / half lose
    else:
        ad = adj(line)
        if abs(ad) < 1e-9:
            return None  # push
        return ad > 0


def get_team_ah_form(
    team_name: str,
    league: str,
    db: Session,
    venue: str = "home",
    n: int = 6,
    *,
    season: str | None = None,
    cutoff_at: datetime | None = None,
) -> list[dict]:
    """
    Ambil n pertandingan terakhir tim di venue tersebut beserta AH cover result
    berdasarkan prediksi kita (proxy untuk bookmaker line).

    venue: "home" | "away"
    Return: list[dict] ordered newest first, setiap dict:
      {opponent, date, gf, ga, goal_diff, ah_line, ah_covered: True/False/None}
    Hanya match yang punya prediksi AH yang dimasukkan.
    """
    venue_filter = Match.home_team == team_name if venue == "home" else Match.away_team == team_name

    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            venue_filter,
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).order_by(
        Match.match_date.desc()).limit(n * 3).all()  # fetch extra: not all have AH predictions

    results = []
    for match in matches:
        if len(results) >= n:
            break

        pred = (
            db.query(Prediction)
            .filter(
                Prediction.match_id == match.id,
                Prediction.prediction_type == "asian_handicap",
            )
            .first()
        )
        if not pred:
            continue

        parts = pred.prediction_value.split()
        if len(parts) != 2:
            continue
        pred_side, pred_line_str = parts[0], parts[1]
        try:
            pred_line = float(pred_line_str)
        except ValueError:
            continue

        # Derive AH line dari perspektif tim yang sedang kita track
        # "Home X" → home_line=X, away_line=-X
        # "Away Y" → home_line=-Y, away_line=Y
        if pred_side == "Home":
            home_line = pred_line
        else:
            home_line = -pred_line

        team_line = home_line if venue == "home" else -home_line

        gf = match.home_score if venue == "home" else match.away_score
        ga = match.away_score if venue == "home" else match.home_score
        opponent = match.away_team if venue == "home" else match.home_team

        results.append({
            "opponent": opponent,
            "date": match.match_date.strftime("%d/%m/%y") if match.match_date else "?",
            "gf": gf,
            "ga": ga,
            "goal_diff": gf - ga,
            "ah_line": team_line,
            "ah_covered": _compute_ah_cover(gf, ga, team_line),
        })

    return results


def get_days_since_last_match(team_name: str, league: str, db: Session,
                               target_date: datetime | None = None) -> dict:
    """
    Days since last finished match BEFORE target_date (any venue, any competition).
    Lintas kompetisi — menghitung kelelahan real (misal UCL Rabu → PL Sabtu = 3 hari).

    target_date: upcoming match date (untuk prediction) atau None → pakai utcnow (legacy).
                 Backtest mode MUST pass target_date supaya gak leak future matches.
    Return {"days": int|None, "competition": str|None}.
    """
    ref_time = target_date or datetime.utcnow()
    last = (
        db.query(Match)
        .filter(
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.match_date < ref_time,  # strictly before — no leakage
            (Match.home_team == team_name) | (Match.away_team == team_name),
        )
        .order_by(Match.match_date.desc())
        .first()
    )
    if not last or not last.match_date:
        return {"days": None, "competition": None}
    days = (ref_time - last.match_date).days
    # Tandai jika last match dari kompetisi berbeda
    competition = last.league if last.league != league else None
    return {"days": days, "competition": competition}


def get_team_btts_rate(team_name: str, league: str, db: Session, venue: str = "home", *,
                       season: str | None = None,
                       cutoff_at: datetime | None = None) -> float | None:
    """
    BTTS rate for a team at a specific venue (home/away).
    Returns rate (0.0-1.0) or None if < 5 venue matches.
    """
    venue_filter = Match.home_team == team_name if venue == "home" else Match.away_team == team_name
    query = (
        db.query(Match)
        .filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
            venue_filter,
        )
    )
    matches = _apply_pit_season_scope(query, season=season, cutoff_at=cutoff_at).all()
    if len(matches) < 5:
        return None
    btts_count = sum(1 for m in matches if m.home_score > 0 and m.away_score > 0)
    return btts_count / len(matches)
