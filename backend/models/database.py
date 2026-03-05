from sqlalchemy import (
    create_engine, Column, Integer, String, Float,
    DateTime, Boolean, Text, ForeignKey
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from datetime import datetime

DATABASE_URL = "sqlite:///./football.db"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class Match(Base):
    __tablename__ = "matches"

    id = Column(Integer, primary_key=True, index=True)
    fbref_id = Column(String, unique=True, nullable=True)
    sofascore_id = Column(String, unique=True, nullable=True)
    home_team = Column(String, nullable=False)
    away_team = Column(String, nullable=False)
    home_team_sofascore_id = Column(Integer, nullable=True)
    away_team_sofascore_id = Column(Integer, nullable=True)
    match_date = Column(DateTime, nullable=True)
    league = Column(String, nullable=False)
    league_id = Column(String, nullable=True)
    season = Column(String, nullable=True)
    status = Column(String, default="scheduled")  # scheduled, finished
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    best_bet = Column(Text, nullable=True)   # JSON string dari Ollama: {market, selection, odds, confidence, stat_argument}
    forebet_url  = Column(String, nullable=True)   # URL halaman Forebet untuk match ini
    forebet_data = Column(Text, nullable=True)     # JSON: {prob_home, prob_draw, prob_away, prediction_1x2, predicted_score, avg_goals, prob_over25, prob_btts_yes, home_form, away_form, h2h, ...}

    predictions = relationship("Prediction", back_populates="match")
    statistics = relationship("MatchStatistics", back_populates="match", uselist=False)
    odds = relationship("MatchOdds", back_populates="match")
    lineup = relationship("MatchLineup", back_populates="match", uselist=False)


class TeamStats(Base):
    __tablename__ = "team_stats"

    id = Column(Integer, primary_key=True, index=True)
    team_name = Column(String, nullable=False)
    fbref_team_id = Column(String, nullable=True)
    sofascore_team_id = Column(Integer, nullable=True)
    league = Column(String, nullable=False)
    league_id = Column(String, nullable=True)
    season = Column(String, nullable=True)

    # Basic stats
    matches_played = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    draws = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    goals_for = Column(Integer, default=0)
    goals_against = Column(Integer, default=0)

    # Advanced stats (xG dari FBref)
    xg = Column(Float, nullable=True)
    xga = Column(Float, nullable=True)
    xg_per_match = Column(Float, nullable=True)
    xga_per_match = Column(Float, nullable=True)
    avg_goals_for = Column(Float, nullable=True)
    avg_goals_against = Column(Float, nullable=True)

    # Sofascore stats
    avg_possession = Column(Float, nullable=True)       # % possession rata-rata
    avg_shots = Column(Float, nullable=True)            # shots per match
    avg_shots_on_target = Column(Float, nullable=True)  # shots on target per match
    avg_corners = Column(Float, nullable=True)          # corners per match
    avg_yellow_cards = Column(Float, nullable=True)
    avg_red_cards = Column(Float, nullable=True)

    # Form (last 5 matches, e.g. "W W D L W")
    form = Column(String, nullable=True)

    # Statistik 5 match terakhir (lebih relevan dari season average)
    xg_last5            = Column(Float, nullable=True)
    xga_last5           = Column(Float, nullable=True)
    goals_for_last5     = Column(Float, nullable=True)
    goals_against_last5 = Column(Float, nullable=True)

    # Venue split: rata-rata season di kandang vs tandang (Understat h_a field)
    xg_home_pm          = Column(Float, nullable=True)
    xga_home_pm         = Column(Float, nullable=True)
    gf_home_pm          = Column(Float, nullable=True)
    ga_home_pm          = Column(Float, nullable=True)
    xg_away_pm          = Column(Float, nullable=True)
    xga_away_pm         = Column(Float, nullable=True)
    gf_away_pm          = Column(Float, nullable=True)
    ga_away_pm          = Column(Float, nullable=True)
    # Venue split: rata-rata 5 match terakhir di kandang / tandang
    xg_home_last5       = Column(Float, nullable=True)
    xga_home_last5      = Column(Float, nullable=True)
    xg_away_last5       = Column(Float, nullable=True)
    xga_away_last5      = Column(Float, nullable=True)

    # Variance goals (untuk Negative Binomial — variance > mean berarti overdispersed)
    var_goals_home      = Column(Float, nullable=True)
    var_goals_away      = Column(Float, nullable=True)
    var_goals_overall   = Column(Float, nullable=True)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MatchStatistics(Base):
    """Statistik detail per pertandingan (dari Sofascore)."""
    __tablename__ = "match_statistics"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, unique=True)

    # Possession
    home_possession = Column(Float, nullable=True)
    away_possession = Column(Float, nullable=True)

    # Shots
    home_shots = Column(Integer, nullable=True)
    away_shots = Column(Integer, nullable=True)
    home_shots_on_target = Column(Integer, nullable=True)
    away_shots_on_target = Column(Integer, nullable=True)

    # Corners & cards
    home_corners = Column(Integer, nullable=True)
    away_corners = Column(Integer, nullable=True)
    home_yellow_cards = Column(Integer, nullable=True)
    away_yellow_cards = Column(Integer, nullable=True)
    home_red_cards = Column(Integer, nullable=True)
    away_red_cards = Column(Integer, nullable=True)

    # Passes
    home_passes = Column(Integer, nullable=True)
    away_passes = Column(Integer, nullable=True)
    home_pass_accuracy = Column(Float, nullable=True)
    away_pass_accuracy = Column(Float, nullable=True)

    # Tackles & fouls
    home_tackles = Column(Integer, nullable=True)
    away_tackles = Column(Integer, nullable=True)
    home_fouls = Column(Integer, nullable=True)
    away_fouls = Column(Integer, nullable=True)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    match = relationship("Match", back_populates="statistics")


class HeadToHead(Base):
    __tablename__ = "head_to_head"

    id = Column(Integer, primary_key=True, index=True)
    sofascore_event_id = Column(Integer, nullable=True)
    home_team = Column(String, nullable=False)
    away_team = Column(String, nullable=False)
    match_date = Column(DateTime, nullable=True)
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    competition = Column(String, nullable=True)
    season = Column(String, nullable=True)


class Standing(Base):
    """Posisi tabel liga per tim."""
    __tablename__ = "standings"

    id = Column(Integer, primary_key=True, index=True)
    league = Column(String, nullable=False)
    league_id = Column(String, nullable=True)
    season = Column(String, nullable=True)
    team_name = Column(String, nullable=False)
    sofascore_team_id = Column(Integer, nullable=True)
    position = Column(Integer, nullable=True)
    matches_played = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    draws = Column(Integer, default=0)
    losses = Column(Integer, default=0)
    goals_for = Column(Integer, default=0)
    goals_against = Column(Integer, default=0)
    goal_difference = Column(Integer, default=0)
    points = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Prediction(Base):
    __tablename__ = "predictions"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False)

    # Prediction types: 1x2, asian_handicap, over_under, btts, eu_handicap
    prediction_type = Column(String, nullable=False)
    prediction_value = Column(String, nullable=False)
    confidence = Column(Float, nullable=True)  # 0.0 - 1.0
    reasoning = Column(Text, nullable=True)
    ollama_model = Column(String, nullable=True)

    # Value bet detection vs market odds
    is_value_bet = Column(Boolean, nullable=True, default=False)
    value_bet_edge = Column(Float, nullable=True)   # selisih confidence vs implied prob
    market_implied_prob = Column(Float, nullable=True)  # implied prob dari bookmaker

    created_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("Match", back_populates="predictions")
    accuracy = relationship("AccuracyLog", back_populates="prediction", uselist=False)


class MatchOdds(Base):
    """Odds pre-match dari bookmaker (The Odds API + API-Football)."""
    __tablename__ = "match_odds"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False)
    source = Column(String, nullable=False)      # "the_odds_api" | "api_football"
    bookmaker = Column(String, nullable=False)    # "Bet365", "Pinnacle", dll
    market = Column(String, nullable=False)       # "h2h" | "spreads" | "totals"
    home_odds = Column(Float, nullable=True)
    draw_odds = Column(Float, nullable=True)
    away_odds = Column(Float, nullable=True)
    handicap_line = Column(Float, nullable=True)
    over_under_line = Column(Float, nullable=True)
    fetched_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("Match", back_populates="odds")


class MatchLineup(Base):
    """Lineup, formasi, dan pemain absen dari Sofascore."""
    __tablename__ = "match_lineups"

    id = Column(Integer, primary_key=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, unique=True)
    sofascore_event_id = Column(Integer, nullable=True)

    home_formation = Column(String, nullable=True)
    away_formation = Column(String, nullable=True)
    home_starting  = Column(Text, nullable=True)   # JSON: [{name, position, number, rating?}]
    away_starting  = Column(Text, nullable=True)
    home_missing   = Column(Text, nullable=True)   # JSON: [{name, type, reason}]
    away_missing   = Column(Text, nullable=True)
    home_manager   = Column(String, nullable=True)
    away_manager   = Column(String, nullable=True)

    scraped_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("Match", back_populates="lineup")


class AccuracyLog(Base):
    __tablename__ = "accuracy_log"

    id = Column(Integer, primary_key=True, index=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id"), nullable=False)
    was_correct = Column(Boolean, nullable=True)
    checked_at = Column(DateTime, nullable=True)

    prediction = relationship("Prediction", back_populates="accuracy")


def init_db():
    Base.metadata.create_all(bind=engine)
    # Tambah kolom baru ke tabel yang sudah ada (ALTER TABLE SQLite)
    with engine.connect() as conn:
        for table, col, typedef in [
            ("predictions",  "is_value_bet",          "BOOLEAN"),
            ("predictions",  "value_bet_edge",         "REAL"),
            ("predictions",  "market_implied_prob",    "REAL"),
            ("matches",      "best_bet",               "TEXT"),
            ("matches",      "forebet_url",            "TEXT"),
            ("matches",      "forebet_data",           "TEXT"),
            ("team_stats",   "xg_last5",               "REAL"),
            ("team_stats",   "xga_last5",              "REAL"),
            ("team_stats",   "goals_for_last5",        "REAL"),
            ("team_stats",   "goals_against_last5",    "REAL"),
            ("team_stats",   "xg_home_pm",             "REAL"),
            ("team_stats",   "xga_home_pm",            "REAL"),
            ("team_stats",   "gf_home_pm",             "REAL"),
            ("team_stats",   "ga_home_pm",             "REAL"),
            ("team_stats",   "xg_away_pm",             "REAL"),
            ("team_stats",   "xga_away_pm",            "REAL"),
            ("team_stats",   "gf_away_pm",             "REAL"),
            ("team_stats",   "ga_away_pm",             "REAL"),
            ("team_stats",   "xg_home_last5",          "REAL"),
            ("team_stats",   "xga_home_last5",         "REAL"),
            ("team_stats",   "xg_away_last5",          "REAL"),
            ("team_stats",   "xga_away_last5",         "REAL"),
            ("team_stats",   "var_goals_home",         "REAL"),
            ("team_stats",   "var_goals_away",         "REAL"),
            ("team_stats",   "var_goals_overall",      "REAL"),
        ]:
            try:
                conn.execute(
                    __import__("sqlalchemy").text(
                        f"ALTER TABLE {table} ADD COLUMN {col} {typedef}"
                    )
                )
                conn.commit()
            except Exception:
                pass  # kolom sudah ada
