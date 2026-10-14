from sqlalchemy import (
    create_engine, Column, Integer, String, Float,
    Date, DateTime, Boolean, Text, ForeignKey, UniqueConstraint, Numeric, JSON, Index,
    CheckConstraint, text
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from datetime import datetime
import logging
import re

logger = logging.getLogger(__name__)

DATABASE_URL = "sqlite:///./football.db"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
)

# Enable WAL mode untuk concurrent writes
from sqlalchemy import event as _sa_event

@_sa_event.listens_for(engine, "connect")
def _set_wal_mode(dbapi_conn, connection_record):
    dbapi_conn.execute("PRAGMA foreign_keys=ON")
    dbapi_conn.execute("PRAGMA journal_mode=WAL")
    dbapi_conn.execute("PRAGMA synchronous=NORMAL")
    dbapi_conn.execute("PRAGMA busy_timeout=30000")
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class AdditiveMigrationError(RuntimeError):
    """An additive schema migration failed for a reason other than existence."""


_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def ensure_additive_column(conn, table: str, column: str, typedef: str) -> str:
    """Add one SQLite column with explicit ALREADY_EXISTS vs failure semantics.

    The callers supply static migration definitions, but identifiers are still
    validated to keep this narrow helper from becoming a generic SQL surface.
    Unexpected failures are rolled back, logged, and propagated; silently
    treating them as successful made partial existing-DB upgrades invisible.
    """
    if not _SQL_IDENTIFIER.fullmatch(table) or not _SQL_IDENTIFIER.fullmatch(column):
        raise AdditiveMigrationError(f"MIGRATION_FAILED: invalid identifier {table}.{column}")
    try:
        existing = {str(row[1]) for row in conn.execute(text(f"PRAGMA table_info({table})"))}
    except Exception as exc:
        raise AdditiveMigrationError(f"MIGRATION_FAILED: cannot inspect {table}.{column}") from exc
    if column in existing:
        return "ALREADY_EXISTS"
    try:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {typedef}"))
        conn.commit()
        return "ADDED"
    except Exception as exc:
        conn.rollback()
        logger.exception("MIGRATION_FAILED adding %s.%s", table, column)
        raise AdditiveMigrationError(f"MIGRATION_FAILED: {table}.{column}") from exc


def ensure_production_canary_observation_schema(conn) -> str:
    """Upgrade the canary ledger from assignment snapshots to run observations."""
    changes = [
        ensure_additive_column(conn, "llm_production_canary_snapshots", "observation_id", "TEXT"),
        ensure_additive_column(conn, "llm_production_canary_snapshots", "assignment_id", "TEXT"),
    ]
    try:
        conn.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_llm_production_canary_observation_id
            ON llm_production_canary_snapshots (observation_id)
            WHERE observation_id IS NOT NULL
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_llm_production_canary_assignment_id
            ON llm_production_canary_snapshots (assignment_id)
        """))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.exception("MIGRATION_FAILED creating production-canary observation indexes")
        raise AdditiveMigrationError("MIGRATION_FAILED: production canary observation indexes") from exc
    return "MIGRATED" if "ADDED" in changes else "ALREADY_CURRENT"


def ensure_canonical_redirect_schema(conn) -> str:
    """Add the auditable merge target used to interpret historical identity."""
    change = ensure_additive_column(
        conn,
        "teams_canonical",
        "merged_into_canonical_id",
        "INTEGER REFERENCES teams_canonical(id)",
    )
    try:
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_teams_canonical_merged_into
            ON teams_canonical (merged_into_canonical_id)
        """))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.exception("MIGRATION_FAILED creating canonical redirect index")
        raise AdditiveMigrationError(
            "MIGRATION_FAILED: canonical redirect index"
        ) from exc
    return "MIGRATED" if change == "ADDED" else "ALREADY_CURRENT"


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
    home_team_espn_id = Column(String, nullable=True)
    away_team_espn_id = Column(String, nullable=True)
    home_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    away_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    mapping_status = Column(String, nullable=True)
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
    # Kandidat selector yang ditahan oleh hard readiness gate. Tidak pernah boleh
    # diperlakukan UI sebagai rekomendasi aktif; disimpan agar alasan suppression
    # dapat diaudit tanpa menghapus bukti keputusan selector.
    best_bet_suppressed = Column(Text, nullable=True)
    ai_analysis = Column(Text, nullable=True)  # JSON cache analisis AI naratif (ai_analysis_service): {analysis, suggestion, signature, ...}
    forebet_url  = Column(String, nullable=True)   # URL halaman Forebet untuk match ini
    forebet_data = Column(Text, nullable=True)     # JSON: {prob_home, prob_draw, prob_away, prediction_1x2, predicted_score, avg_goals, prob_over25, prob_btts_yes, home_form, away_form, h2h, ...}
    whoscored_url = Column(String, nullable=True)  # URL match preview WhoScored untuk scrape player stats

    predictions = relationship("Prediction", back_populates="match")
    statistics = relationship("MatchStatistics", back_populates="match", uselist=False)
    odds = relationship("MatchOdds", back_populates="match")
    lineup = relationship("MatchLineup", back_populates="match", uselist=False)

    # Point-in-time form/record queries filter one team, league, season, and
    # kickoff.  These indexes keep historical replay linear in the corpus
    # rather than repeatedly scanning the full match table.
    __table_args__ = (
        Index("ix_matches_home_history", "league", "season", "home_team", "match_date"),
        Index("ix_matches_away_history", "league", "season", "away_team", "match_date"),
    )


class TeamCanonical(Base):
    __tablename__ = "teams_canonical"

    id = Column(Integer, primary_key=True, autoincrement=True)
    canonical_name = Column(Text, nullable=False)
    country = Column(Text, nullable=True)
    is_national_team = Column(Boolean, nullable=False, default=False)
    confederation = Column(Text, nullable=True)
    status = Column(Text, nullable=False, default="ACTIVE")
    merged_into_canonical_id = Column(
        Integer,
        ForeignKey("teams_canonical.id"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    provider_ids = relationship("TeamProviderId", back_populates="canonical_team")
    aliases = relationship("TeamAliasCanonical", back_populates="canonical_team")


class TeamProviderId(Base):
    __tablename__ = "team_provider_ids"

    id = Column(Integer, primary_key=True, autoincrement=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    provider = Column(Text, nullable=False)
    provider_team_id = Column(Text, nullable=False)
    provider_team_name = Column(Text, nullable=False)
    league_key = Column(Text, nullable=True)
    season_key = Column(Text, nullable=True)
    stage_id = Column(Text, nullable=True)
    confidence = Column(Numeric(5, 4), nullable=False, default=1.0)
    status = Column(Text, nullable=False, default="CANDIDATE")
    source = Column(Text, nullable=False, default="system")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    canonical_team = relationship("TeamCanonical", back_populates="provider_ids")

    __table_args__ = (
        UniqueConstraint("provider", "provider_team_id", name="uq_team_provider_ids_provider_id"),
    )


class TeamAliasCanonical(Base):
    __tablename__ = "team_aliases_canonical"

    id = Column(Integer, primary_key=True, autoincrement=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    alias = Column(Text, nullable=False)
    provider = Column(Text, nullable=True)
    source = Column(Text, nullable=False, default="system")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    canonical_team = relationship("TeamCanonical", back_populates="aliases")


class MatchProviderId(Base):
    __tablename__ = "match_provider_ids"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    provider = Column(Text, nullable=False)
    provider_match_id = Column(Text, nullable=False)
    provider_match_name = Column(Text, nullable=True)
    provider_match_url = Column(Text, nullable=True)
    confidence = Column(Numeric(5, 4), nullable=False, default=1.0)
    status = Column(Text, nullable=False, default="CANDIDATE")
    source = Column(Text, nullable=False, default="system")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("provider", "provider_match_id", name="uq_match_provider_ids_provider_match"),
        UniqueConstraint("match_id", "provider", name="uq_match_provider_ids_match_provider"),
        Index("ix_match_provider_ids_match", "match_id"),
    )


class MatchCompetitionContext(Base):
    """Current canonical competition context for one domestic-cup match."""

    __tablename__ = "match_competition_contexts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, unique=True, index=True)
    competition_key = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    country_code = Column(Text, nullable=True)
    home_parent_competition_key = Column(Text, nullable=True, index=True)
    home_pyramid_level = Column(Integer, nullable=True)
    away_parent_competition_key = Column(Text, nullable=True, index=True)
    away_pyramid_level = Column(Integer, nullable=True)
    division_gap = Column(Integer, nullable=True)
    higher_division_side = Column(Text, nullable=False, default="UNKNOWN")
    stage_code = Column(Text, nullable=True, index=True)
    round_name = Column(Text, nullable=True)
    round_code = Column(Text, nullable=True, index=True)
    round_number = Column(Integer, nullable=True)
    tie_id = Column(Text, nullable=True, index=True)
    tie_format = Column(Text, nullable=False, default="UNKNOWN")
    leg_number = Column(Integer, nullable=True)
    venue_mode = Column(Text, nullable=False, default="UNKNOWN")
    format_family = Column(Text, nullable=True)
    format_resolution_status = Column(
        Text, nullable=False, default="UNRESOLVED", server_default="UNRESOLVED", index=True,
    )
    parent_resolution_status = Column(
        Text, nullable=False, default="UNRESOLVED", server_default="UNRESOLVED", index=True,
    )
    format_rule_version = Column(Text, nullable=True)
    format_rule_checksum = Column(Text, nullable=True)
    resolution_status = Column(Text, nullable=False, default="UNRESOLVED", index=True)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    provenance_json = Column(JSON, nullable=False, default=dict)
    resolver_version = Column(Text, nullable=False)
    observed_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "tie_format IN ('SINGLE_LEG','TWO_LEG','UNKNOWN')",
            name="ck_match_comp_context_tie_format",
        ),
        CheckConstraint(
            "venue_mode IN ('HOME','NEUTRAL','UNKNOWN')",
            name="ck_match_comp_context_venue_mode",
        ),
        CheckConstraint(
            "resolution_status IN ('READY','PARTIAL','UNRESOLVED')",
            name="ck_match_comp_context_status",
        ),
        CheckConstraint(
            "higher_division_side IN ('HOME','AWAY','SAME','UNKNOWN')",
            name="ck_match_comp_context_higher_side",
        ),
        CheckConstraint(
            "format_resolution_status IN ('READY','PARTIAL','UNRESOLVED','UNSUPPORTED','CONFLICT')",
            name="ck_match_comp_context_format_status",
        ),
        CheckConstraint(
            "parent_resolution_status IN ('READY','PARTIAL','UNRESOLVED','CONFLICT')",
            name="ck_match_comp_context_parent_status",
        ),
        Index("ix_match_comp_context_comp_season", "competition_key", "season_key"),
        Index(
            "ix_match_comp_context_tie",
            "competition_key", "season_key", "tie_id",
        ),
    )


class DomesticCupMatchStateObservation(Base):
    """Immutable normalized provider evidence for one domestic-cup match."""

    __tablename__ = "domestic_cup_match_state_observations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    observation_id = Column(Text, nullable=False, unique=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    provider = Column(Text, nullable=False, index=True)
    source = Column(Text, nullable=False)
    evidence_mode = Column(Text, nullable=False, index=True)
    competition_key = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    observed_at = Column(DateTime, nullable=False, index=True)
    ingested_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    stage_code = Column(Text, nullable=True, index=True)
    round_name = Column(Text, nullable=True)
    round_code = Column(Text, nullable=True, index=True)
    round_number = Column(Integer, nullable=True)
    tie_id = Column(Text, nullable=True, index=True)
    tie_format = Column(Text, nullable=False, default="UNKNOWN")
    leg_number = Column(Integer, nullable=True)
    venue_mode = Column(Text, nullable=False, default="UNKNOWN")
    format_family = Column(Text, nullable=True)
    format_resolution_status = Column(
        Text, nullable=False, default="UNRESOLVED", server_default="UNRESOLVED", index=True,
    )
    format_rule_version = Column(Text, nullable=True)
    format_rule_checksum = Column(Text, nullable=True)
    neutral_site = Column(Boolean, nullable=True)
    regulation_home_score = Column(Integer, nullable=True)
    regulation_away_score = Column(Integer, nullable=True)
    result_period_status = Column(Text, nullable=False, default="UNKNOWN")
    raw_payload_hash = Column(Text, nullable=False)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    provenance_json = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "evidence_mode IN ('FORWARD_PIT','RECONSTRUCTED')",
            name="ck_domestic_cup_match_state_observation_mode",
        ),
        CheckConstraint(
            "tie_format IN ('SINGLE_LEG','TWO_LEG','UNKNOWN')",
            name="ck_domestic_cup_match_state_observation_tie",
        ),
        CheckConstraint(
            "venue_mode IN ('HOME','NEUTRAL','UNKNOWN')",
            name="ck_domestic_cup_match_state_observation_venue",
        ),
        CheckConstraint(
            "result_period_status IN ('REGULATION_90','EXTRA_TIME','PENALTIES','UNKNOWN')",
            name="ck_domestic_cup_match_state_observation_period",
        ),
        CheckConstraint(
            "format_resolution_status IN ('READY','PARTIAL','UNRESOLVED','UNSUPPORTED','CONFLICT')",
            name="ck_domestic_cup_match_state_observation_format_status",
        ),
        Index(
            "ix_domestic_cup_match_state_obs_match_time",
            "match_id", "observed_at",
        ),
        Index(
            "ix_domestic_cup_match_state_obs_tie",
            "competition_key", "season_key", "tie_id", "observed_at",
        ),
    )


class MatchCompetitionObservation(Base):
    """Immutable provider evidence for provider-neutral competition state."""

    __tablename__ = "match_competition_observations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    observation_id = Column(Text, nullable=False, unique=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    provider = Column(Text, nullable=False, index=True)
    provider_match_id = Column(Text, nullable=True, index=True)
    source = Column(Text, nullable=False)
    evidence_mode = Column(Text, nullable=False, index=True)
    competition_code = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    observed_at = Column(DateTime, nullable=False, index=True)
    ingested_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    raw_context_json = Column(JSON, nullable=False, default=dict)
    raw_payload_hash = Column(String(64), nullable=False, index=True)
    stage_code = Column(Text, nullable=True, index=True)
    round_code = Column(Text, nullable=True, index=True)
    qualifying_path = Column(Text, nullable=True)
    matchday_number = Column(Integer, nullable=True)
    leg_number = Column(Integer, nullable=True)
    provider_tie_id = Column(Text, nullable=True)
    match_format_hint = Column(Text, nullable=False, default="UNKNOWN")
    neutral_site = Column(Boolean, nullable=True)

    match_status = Column(Text, nullable=True)
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    regulation_home_score = Column(Integer, nullable=True)
    regulation_away_score = Column(Integer, nullable=True)
    result_period_status = Column(Text, nullable=False, default="UNKNOWN")

    normalization_status = Column(Text, nullable=False, default="UNRESOLVED", index=True)
    normalizer_version = Column(Text, nullable=False)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    provenance_json = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "evidence_mode IN ('FORWARD_PIT','RECONSTRUCTED')",
            name="ck_match_comp_obs_evidence_mode",
        ),
        CheckConstraint(
            "competition_code IN ('UCL','UEL','UECL')",
            name="ck_match_comp_obs_competition",
        ),
        CheckConstraint(
            "stage_code IS NULL OR stage_code IN "
            "('QUALIFYING','LEAGUE_PHASE','KNOCKOUT_PHASE')",
            name="ck_match_comp_obs_stage",
        ),
        CheckConstraint(
            "match_format_hint IN "
            "('LEAGUE_SINGLE_MATCH','TWO_LEG','SINGLE_LEG_EXCEPTION',"
            "'SINGLE_LEG_FINAL','UNKNOWN')",
            name="ck_match_comp_obs_format",
        ),
        CheckConstraint(
            "leg_number IS NULL OR leg_number IN (1,2)",
            name="ck_match_comp_obs_leg",
        ),
        CheckConstraint(
            "normalization_status IN ('READY','PARTIAL','UNRESOLVED','CONFLICT')",
            name="ck_match_comp_obs_status",
        ),
        CheckConstraint(
            "result_period_status IN "
            "('REGULATION_90','EXTRA_TIME','PENALTIES','UNKNOWN')",
            name="ck_match_comp_obs_result_period",
        ),
        Index("ix_match_comp_obs_match_time", "match_id", "observed_at"),
        Index(
            "ix_match_comp_obs_comp_season_round",
            "competition_code", "season_key", "stage_code", "round_code",
        ),
        Index(
            "ix_match_comp_obs_provider_identity",
            "provider", "provider_match_id", "observed_at",
        ),
    )


class UefaPhasePolicyDecisionRow(Base):
    """Immutable UEFA phase-policy publication for one prediction run."""

    __tablename__ = "uefa_phase_policy_decisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    decision_id = Column(Text, nullable=False, unique=True, index=True)
    prediction_id = Column(Text, nullable=False, unique=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    competition_code = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    captured_at = Column(DateTime, nullable=False, index=True)
    is_pre_kickoff = Column(Boolean, nullable=False)
    policy_version = Column(Text, nullable=False)
    policy_checksum = Column(String(64), nullable=False, index=True)
    artifact_version = Column(Text, nullable=True)
    artifact_checksum = Column(String(64), nullable=True)
    status = Column(Text, nullable=False, index=True)
    evidence_mode = Column(Text, nullable=False)
    phase_key = Column(Text, nullable=False, index=True)
    profile_key = Column(Text, nullable=False)
    match_state_json = Column(JSON, nullable=False, default=dict)
    policy_snapshot_json = Column(JSON, nullable=False, default=dict)
    pre_phase_lambda_json = Column(JSON, nullable=False, default=dict)
    published_lambda_json = Column(JSON, nullable=False, default=dict)
    published_probabilities_json = Column(JSON, nullable=False, default=dict)
    market_effects_json = Column(JSON, nullable=False, default=dict)
    # Phase-5 paired rollout fields are additive so Phase-4 publications stay
    # readable.  Rows captured before this contract receive LEGACY_UNPAIRED
    # defaults during migration and are never admitted to forward evidence.
    rollout_status = Column(
        Text, nullable=False, default="LEGACY_UNPAIRED",
        server_default="LEGACY_UNPAIRED", index=True,
    )
    effective_arm = Column(
        Text, nullable=False, default="CONTROL", server_default="CONTROL", index=True,
    )
    configured_authority_json = Column(
        JSON, nullable=False, default=dict, server_default="{}",
    )
    assignment_json = Column(JSON, nullable=False, default=dict, server_default="{}")
    control_lambda_json = Column(JSON, nullable=False, default=dict, server_default="{}")
    candidate_lambda_json = Column(JSON, nullable=False, default=dict, server_default="{}")
    control_probabilities_json = Column(
        JSON, nullable=False, default=dict, server_default="{}",
    )
    candidate_probabilities_json = Column(
        JSON, nullable=False, default=dict, server_default="{}",
    )
    publication_integrity_status = Column(
        Text, nullable=False, default="LEGACY_UNPAIRED",
        server_default="LEGACY_UNPAIRED", index=True,
    )
    evidence_eligible = Column(
        Boolean, nullable=False, default=False, server_default="0", index=True,
    )
    reason_codes_json = Column(JSON, nullable=False, default=list)
    production_effect = Column(Text, nullable=False)
    used_for_final_prediction = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "competition_code IN ('UCL','UEL','UECL')",
            name="ck_uefa_phase_policy_decision_competition",
        ),
        CheckConstraint(
            "status IN ('ACTIVE','GENERIC_FALLBACK')",
            name="ck_uefa_phase_policy_decision_status",
        ),
        CheckConstraint(
            "production_effect IN ('GENERIC_UEFA_ONLY','PHASE_AND_MARKETS')",
            name="ck_uefa_phase_policy_decision_effect",
        ),
        Index(
            "ix_uefa_phase_policy_decision_comp_season",
            "competition_code", "season_key",
        ),
    )


class UefaPhasePolicyResult(Base):
    """Append-only regulation-time settlement for a UEFA policy decision."""

    __tablename__ = "uefa_phase_policy_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    result_id = Column(Text, nullable=False, unique=True, index=True)
    decision_id = Column(
        Integer,
        ForeignKey("uefa_phase_policy_decisions.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    regulation_home_score = Column(Integer, nullable=False)
    regulation_away_score = Column(Integer, nullable=False)
    result_1x2 = Column(Text, nullable=False)
    metrics_json = Column(JSON, nullable=False, default=dict)
    evaluated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "result_1x2 IN ('HOME','DRAW','AWAY')",
            name="ck_uefa_phase_policy_result_1x2",
        ),
    )


class UefaPhaseEvidenceRun(Base):
    """Immutable report emitted by one UEFA Phase-5 evidence cycle."""

    __tablename__ = "uefa_phase_evidence_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Text, nullable=False, unique=True, index=True)
    cycle_key = Column(Text, nullable=False, unique=True, index=True)
    policy_version = Column(Text, nullable=False)
    artifact_version = Column(Text, nullable=False)
    artifact_checksum = Column(String(64), nullable=False, index=True)
    status = Column(Text, nullable=False, index=True)
    report_json = Column(JSON, nullable=False, default=dict)
    report_checksum = Column(String(64), nullable=False)
    gate_json = Column(JSON, nullable=False, default=dict)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class UefaPhaseRolloutEvent(Base):
    """Append-only manual rollout transition or automatic UEFA safety kill."""

    __tablename__ = "uefa_phase_rollout_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(Text, nullable=False, unique=True, index=True)
    previous_state = Column(Text, nullable=True)
    target_state = Column(Text, nullable=False, index=True)
    canary_percent = Column(Float, nullable=False, default=0.0)
    evidence_run_id = Column(
        Integer,
        ForeignKey("uefa_phase_evidence_runs.id"),
        nullable=True,
        index=True,
    )
    evidence_checksum = Column(String(64), nullable=True)
    policy_version = Column(Text, nullable=False)
    artifact_version = Column(Text, nullable=False)
    artifact_checksum = Column(String(64), nullable=False, index=True)
    operator_reason = Column(Text, nullable=False)
    actor = Column(Text, nullable=False, default="system")
    automatic = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)

    __table_args__ = (
        CheckConstraint(
            "target_state IN ('SHADOW','CANARY','FULL','KILLED')",
            name="ck_uefa_phase_rollout_state",
        ),
        CheckConstraint(
            "canary_percent >= 0 AND canary_percent <= 10",
            name="ck_uefa_phase_rollout_percent",
        ),
        Index(
            "ix_uefa_phase_rollout_artifact_time",
            "artifact_checksum", "created_at", "id",
        ),
    )


class DomesticCupMatchStateShadowSnapshot(Base):
    """Immutable prematch counterfactual for domestic-cup match state."""

    __tablename__ = "domestic_cup_match_state_shadow_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    observation_id = Column(Text, nullable=False, unique=True, index=True)
    prediction_id = Column(Text, nullable=False, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    competition_key = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    captured_at = Column(DateTime, nullable=False)
    is_pre_kickoff = Column(Boolean, nullable=False)
    policy_version = Column(Text, nullable=False)
    coefficient_version = Column(Text, nullable=True)
    eligible = Column(Boolean, nullable=False, default=False, index=True)
    status = Column(Text, nullable=False)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    state_snapshot_json = Column(JSON, nullable=False, default=dict)
    applied_components_json = Column(JSON, nullable=False, default=list)
    published_production_lambda_json = Column(JSON, nullable=True)
    published_production_probabilities_json = Column(JSON, nullable=True)
    control_lambda_json = Column(JSON, nullable=True)
    control_probabilities_json = Column(JSON, nullable=True)
    candidate_lambda_json = Column(JSON, nullable=True)
    candidate_probabilities_json = Column(JSON, nullable=True)
    used_for_final_prediction = Column(Boolean, nullable=False, default=False)
    production_allowed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "status IN ('CAPTURED','REFERENCE_STATE','INELIGIBLE','INSUFFICIENT_EVIDENCE','DISABLED')",
            name="ck_domestic_cup_match_state_shadow_status",
        ),
        CheckConstraint(
            "used_for_final_prediction = 0",
            name="ck_domestic_cup_match_state_shadow_not_final",
        ),
        CheckConstraint(
            "production_allowed = 0",
            name="ck_domestic_cup_match_state_shadow_not_production",
        ),
        Index(
            "ix_domestic_cup_match_state_shadow_comp_season",
            "competition_key", "season_key",
        ),
    )


class DomesticCupMatchStateShadowResult(Base):
    """Append-only regulation-time settlement for a frozen state snapshot."""

    __tablename__ = "domestic_cup_match_state_shadow_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(
        Integer,
        ForeignKey("domestic_cup_match_state_shadow_snapshots.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    regulation_home_score = Column(Integer, nullable=False)
    regulation_away_score = Column(Integer, nullable=False)
    result_1x2 = Column(Text, nullable=False)
    control_poisson_nll = Column(Float, nullable=False)
    candidate_poisson_nll = Column(Float, nullable=False)
    control_goal_mae = Column(Float, nullable=False)
    candidate_goal_mae = Column(Float, nullable=False)
    control_brier_1x2 = Column(Float, nullable=False)
    candidate_brier_1x2 = Column(Float, nullable=False)
    control_brier_btts = Column(Float, nullable=False)
    candidate_brier_btts = Column(Float, nullable=False)
    control_brier_over25 = Column(Float, nullable=False)
    candidate_brier_over25 = Column(Float, nullable=False)
    evaluated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "result_1x2 IN ('HOME','DRAW','AWAY')",
            name="ck_domestic_cup_match_state_shadow_result_1x2",
        ),
    )


class DomesticCupStrengthShadowSnapshot(Base):
    """Immutable prematch evidence for cross-division strength research."""

    __tablename__ = "domestic_cup_strength_shadow_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    observation_id = Column(Text, nullable=False, unique=True, index=True)
    prediction_id = Column(Text, nullable=False, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    competition_key = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    captured_at = Column(DateTime, nullable=False)
    is_pre_kickoff = Column(Boolean, nullable=False)
    policy_version = Column(Text, nullable=False)
    context_resolver_version = Column(Text, nullable=True)
    coefficient_version = Column(Text, nullable=True)
    eligible = Column(Boolean, nullable=False, default=False, index=True)
    status = Column(Text, nullable=False)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    feature_snapshot_json = Column(JSON, nullable=False, default=dict)
    production_lambda_json = Column(JSON, nullable=True)
    candidate_lambda_json = Column(JSON, nullable=True)
    production_probabilities_json = Column(JSON, nullable=True)
    candidate_probabilities_json = Column(JSON, nullable=True)
    used_for_final_prediction = Column(Boolean, nullable=False, default=False)
    production_allowed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "status IN ('CAPTURED','INELIGIBLE','INSUFFICIENT_EVIDENCE')",
            name="ck_domestic_cup_strength_shadow_status",
        ),
        CheckConstraint(
            "used_for_final_prediction = 0",
            name="ck_domestic_cup_strength_shadow_not_final",
        ),
        CheckConstraint(
            "production_allowed = 0",
            name="ck_domestic_cup_strength_shadow_not_production",
        ),
        Index(
            "ix_domestic_cup_strength_shadow_comp_season",
            "competition_key", "season_key",
        ),
    )


class DomesticCupStrengthShadowResult(Base):
    """Append-only settlement kept separate from its frozen shadow snapshot."""

    __tablename__ = "domestic_cup_strength_shadow_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(
        Integer,
        ForeignKey("domestic_cup_strength_shadow_snapshots.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    home_score = Column(Integer, nullable=False)
    away_score = Column(Integer, nullable=False)
    result_1x2 = Column(Text, nullable=False)
    baseline_poisson_nll = Column(Float, nullable=True)
    candidate_poisson_nll = Column(Float, nullable=True)
    baseline_brier = Column(Float, nullable=True)
    candidate_brier = Column(Float, nullable=True)
    baseline_goal_mae = Column(Float, nullable=True)
    candidate_goal_mae = Column(Float, nullable=True)
    evaluated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "result_1x2 IN ('HOME','DRAW','AWAY')",
            name="ck_domestic_cup_strength_shadow_result_1x2",
        ),
    )


class DomesticCupPolicyDecisionRow(Base):
    """Immutable Phase-4 policy decision for one prediction run."""

    __tablename__ = "domestic_cup_policy_decisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    decision_id = Column(Text, nullable=False, unique=True, index=True)
    prediction_id = Column(Text, nullable=False, unique=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    competition_key = Column(Text, nullable=False, index=True)
    season_key = Column(Text, nullable=True, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    captured_at = Column(DateTime, nullable=False, index=True)
    is_pre_kickoff = Column(Boolean, nullable=False)
    policy_version = Column(Text, nullable=False)
    policy_checksum = Column(String(64), nullable=False)
    status = Column(Text, nullable=False, index=True)
    effective_arm = Column(Text, nullable=False, index=True)
    input_scope_json = Column(JSON, nullable=False, default=dict)
    match_state_json = Column(JSON, nullable=False, default=dict)
    configured_authority_json = Column(JSON, nullable=False, default=dict)
    assignment_json = Column(JSON, nullable=False, default=dict)
    candidate_lambdas_json = Column(JSON, nullable=False, default=dict)
    candidate_probabilities_json = Column(JSON, nullable=False, default=dict)
    legacy_published_lambda_json = Column(JSON, nullable=False, default=dict)
    published_lambda_json = Column(JSON, nullable=False, default=dict)
    published_probabilities_json = Column(JSON, nullable=False, default=dict)
    profile_selection_json = Column(
        JSON, nullable=False, default=dict, server_default="{}",
    )
    applied_components_json = Column(JSON, nullable=False, default=list)
    artifact_versions_json = Column(JSON, nullable=False, default=dict)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    production_effect = Column(Text, nullable=False, default="NONE")
    used_for_final_prediction = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "effective_arm IN ('CONTROL','STRENGTH','MATCH_STATE','JOINT')",
            name="ck_domestic_cup_policy_decision_arm",
        ),
        CheckConstraint(
            "production_effect IN ('NONE','LAMBDA_AND_MARKETS')",
            name="ck_domestic_cup_policy_decision_effect",
        ),
        Index(
            "ix_domestic_cup_policy_decision_comp_season",
            "competition_key", "season_key",
        ),
    )


class DomesticCupPolicyResult(Base):
    """Append-only regulation-time outcome for one frozen policy decision."""

    __tablename__ = "domestic_cup_policy_results"

    id = Column(Integer, primary_key=True, autoincrement=True)
    result_id = Column(Text, nullable=False, unique=True, index=True)
    decision_id = Column(
        Integer,
        ForeignKey("domestic_cup_policy_decisions.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    match_id = Column(Integer, ForeignKey("matches.id"), nullable=False, index=True)
    regulation_home_score = Column(Integer, nullable=False)
    regulation_away_score = Column(Integer, nullable=False)
    result_1x2 = Column(Text, nullable=False)
    metrics_json = Column(JSON, nullable=False, default=dict)
    evaluated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "result_1x2 IN ('HOME','DRAW','AWAY')",
            name="ck_domestic_cup_policy_result_1x2",
        ),
    )


class DomesticCupEvidenceRun(Base):
    """Immutable report emitted by one Phase-4 evidence cycle."""

    __tablename__ = "domestic_cup_evidence_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Text, nullable=False, unique=True, index=True)
    cycle_key = Column(Text, nullable=False, unique=True, index=True)
    policy_version = Column(Text, nullable=False)
    policy_checksum = Column(String(64), nullable=False)
    status = Column(Text, nullable=False, index=True)
    report_json = Column(JSON, nullable=False, default=dict)
    report_checksum = Column(String(64), nullable=False)
    gate_json = Column(JSON, nullable=False, default=dict)
    reason_codes_json = Column(JSON, nullable=False, default=list)
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class DomesticCupRolloutEvent(Base):
    """Append-only manual promotion, demotion, or automatic kill event."""

    __tablename__ = "domestic_cup_rollout_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(Text, nullable=False, unique=True, index=True)
    component = Column(Text, nullable=False, index=True)
    previous_state = Column(Text, nullable=True)
    target_state = Column(Text, nullable=False, index=True)
    canary_percent = Column(Float, nullable=False, default=0.0)
    evidence_run_id = Column(
        Integer,
        ForeignKey("domestic_cup_evidence_runs.id"),
        nullable=True,
        index=True,
    )
    evidence_checksum = Column(String(64), nullable=True)
    policy_checksum = Column(String(64), nullable=False)
    artifact_versions_json = Column(JSON, nullable=False, default=dict)
    operator_reason = Column(Text, nullable=False)
    actor = Column(Text, nullable=False, default="system")
    automatic = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)

    __table_args__ = (
        CheckConstraint(
            "component IN ('strength','match_state','joint')",
            name="ck_domestic_cup_rollout_component",
        ),
        CheckConstraint(
            "target_state IN ('SHADOW','CANARY','FULL','KILLED')",
            name="ck_domestic_cup_rollout_state",
        ),
        CheckConstraint(
            "canary_percent >= 0 AND canary_percent <= 10",
            name="ck_domestic_cup_rollout_percent",
        ),
        Index(
            "ix_domestic_cup_rollout_component_time",
            "component", "created_at", "id",
        ),
    )


class TeamStats(Base):
    __tablename__ = "team_stats"

    id = Column(Integer, primary_key=True, index=True)
    team_name = Column(String, nullable=False)
    # Identitas klub. Diisi terpisah oleh `backfill_team_stats_identity.py`;
    # jalur baca masih memakai `team_name` + himpunan alias, jadi kolom ini
    # belum mengubah perilaku apa pun sampai pembacanya dialihkan.
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"),
                               nullable=True, index=True)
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
    # Berapa laga yang MEMBENTUK venue split di atas. Tanpa ini, `lambda_computer`
    # tak bisa membedakan rata-rata 3 laga dari rata-rata 19 laga, dan yang 3 laga
    # menang hanya karena lebih dulu di rantai prioritas (audit 2026-08-17).
    # Hanya diisi jalur agregat MatchStatistics; NULL utk baris lain (mis. NT).
    xg_home_matches     = Column(Integer, nullable=True)
    xg_away_matches     = Column(Integer, nullable=True)
    # Venue split: rata-rata 5 match terakhir di kandang / tandang
    xg_home_last5       = Column(Float, nullable=True)
    xga_home_last5      = Column(Float, nullable=True)
    xg_away_last5       = Column(Float, nullable=True)
    xga_away_last5      = Column(Float, nullable=True)

    # Variance goals (untuk Negative Binomial — variance > mean berarti overdispersed)
    var_goals_home      = Column(Float, nullable=True)
    var_goals_away      = Column(Float, nullable=True)
    var_goals_overall   = Column(Float, nullable=True)
    # Jumlah laga yang membentuk varians venue di atas. Tanpa ini, varians venue
    # yang tipis tak bisa di-shrink (`shrink_nb_variance`) karena ukuran sampelnya
    # tak diketahui → pembaca dulu jatuh ke `var_goals_overall` (scope-mixing).
    var_goals_home_matches = Column(Integer, nullable=True)
    var_goals_away_matches = Column(Integer, nullable=True)

    # Pressing intensity (Passes Per Defensive Action — makin kecil makin agresif)
    ppda                = Column(Float, nullable=True)

    # ─ Sofascore team stats ──────────────────────────────────────────────────
    sofascore_team_id   = Column(Integer, nullable=True)

    # Ringkasan
    sc_avg_rating          = Column(Float, nullable=True)   # rating rata-rata Sofascore
    sc_assists_pm          = Column(Float, nullable=True)   # asis per match

    # Serangan — existing
    big_chances_created_pm = Column(Float, nullable=True)
    big_chances_missed_pm  = Column(Float, nullable=True)
    dribbles_pm            = Column(Float, nullable=True)
    avg_shots              = Column(Float, nullable=True)   # total shots/mp
    avg_shots_on_target    = Column(Float, nullable=True)
    avg_corners            = Column(Float, nullable=True)
    avg_yellow_cards       = Column(Float, nullable=True)
    avg_red_cards          = Column(Float, nullable=True)
    clean_sheets           = Column(Integer, nullable=True)
    clean_sheet_pct        = Column(Float, nullable=True)
    avg_possession         = Column(Float, nullable=True)

    # Serangan — new
    sc_big_chances_pm      = Column(Float, nullable=True)   # total peluang emas/mp
    sc_shots_off_target_pm = Column(Float, nullable=True)
    sc_blocked_shots_pm    = Column(Float, nullable=True)
    sc_free_kicks_pm       = Column(Float, nullable=True)
    sc_hit_woodwork        = Column(Integer, nullable=True)
    sc_fast_breaks         = Column(Integer, nullable=True)
    sc_fast_break_goals    = Column(Integer, nullable=True)
    sc_penalty_goals       = Column(Integer, nullable=True)
    sc_penalties_taken     = Column(Integer, nullable=True)
    sc_free_kick_goals     = Column(Integer, nullable=True)
    sc_free_kick_shots     = Column(Integer, nullable=True)
    sc_goals_inside_box    = Column(Integer, nullable=True)
    sc_shots_inside_box    = Column(Integer, nullable=True)
    sc_goals_outside_box   = Column(Integer, nullable=True)
    sc_shots_outside_box   = Column(Integer, nullable=True)
    sc_left_foot_goals     = Column(Integer, nullable=True)
    sc_right_foot_goals    = Column(Integer, nullable=True)
    sc_headed_goals        = Column(Integer, nullable=True)

    # Umpan — existing
    accurate_passes_pm     = Column(Float, nullable=True)   # umpan akurat per match (count)
    accurate_passes_pct    = Column(Float, nullable=True)
    key_passes_pm          = Column(Float, nullable=True)

    # Umpan — new
    sc_own_half_passes_pm  = Column(Float, nullable=True)   # umpan akurat area sendiri/mp
    sc_own_half_passes_pct = Column(Float, nullable=True)
    sc_opp_half_passes_pm  = Column(Float, nullable=True)   # umpan akurat area lawan/mp
    sc_opp_half_passes_pct = Column(Float, nullable=True)
    sc_long_balls_pm       = Column(Float, nullable=True)   # umpan panjang akurat/mp
    sc_long_balls_pct      = Column(Float, nullable=True)
    sc_crosses_pm          = Column(Float, nullable=True)   # umpan silang akurat/mp
    sc_crosses_pct         = Column(Float, nullable=True)

    # Pertahanan — existing
    tackles_pm             = Column(Float, nullable=True)
    interceptions_pm       = Column(Float, nullable=True)
    clearances_pm          = Column(Float, nullable=True)
    fouls_pm               = Column(Float, nullable=True)

    # Pertahanan — new
    sc_saves_pm            = Column(Float, nullable=True)
    sc_ball_recovery_pm    = Column(Float, nullable=True)
    sc_errors_leading_to_shot  = Column(Integer, nullable=True)
    sc_errors_leading_to_goal  = Column(Integer, nullable=True)
    sc_penalties_committed     = Column(Integer, nullable=True)
    sc_penalty_goals_conceded  = Column(Integer, nullable=True)
    sc_clearances_off_line     = Column(Integer, nullable=True)
    sc_last_man_tackles        = Column(Integer, nullable=True)

    # Duel & lainnya
    sc_duels_won_pm        = Column(Float, nullable=True)
    sc_duels_won_pct       = Column(Float, nullable=True)
    sc_ground_duels_won_pm = Column(Float, nullable=True)
    sc_ground_duels_won_pct = Column(Float, nullable=True)
    sc_aerial_duels_won_pm = Column(Float, nullable=True)
    sc_aerial_duels_won_pct = Column(Float, nullable=True)
    sc_possession_lost_pm  = Column(Float, nullable=True)
    sc_throw_ins_pm        = Column(Float, nullable=True)
    sc_goal_kicks_pm       = Column(Float, nullable=True)
    sc_offsides_pm         = Column(Float, nullable=True)

    # Sofascore xG (materialized from event-level match statistics)
    sc_xg_per_match        = Column(Float, nullable=True)
    sc_xga_per_match       = Column(Float, nullable=True)

    # WhoScored team-level model xG/xGA (sumber TERPISAH dari proxy goals-conceded NT).
    # Diisi via POST /scrape/whoscored/team-stats?persist=true. Tidak disentuh nt_service
    # (proxy avg_ga) → kolom independen. ws_xg_apps = sample size (WC grup ~3 game = kecil).
    # ws_xg_competition = tag kompetisi sumber (anti-kontaminasi lintas-kompetisi).
    ws_xg_per_match        = Column(Float, nullable=True)
    ws_xga_per_match       = Column(Float, nullable=True)
    ws_xg_apps             = Column(Integer, nullable=True)
    ws_xg_competition      = Column(String, nullable=True)
    # Venue-split WhoScored xG/xGA (scope Home/Away). Scraper sudah mengambil
    # scope ini; sebelumnya dibuang oleh persist kompatibilitas. Netral hanya
    # bila split tak tersedia.
    ws_xg_home_pm          = Column(Float, nullable=True)
    ws_xga_home_pm         = Column(Float, nullable=True)
    ws_xg_away_pm          = Column(Float, nullable=True)
    ws_xga_away_pm         = Column(Float, nullable=True)
    ws_xg_home_apps        = Column(Integer, nullable=True)
    ws_xg_away_apps        = Column(Integer, nullable=True)

    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TeamXgEstimate(Base):
    """Materialized non-goal xG/xGA estimate for one historical team season.

    This table is intentionally separate from :class:`TeamStats`: the latter
    preserves provider-native values, while this one records a reproducible
    model/intercept estimate plus its provenance.  It is only consumed as a
    completed prior-season baseline, never as a current-season aggregate.
    """

    __tablename__ = "team_xg_estimates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_stats_id = Column(Integer, ForeignKey("team_stats.id"), nullable=False)
    league = Column(Text, nullable=False)
    season = Column(Text, nullable=False)
    team_name = Column(Text, nullable=False)
    sofascore_team_id = Column(Integer, nullable=True)

    xg_per_match = Column(Float, nullable=False)
    xga_per_match = Column(Float, nullable=False)
    xg_home_pm = Column(Float, nullable=True)
    xga_home_pm = Column(Float, nullable=True)
    xg_away_pm = Column(Float, nullable=True)
    xga_away_pm = Column(Float, nullable=True)

    source = Column(Text, nullable=False)  # calibrated_non_goal_v1|league_intercept_non_goal_v1
    confidence_haircut = Column(Float, nullable=False, default=0.0)
    model_version = Column(Text, nullable=False)
    training_cutoff_season = Column(Text, nullable=False)
    training_rows = Column(Integer, nullable=False, default=0)
    feature_coverage = Column(Float, nullable=True)
    provenance_json = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("team_stats_id", "model_version", name="uq_team_xg_estimates_row_model"),
        CheckConstraint("xg_per_match > 0", name="ck_team_xg_estimates_xg_positive"),
        CheckConstraint("xga_per_match > 0", name="ck_team_xg_estimates_xga_positive"),
        CheckConstraint(
            "confidence_haircut >= 0 AND confidence_haircut <= 1",
            name="ck_team_xg_estimates_haircut_range",
        ),
        Index("ix_team_xg_estimates_lookup", "league", "season", "team_name", "model_version"),
        Index("ix_team_xg_estimates_provider", "sofascore_team_id", "season", "model_version"),
    )


class TeamStatSnapshot(Base):
    """Immutable provider snapshot used by point-in-time source arbitration."""

    __tablename__ = "team_stat_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_key = Column(String(64), nullable=False)
    content_hash = Column(String(64), nullable=False)
    metric_count = Column(Integer, nullable=False, default=0)
    ingestion_run_id = Column(Text, nullable=False)
    scrape_job_id = Column(Integer, ForeignKey("scrape_jobs.id"), nullable=True)

    provider = Column(Text, nullable=False)
    source = Column(Text, nullable=False)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    provider_team_id = Column(Text, nullable=True)
    provider_team_name = Column(Text, nullable=False)
    competition_key = Column(Text, nullable=False)
    competition_name = Column(Text, nullable=True)
    season_key = Column(Text, nullable=False)
    stage_key = Column(Text, nullable=False, default="")
    scope = Column(Text, nullable=False, default="overall")
    is_national_team = Column(Boolean, nullable=False, default=False)

    available_at = Column(DateTime, nullable=False)
    coverage_end_at = Column(DateTime, nullable=True)
    scraped_at = Column(DateTime, nullable=False)
    sample_size = Column(Float, nullable=True)
    field_completeness = Column(Float, nullable=True)
    quality_score = Column(Float, nullable=True)
    quality_status = Column(Text, nullable=False, default="UNKNOWN")

    payload_hash = Column(String(64), nullable=False)
    raw_json = Column(JSON, nullable=True)
    adapter_version = Column(Text, nullable=False)
    schema_version = Column(Text, nullable=False)
    transform_version = Column(Text, nullable=True)
    backfill_status = Column(Text, nullable=True)
    legacy_team_stats_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    values = relationship(
        "TeamStatValue",
        back_populates="snapshot",
        order_by="TeamStatValue.metric_key",
    )

    __table_args__ = (
        UniqueConstraint("snapshot_key", name="uq_team_stat_snapshots_snapshot_key"),
        CheckConstraint("length(trim(provider)) > 0", name="ck_team_stat_snapshots_provider"),
        CheckConstraint("length(trim(scope)) > 0", name="ck_team_stat_snapshots_scope"),
        CheckConstraint(
            "sample_size IS NULL OR sample_size >= 0",
            name="ck_team_stat_snapshots_sample_size",
        ),
        CheckConstraint(
            "field_completeness IS NULL OR "
            "(field_completeness >= 0 AND field_completeness <= 1)",
            name="ck_team_stat_snapshots_completeness",
        ),
        CheckConstraint(
            "quality_score IS NULL OR (quality_score >= 0 AND quality_score <= 1)",
            name="ck_team_stat_snapshots_quality_score",
        ),
        Index(
            "ix_team_stat_snapshots_pit_lookup",
            "canonical_team_id",
            "competition_key",
            "season_key",
            "stage_key",
            "scope",
            "available_at",
        ),
        Index(
            "ix_team_stat_snapshots_provider_identity",
            "provider",
            "provider_team_id",
            "competition_key",
            "season_key",
            "stage_key",
            "scope",
        ),
        Index("ix_team_stat_snapshots_ingestion_run", "ingestion_run_id"),
        Index("ix_team_stat_snapshots_scrape_job", "scrape_job_id"),
        Index("ix_team_stat_snapshots_payload_hash", "payload_hash"),
    )


class TeamStatValue(Base):
    """One canonical numeric metric belonging to an immutable team snapshot."""

    __tablename__ = "team_stat_values"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(
        Integer,
        ForeignKey("team_stat_snapshots.id", ondelete="RESTRICT"),
        nullable=False,
    )
    metric_key = Column(Text, nullable=False)
    value = Column(Float, nullable=False)
    unit = Column(Text, nullable=False)
    provider_field = Column(Text, nullable=True)
    metric_sample_size = Column(Float, nullable=True)
    transform_version = Column(Text, nullable=True)
    validation_status = Column(Text, nullable=False, default="VALID")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    snapshot = relationship("TeamStatSnapshot", back_populates="values")

    __table_args__ = (
        UniqueConstraint(
            "snapshot_id",
            "metric_key",
            name="uq_team_stat_values_snapshot_metric",
        ),
        CheckConstraint("length(trim(metric_key)) > 0", name="ck_team_stat_values_metric_key"),
        CheckConstraint("length(trim(unit)) > 0", name="ck_team_stat_values_unit"),
        CheckConstraint(
            "metric_sample_size IS NULL OR metric_sample_size >= 0",
            name="ck_team_stat_values_sample_size",
        ),
        Index("ix_team_stat_values_metric_snapshot", "metric_key", "snapshot_id"),
    )


class SourceArbitrationEvalSnapshot(Base):
    """Immutable input/output freeze for paired source-arbitration evaluation."""

    __tablename__ = "source_arbitration_eval_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    evaluation_group_id = Column(Text, nullable=False)
    match_id = Column(Integer, nullable=False)
    mode = Column(Text, nullable=False)
    policy_version = Column(Text, nullable=False)
    tier = Column(Text, nullable=True)
    snapshot_at = Column(DateTime, nullable=False)
    kickoff_at = Column(DateTime, nullable=True)

    canonical_input_json = Column(JSON, nullable=False)
    source_provenance_json = Column(JSON, nullable=False)
    lambda_home = Column(Float, nullable=True)
    lambda_away = Column(Float, nullable=True)
    probabilities_json = Column(JSON, nullable=False)

    validity_label = Column(Text, nullable=False)
    excluded_from_metrics = Column(Boolean, nullable=False, default=False)
    exclusion_reason = Column(Text, nullable=True)
    invariant_violations_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "evaluation_group_id",
            "mode",
            name="uq_source_arbitration_eval_group_mode",
        ),
        CheckConstraint("length(trim(mode)) > 0", name="ck_source_arb_eval_mode"),
        Index(
            "ix_source_arb_eval_group_mode",
            "evaluation_group_id",
            "mode",
        ),
        Index("ix_source_arb_eval_match", "match_id"),
        Index("ix_source_arb_eval_validity", "validity_label", "excluded_from_metrics"),
    )


class SchemaMigration(Base):
    """Applied database migration ledger."""

    __tablename__ = "schema_migrations"

    version = Column(Text, primary_key=True)
    name = Column(Text, nullable=False)
    checksum = Column(String(64), nullable=False)
    execution_ms = Column(Integer, nullable=False, default=0)
    details_json = Column(JSON, nullable=True)
    applied_at = Column(DateTime, default=datetime.utcnow, nullable=False)


def _reject_snapshot_mutation(mapper, connection, target):
    raise ValueError(f"{target.__class__.__name__} is append-only")


def _install_append_only_triggers(target, connection, **kwargs):
    if connection.dialect.name != "sqlite":
        return
    table = target.name
    connection.exec_driver_sql(
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_{table}_no_update
        BEFORE UPDATE ON {table}
        BEGIN
            SELECT RAISE(ABORT, '{table} is append-only');
        END
        """
    )
    connection.exec_driver_sql(
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_{table}_no_delete
        BEFORE DELETE ON {table}
        BEGIN
            SELECT RAISE(ABORT, '{table} is append-only');
        END
        """
    )
    if table == "team_stat_snapshots":
        connection.exec_driver_sql(
            """
            CREATE TRIGGER IF NOT EXISTS trg_team_stat_snapshots_metric_count_guard
            BEFORE INSERT ON team_stat_snapshots
            WHEN NEW.metric_count < 0
            BEGIN
                SELECT RAISE(ABORT, 'team_stat_snapshots metric_count must be non-negative');
            END
            """
        )
    if table == "team_stat_values":
        connection.exec_driver_sql(
            """
            CREATE TRIGGER IF NOT EXISTS trg_team_stat_values_no_late_insert
            BEFORE INSERT ON team_stat_values
            WHEN (
                SELECT COUNT(*)
                FROM team_stat_values
                WHERE snapshot_id = NEW.snapshot_id
            ) >= COALESCE((
                SELECT metric_count
                FROM team_stat_snapshots
                WHERE id = NEW.snapshot_id
            ), 0)
            BEGIN
                SELECT RAISE(ABORT, 'team_stat_values snapshot is sealed');
            END
            """
        )


def _reject_late_team_stat_value_insert(mapper, connection, target):
    if target.snapshot_id is None:
        return
    row = connection.exec_driver_sql(
        """
        SELECT s.metric_count,
               (SELECT COUNT(*) FROM team_stat_values v WHERE v.snapshot_id = s.id)
        FROM team_stat_snapshots s
        WHERE s.id = ?
        """,
        (int(target.snapshot_id),),
    ).first()
    if row is None or int(row[1] or 0) >= int(row[0] or 0):
        raise ValueError("TeamStatValue cannot be appended to a sealed snapshot")


for _append_only_model in (
    TeamStatSnapshot,
    TeamStatValue,
    SourceArbitrationEvalSnapshot,
    MatchCompetitionObservation,
    UefaPhasePolicyDecisionRow,
    UefaPhasePolicyResult,
    UefaPhaseEvidenceRun,
    UefaPhaseRolloutEvent,
    DomesticCupPolicyDecisionRow,
    DomesticCupPolicyResult,
    DomesticCupEvidenceRun,
    DomesticCupRolloutEvent,
):
    _sa_event.listen(_append_only_model, "before_update", _reject_snapshot_mutation)
    _sa_event.listen(_append_only_model, "before_delete", _reject_snapshot_mutation)
    _sa_event.listen(
        _append_only_model.__table__,
        "after_create",
        _install_append_only_triggers,
    )

_sa_event.listen(
    TeamStatValue,
    "before_insert",
    _reject_late_team_stat_value_insert,
)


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

    # Expected Goals
    home_xg = Column(Float, nullable=True)
    away_xg = Column(Float, nullable=True)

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
    group_name = Column(String, nullable=True)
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
    confidence = Column(Float, nullable=True)  # 0.0 - 1.0 (TERKALIBRASI Platt — yang dilaporkan)
    # Raw confidence PRE-Platt (tier table + gates/caps, sebelum remap final).
    # Refit Platt fit di kolom ini — kalau fit di `confidence` terkalibrasi,
    # fit berikutnya belajar dari output kalibrasi sebelumnya (double-cal drift).
    raw_confidence = Column(Float, nullable=True)
    model_probability = Column(Float, nullable=True)
    probability_policy_version = Column(String, nullable=True)
    # True bila confidence di-collapse 0.52 oleh gate struktural (excluded dari
    # best-bet) — beda makna dgn 0.52 "memang lemah". Detail gate di reasoning [GATED: ...].
    is_gated = Column(Boolean, nullable=True, default=False)
    reasoning = Column(Text, nullable=True)
    ollama_model = Column(String, nullable=True)

    # Value bet detection vs market odds
    is_value_bet = Column(Boolean, nullable=True, default=False)
    value_bet_edge = Column(Float, nullable=True)   # selisih confidence vs implied prob
    market_implied_prob = Column(Float, nullable=True)  # implied prob dari bookmaker
    # Execution provenance for a market selection.  AH uses this to distinguish
    # an exact executable quote from an analysis-only line.
    execution_status = Column(String, nullable=True)
    quote_source = Column(String, nullable=True)
    entry_odds = Column(Float, nullable=True)

    # CLV tracking — odds snapshot saat prediksi dibuat vs closing (kickoff)
    odds_at_prediction = Column(Text, nullable=True)  # JSON: {h2h:{}, spreads:{}, totals:{}, btts:{}}
    odds_at_close = Column(Text, nullable=True)        # JSON: same structure, fetched near kickoff

    # Graph prediction snapshot — frozen prematch state for corpus collection + auditability
    source_snapshot = Column(Text, nullable=True)     # JSON: provider IDs, source lineage, odds source
    feature_snapshot = Column(Text, nullable=True)    # JSON: whitelisted prediction features + metadata
    audit_snapshot = Column(Text, nullable=True)      # JSON: graph integrity audit result
    model_version = Column(String, nullable=True)     # e.g. "legacy_plus_snapshot_v2_ou_integrity"
    feature_version = Column(String, nullable=True)   # e.g. "graph_v1"
    snapshot_created_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("Match", back_populates="predictions")
    accuracy = relationship("AccuracyLog", back_populates="prediction", uselist=False)


class OuReplaySnapshot(Base):
    """Append-only selector input/output; independent of replaceable predictions."""
    __tablename__ = "ou_replay_snapshots"
    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    captured_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    input_hash = Column(String, nullable=False)
    code_hash = Column(String, nullable=False)
    probability_policy_version = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)


class OuForwardEvaluation(Base):
    """Frozen forward O/U entry, closing quote, and settlement evidence.

    This table is deliberately separate from ``Prediction``.  A regeneration
    deletes/replaces production predictions, while a pre-kickoff quote already
    observed must remain auditable.
    """

    __tablename__ = "ou_forward_evaluations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id", ondelete="SET NULL"), nullable=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    bookmaker = Column(String, nullable=False, default="1xBet")
    selector_arm = Column(String, nullable=False, default="production_exact_v1")
    evidence_status = Column(String, nullable=False, default="ELIGIBLE")
    direction = Column(String, nullable=False)  # Over | Under
    line = Column(Float, nullable=False)
    model_probability = Column(Float, nullable=True)  # exact selected event probability
    probability_policy_version = Column(String, nullable=True)
    time_policy_version = Column(String, nullable=True)
    settlement_probabilities = Column(JSON, nullable=True)
    replay_snapshot_id = Column(Integer, ForeignKey("ou_replay_snapshots.id", ondelete="RESTRICT"), nullable=True)
    model_edge = Column(Float, nullable=True)
    confidence = Column(Float, nullable=True)
    is_gated = Column(Boolean, nullable=False, default=False)

    entry_odds = Column(Float, nullable=True)
    entry_devig_implied_prob = Column(Float, nullable=True)
    entry_snapshot_at = Column(DateTime, nullable=True)
    entry_status = Column(String, nullable=False, default="PENDING")
    entry_debug_json = Column(JSON, nullable=True)

    closing_odds = Column(Float, nullable=True)
    closing_devig_implied_prob = Column(Float, nullable=True)
    closing_snapshot_at = Column(DateTime, nullable=True)
    closing_status = Column(String, nullable=False, default="PENDING")
    closing_debug_json = Column(JSON, nullable=True)

    settlement_status = Column(String, nullable=False, default="PENDING")
    settlement_result = Column(String, nullable=True)  # WIN | HALF_WIN | PUSH | HALF_LOSS | LOSS | VOID
    profit_units = Column(Float, nullable=True)  # Flat 1u at entry odds
    actual_home_score = Column(Integer, nullable=True)
    actual_away_score = Column(Integer, nullable=True)
    settled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint("direction IN ('Over', 'Under')", name="ck_ou_forward_eval_direction"),
        CheckConstraint("line > 0", name="ck_ou_forward_eval_line_positive"),
        Index("ix_ou_forward_eval_match_pending", "match_id", "closing_status", "settlement_status"),
        Index("ix_ou_forward_eval_entry_status", "entry_status", "created_at"),
        Index("ix_ou_forward_eval_line_direction", "line", "direction"),
    )


class AhForwardEvaluation(Base):
    """Immutable forward evidence for one selected Asian Handicap line.

    This table is separate from ``Prediction`` because predictions may be
    regenerated.  It freezes the executable selected-line quote, model
    probability, close quote, CLV, and granular AH settlement without feeding
    any of those values back into market selection.
    """

    __tablename__ = "ah_forward_evaluations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id", ondelete="SET NULL"), nullable=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    bookmaker = Column(String, nullable=False, default="1xBet")
    selector_arm = Column(String, nullable=False, default="legacy_production")
    # Frozen from the selector result at entry capture. Historical rows remain
    # NULL: inferring a version later from replaceable Prediction rows would
    # make a reconstructed label look like point-in-time evidence.
    direction_policy_version = Column(String, nullable=True)
    side = Column(String, nullable=False)  # Home | Away
    line = Column(Float, nullable=False)
    home_perspective_line = Column(Float, nullable=False)
    model_probability = Column(Float, nullable=True)
    model_edge = Column(Float, nullable=True)
    # New captures normalize edge to a fraction and freeze its meaning.
    # Legacy rows stay NULL because their model_edge unit may be ambiguous.
    model_edge_unit = Column(String, nullable=True)
    model_edge_metric = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    is_gated = Column(Boolean, nullable=False, default=False)

    entry_odds = Column(Float, nullable=True)
    entry_devig_implied_prob = Column(Float, nullable=True)
    entry_snapshot_at = Column(DateTime, nullable=True)
    entry_status = Column(String, nullable=False, default="PENDING")
    entry_debug_json = Column(JSON, nullable=True)

    closing_odds = Column(Float, nullable=True)
    closing_devig_implied_prob = Column(Float, nullable=True)
    closing_snapshot_at = Column(DateTime, nullable=True)
    closing_status = Column(String, nullable=False, default="PENDING")
    closing_debug_json = Column(JSON, nullable=True)
    clv = Column(Float, nullable=True)

    settlement_status = Column(String, nullable=False, default="PENDING")
    settlement_result = Column(String, nullable=True)
    profit_units = Column(Float, nullable=True)
    actual_home_score = Column(Integer, nullable=True)
    actual_away_score = Column(Integer, nullable=True)
    settled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint("side IN ('Home', 'Away')", name="ck_ah_forward_eval_side"),
        Index("ix_ah_forward_eval_match_pending", "match_id", "closing_status", "settlement_status"),
        Index("ix_ah_forward_eval_entry_status", "entry_status", "created_at"),
        Index("ix_ah_forward_eval_line_side", "side", "line"),
    )


class BttsForwardEvaluation(Base):
    """Immutable pre-kickoff BTTS quote, close, and settlement evidence.

    This is deliberately independent of ``Prediction``. Predictions are
    regenerated, whereas an executable quote observed before kickoff must stay
    frozen to make ROI, CLV, and calibration evidence reproducible.
    """

    __tablename__ = "btts_forward_evaluations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id", ondelete="SET NULL"), nullable=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    bookmaker = Column(String, nullable=False, default="1xBet")
    selector_arm = Column(String, nullable=False, default="production_directional_v2")
    evidence_status = Column(String, nullable=False, default="ELIGIBLE")
    direction = Column(String, nullable=False)  # Yes | No
    model_probability = Column(Float, nullable=True)
    model_edge = Column(Float, nullable=True)
    confidence = Column(Float, nullable=True)
    is_gated = Column(Boolean, nullable=False, default=False)
    gate_reason = Column(String, nullable=True)

    entry_odds = Column(Float, nullable=True)
    entry_devig_implied_prob = Column(Float, nullable=True)
    entry_snapshot_at = Column(DateTime, nullable=True)
    entry_status = Column(String, nullable=False, default="PENDING")
    entry_debug_json = Column(JSON, nullable=True)

    closing_odds = Column(Float, nullable=True)
    closing_devig_implied_prob = Column(Float, nullable=True)
    closing_snapshot_at = Column(DateTime, nullable=True)
    closing_status = Column(String, nullable=False, default="PENDING")
    closing_debug_json = Column(JSON, nullable=True)
    clv = Column(Float, nullable=True)

    settlement_status = Column(String, nullable=False, default="PENDING")
    settlement_result = Column(String, nullable=True)  # WIN | LOSS
    profit_units = Column(Float, nullable=True)  # Flat 1u at entry odds
    actual_home_score = Column(Integer, nullable=True)
    actual_away_score = Column(Integer, nullable=True)
    settled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    match = relationship("Match", foreign_keys=[match_id])

    __table_args__ = (
        CheckConstraint("direction IN ('Yes', 'No')", name="ck_btts_forward_eval_direction"),
        Index("ix_btts_forward_eval_match_pending", "match_id", "closing_status", "settlement_status"),
        Index("ix_btts_forward_eval_entry_status", "entry_status", "created_at"),
        Index("ix_btts_forward_eval_direction", "direction", "created_at"),
    )


class EuForwardEvaluation(Base):
    """Frozen forward evidence for one European Handicap contract.

    ``contract_market`` records the exact executable equivalent (Double Chance,
    1X2, or AH half-line), never an interpolated synthetic price.
    """

    __tablename__ = "eu_forward_evaluations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id", ondelete="SET NULL"), nullable=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    bookmaker = Column(String, nullable=False, default="1xBet")
    selector_arm = Column(String, nullable=False, default="production_exact_equivalent_v1")
    evidence_status = Column(String, nullable=False, default="INELIGIBLE")
    side = Column(String, nullable=False)  # Home | Away
    line = Column(Float, nullable=False)   # EU line: +1, 0, -1, -2
    contract_market = Column(String, nullable=True)
    contract_line = Column(Float, nullable=True)
    model_probability = Column(Float, nullable=True)
    model_edge = Column(Float, nullable=True)
    confidence = Column(Float, nullable=True)
    is_gated = Column(Boolean, nullable=False, default=False)
    gate_reason = Column(String, nullable=True)

    entry_odds = Column(Float, nullable=True)
    entry_devig_implied_prob = Column(Float, nullable=True)
    entry_snapshot_at = Column(DateTime, nullable=True)
    entry_status = Column(String, nullable=False, default="PENDING")
    entry_debug_json = Column(JSON, nullable=True)

    closing_odds = Column(Float, nullable=True)
    closing_devig_implied_prob = Column(Float, nullable=True)
    closing_snapshot_at = Column(DateTime, nullable=True)
    closing_status = Column(String, nullable=False, default="PENDING")
    closing_debug_json = Column(JSON, nullable=True)
    clv = Column(Float, nullable=True)

    settlement_status = Column(String, nullable=False, default="PENDING")
    settlement_result = Column(String, nullable=True)  # WIN | LOSS
    profit_units = Column(Float, nullable=True)
    actual_home_score = Column(Integer, nullable=True)
    actual_away_score = Column(Integer, nullable=True)
    settled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint("side IN ('Home', 'Away')", name="ck_eu_forward_eval_side"),
        CheckConstraint("line IN (-2, -1, 0, 1)", name="ck_eu_forward_eval_line"),
        Index("ix_eu_forward_eval_match_pending", "match_id", "closing_status", "settlement_status"),
        Index("ix_eu_forward_eval_entry_status", "entry_status", "created_at"),
        Index("ix_eu_forward_eval_line_side", "line", "side"),
    )


class BttsPitFeatureSnapshot(Base):
    """Frozen, non-market BTTS features captured before kickoff.

    Feature values are written once per match.  Settlement fields are appended
    later so shadow coefficients can be fitted without re-reading mutable team
    aggregates or historical odds.
    """

    __tablename__ = "btts_pit_feature_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, unique=True)
    snapshot_at = Column(DateTime, nullable=False)
    kickoff_at = Column(DateTime, nullable=True)
    feature_version = Column(String, nullable=False)
    source_contract = Column(String, nullable=False)
    status = Column(String, nullable=False, default="VALID")
    poisson_yes = Column(Float, nullable=True)
    home_pressure = Column(Float, nullable=True)
    away_pressure = Column(Float, nullable=True)
    payload_hash = Column(String(64), nullable=True)
    debug_json = Column(JSON, nullable=True)

    outcome_yes = Column(Boolean, nullable=True)
    settlement_status = Column(String, nullable=False, default="PENDING")
    settled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    match = relationship("Match", foreign_keys=[match_id])

    __table_args__ = (
        CheckConstraint("status IN ('VALID', 'INVALID')", name="ck_btts_pit_snapshot_status"),
        CheckConstraint("settlement_status IN ('PENDING', 'SETTLED')", name="ck_btts_pit_snapshot_settlement"),
        Index("ix_btts_pit_snapshot_fit", "status", "settlement_status", "snapshot_at"),
    )


class BttsShadowModelArtifact(Base):
    """One frozen PIT-only coefficient artifact used by the BTTS shadow arm."""

    __tablename__ = "btts_shadow_model_artifacts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    arm = Column(String, nullable=False, unique=True)
    feature_version = Column(String, nullable=False)
    source_contract = Column(String, nullable=False)
    status = Column(String, nullable=False, default="FROZEN")
    n_training_samples = Column(Integer, nullable=False)
    training_snapshot_first_id = Column(Integer, nullable=False)
    training_snapshot_last_id = Column(Integer, nullable=False)
    training_cutoff_at = Column(DateTime, nullable=False)
    training_hash = Column(String(64), nullable=False)
    coefficients_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('FROZEN', 'RETIRED')", name="ck_btts_shadow_artifact_status"),
        Index("ix_btts_shadow_artifact_status", "status", "created_at"),
    )


class BacktestRun(Base):
    """Isolated, resumable Python-only historical recalculation run."""

    __tablename__ = "backtest_runs"

    id = Column(String(48), primary_key=True)
    contract_version = Column(Text, nullable=False)
    mode = Column(Text, nullable=False)  # python_only_pit_safe
    seasons_json = Column(JSON, nullable=False)
    config_hash = Column(String(64), nullable=False, index=True)
    status = Column(Text, nullable=False, default="PENDING")  # PENDING|RUNNING|PARTIAL|COMPLETE|FAILED
    requested_matches = Column(Integer, nullable=False, default=0)
    processed_matches = Column(Integer, nullable=False, default=0)
    skipped_matches = Column(Integer, nullable=False, default=0)
    error_matches = Column(Integer, nullable=False, default=0)
    aggregate_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint("length(trim(contract_version)) > 0", name="ck_backtest_runs_contract"),
        CheckConstraint("length(trim(mode)) > 0", name="ck_backtest_runs_mode"),
        Index("ix_backtest_runs_status_created", "status", "created_at"),
    )


class BacktestRunMatch(Base):
    """One immutable result (or explicit skip/error) per match in a backtest run."""

    __tablename__ = "backtest_run_matches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(48), ForeignKey("backtest_runs.id", ondelete="RESTRICT"), nullable=False)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    status = Column(Text, nullable=False)  # PROCESSED|SKIPPED|ERROR
    reason_code = Column(Text, nullable=True)
    season = Column(Text, nullable=False)
    league = Column(Text, nullable=False)
    kickoff_at = Column(DateTime, nullable=True)
    actual_home_score = Column(Integer, nullable=True)
    actual_away_score = Column(Integer, nullable=True)
    prediction_mode = Column(Text, nullable=False, default="python_only")
    result_json = Column(JSON, nullable=True)
    provenance_json = Column(JSON, nullable=True)
    runtime_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("run_id", "match_id", name="uq_backtest_run_matches_run_match"),
        CheckConstraint("status IN ('PROCESSED', 'SKIPPED', 'ERROR')", name="ck_backtest_run_matches_status"),
        Index("ix_backtest_run_matches_run_status", "run_id", "status"),
        Index("ix_backtest_run_matches_season_league", "season", "league"),
    )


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
    home_bench     = Column(Text, nullable=True)   # JSON: [{name, position, number, player_id?}] (pengganti)
    away_bench     = Column(Text, nullable=True)
    home_form      = Column(Text, nullable=True)   # JSON: ["W","D","L",...] 5-terakhir (FotMob teamForm / Sofascore)
    away_form      = Column(Text, nullable=True)
    home_manager   = Column(String, nullable=True)
    away_manager   = Column(String, nullable=True)
    h2h_data       = Column(Text, nullable=True)   # JSON: {home_wins, away_wins, draws, events:[...]}

    scraped_at = Column(DateTime, default=datetime.utcnow)

    match = relationship("Match", back_populates="lineup")


class PlayerStats(Base):
    """Statistik musim per pemain (dari WhoScored atau Sofascore)."""
    __tablename__ = "player_stats"

    id               = Column(Integer, primary_key=True, autoincrement=True)
    player_id        = Column(Integer, nullable=False)
    player_name      = Column(String, nullable=False)
    team_name        = Column(String, nullable=False)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    fotmob_team_id   = Column(String, nullable=True)
    fotmob_player_id    = Column(String, nullable=True)
    fotmob_mapping_tier = Column(String, nullable=True)  # "provider_exact" | "heuristic" | None
    league           = Column(String, nullable=True)
    season           = Column(String, nullable=True)
    source           = Column(String, default="sofascore")  # "whoscored" | "sofascore"
    position         = Column(String, nullable=True)
    age              = Column(Integer, nullable=True)

    # Summary
    appearances      = Column(Integer, nullable=True)
    minutes          = Column(Integer, nullable=True)
    goals            = Column(Float, nullable=True)
    assists          = Column(Float, nullable=True)
    yellow_cards     = Column(Float, nullable=True)
    red_cards        = Column(Float, nullable=True)
    shots_pg         = Column(Float, nullable=True)
    key_passes_pg    = Column(Float, nullable=True)
    dribbles_pg      = Column(Float, nullable=True)
    fouls_pg         = Column(Float, nullable=True)
    avg_rating       = Column(Float, nullable=True)

    # Defensive
    tackles_pg       = Column(Float, nullable=True)
    interceptions_pg = Column(Float, nullable=True)
    blocks_pg        = Column(Float, nullable=True)
    clearances_pg    = Column(Float, nullable=True)
    aerial_won_pg    = Column(Float, nullable=True)
    aerial_won_pct   = Column(Float, nullable=True)

    # Offensive
    shots_on_target_pg     = Column(Float, nullable=True)
    big_chances_created_pg = Column(Float, nullable=True)
    offsides_pg            = Column(Float, nullable=True)

    # Passing
    passes_pg        = Column(Float, nullable=True)
    pass_accuracy    = Column(Float, nullable=True)
    through_balls_pg = Column(Float, nullable=True)
    long_balls_pg    = Column(Float, nullable=True)
    cross_accuracy   = Column(Float, nullable=True)

    # xG
    xg_pg            = Column(Float, nullable=True)
    xa_pg            = Column(Float, nullable=True)
    xg_total         = Column(Float, nullable=True)
    xa_total         = Column(Float, nullable=True)
    xg_diff          = Column(Float, nullable=True)   # Goals - xG (over/underperform)
    shots_total      = Column(Integer, nullable=True)  # Total shots musim
    xg_per_shot      = Column(Float, nullable=True)
    xg_rating        = Column(Float, nullable=True)

    # Summary extras
    motm             = Column(Float, nullable=True)  # Man of the Match count
    pass_accuracy    = Column(Float, nullable=True)  # PS% overall (from Summary)

    # Offensive extras
    fouled_pg        = Column(Float, nullable=True)  # Fouls suffered per game
    dispossessed_pg  = Column(Float, nullable=True)
    turnovers_pg     = Column(Float, nullable=True)

    # Per-tab rating
    def_rating       = Column(Float, nullable=True)
    off_rating       = Column(Float, nullable=True)
    pass_rating      = Column(Float, nullable=True)

    # Home/Away split — flat (Summary)
    home_goals       = Column(Float, nullable=True)
    away_goals       = Column(Float, nullable=True)
    home_rating      = Column(Float, nullable=True)
    away_rating      = Column(Float, nullable=True)
    home_appearances = Column(Integer, nullable=True)
    away_appearances = Column(Integer, nullable=True)

    # Home/Away split — full per-tab JSON
    # {summary:{...}, defensive:{...}, offensive:{...}, passing:{...}, xg:{...}}
    home_stats       = Column(Text, nullable=True)
    away_stats       = Column(Text, nullable=True)

    # ── FotMob-specific (sumber utama PlayerStats sejak 2026-06) ──────────────
    xgot                      = Column(Float, nullable=True)   # xG on target
    npxg                      = Column(Float, nullable=True)   # non-penalty xG
    xg_against_on_pitch       = Column(Float, nullable=True)   # xG conceded saat di lapangan
    goals_conceded_on_pitch   = Column(Float, nullable=True)
    shots_on_target_total     = Column(Float, nullable=True)
    headed_shots_total        = Column(Float, nullable=True)
    chances_created_total     = Column(Float, nullable=True)
    big_chances_created_total = Column(Float, nullable=True)
    passes_total              = Column(Float, nullable=True)
    long_balls_total          = Column(Float, nullable=True)
    dribbles_total            = Column(Float, nullable=True)
    duels_won_total           = Column(Float, nullable=True)
    duels_won_pct             = Column(Float, nullable=True)
    aerials_won_total         = Column(Float, nullable=True)
    touches_total             = Column(Float, nullable=True)
    touches_opp_box_total     = Column(Float, nullable=True)
    dispossessed_total        = Column(Float, nullable=True)
    fouls_won_total           = Column(Float, nullable=True)
    defensive_actions_total   = Column(Float, nullable=True)
    blocks_total              = Column(Float, nullable=True)
    recoveries_total          = Column(Float, nullable=True)
    poss_won_final_third_total= Column(Float, nullable=True)
    fouls_total               = Column(Float, nullable=True)
    dribbled_past_total       = Column(Float, nullable=True)
    clearances_total          = Column(Float, nullable=True)
    height_cm                 = Column(Float, nullable=True)
    preferred_foot            = Column(String, nullable=True)
    market_value_eur          = Column(Float, nullable=True)
    shirt_number              = Column(Integer, nullable=True)
    # JSON mentah (ambil semua): deep stats + per-match log + info/karir/posisi
    season_stats_json         = Column(Text, nullable=True)
    recent_matches_json       = Column(Text, nullable=True)
    info_json                 = Column(Text, nullable=True)
    shotmap_json              = Column(Text, nullable=True)

    scraped_at       = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("player_id", "league", "season", "source",
                         name="uq_player_season_source"),
    )


class WhoScoredCompetition(Base):
    """WhoScored competition/season identity discovered from provider URLs/API."""
    __tablename__ = "whoscored_competitions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    league_key_internal = Column(String, nullable=False, index=True)
    country = Column(String, nullable=True)
    region_id = Column(Integer, nullable=True)
    region_name = Column(String, nullable=True)
    tournament_id = Column(Integer, nullable=True)
    tournament_name = Column(String, nullable=True)
    tournament_slug = Column(String, nullable=True)
    season_id = Column(String, nullable=True, index=True)
    season_name = Column(String, nullable=True)
    season_label = Column(String, nullable=True)
    season_label_raw = Column(String, nullable=True)
    season_key_canonical = Column(String, nullable=True, index=True)
    competition_type = Column(String, nullable=True, index=True)
    season_completeness = Column(String, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    raw_payload_excerpt = Column(Text, nullable=True)
    discovery_source = Column(String, nullable=True)
    expected_matches_mode = Column(String, nullable=True)
    fixture_count_status = Column(String, nullable=True)
    scan_status = Column(String, nullable=True)
    scan_error = Column(Text, nullable=True)
    status = Column(String, default="OK")
    discovered_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "league_key_internal", "season_id",
            name="uq_ws_comp_provider_league_season",
        ),
    )


class WhoScoredStage(Base):
    """WhoScored stage ID; team statistics endpoints are stage-scoped."""
    __tablename__ = "whoscored_stages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    league_key_internal = Column(String, nullable=False, index=True)
    season_id = Column(String, nullable=True, index=True)
    stage_id = Column(String, nullable=True, index=True)
    stage_name = Column(String, nullable=True)
    stage_slug = Column(String, nullable=True)
    region_id = Column(Integer, nullable=True)
    tournament_id = Column(Integer, nullable=True)
    competition_type = Column(String, nullable=True, index=True)
    season_completeness = Column(String, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    raw_payload_excerpt = Column(Text, nullable=True)
    discovery_source = Column(String, nullable=True)
    expected_matches_mode = Column(String, nullable=True)
    fixture_count_status = Column(String, nullable=True)
    scan_status = Column(String, nullable=True)
    scan_error = Column(Text, nullable=True)
    status = Column(String, default="OK")
    discovered_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "league_key_internal", "season_id", "stage_id",
            name="uq_ws_stage_provider_league_season_stage",
        ),
    )


class WhoScoredTeam(Base):
    """WhoScored team identity; never use team name as final primary key."""
    __tablename__ = "whoscored_teams"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    whoscored_team_id = Column(Integer, nullable=False, index=True)
    team_name = Column(String, nullable=False)
    team_slug = Column(String, nullable=True)
    team_country = Column(String, nullable=True)
    country_name = Column(String, nullable=True)
    is_national_team = Column(Boolean, nullable=True, default=False)
    confederation = Column(String, nullable=True)
    league_key_internal = Column(String, nullable=False, index=True)
    season_id = Column(String, nullable=True, index=True)
    stage_id = Column(String, nullable=True, index=True)
    canonical_team_name = Column(String, nullable=True)
    aliases = Column(Text, nullable=True)
    team_url = Column(Text, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_payload = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    raw_payload_excerpt = Column(Text, nullable=True)
    discovery_source = Column(String, nullable=True)
    scan_status = Column(String, nullable=True)
    scan_error = Column(Text, nullable=True)
    status = Column(String, default="OK")
    discovered_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "whoscored_team_id", "season_id", "stage_id",
            name="uq_ws_team_provider_team_season_stage",
        ),
    )


class WhoScoredTeamAlias(Base):
    __tablename__ = "whoscored_team_aliases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    whoscored_team_id = Column(Integer, nullable=False, index=True)
    alias = Column(String, nullable=False, index=True)
    canonical_team_name = Column(String, nullable=True)
    league_key_internal = Column(String, nullable=True, index=True)
    season_id = Column(String, nullable=True)
    stage_id = Column(String, nullable=True)
    source = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "whoscored_team_id", "alias",
            name="uq_ws_team_alias_provider_team_alias",
        ),
    )


class WhoScoredMatch(Base):
    __tablename__ = "whoscored_matches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    whoscored_match_id = Column(Integer, nullable=True, index=True)
    league_key_internal = Column(String, nullable=False, index=True)
    season_id = Column(String, nullable=True, index=True)
    stage_id = Column(String, nullable=True, index=True)
    home_team_id = Column(Integer, nullable=True)
    away_team_id = Column(Integer, nullable=True)
    home_team_name = Column(String, nullable=True)
    away_team_name = Column(String, nullable=True)
    kickoff_time = Column(DateTime, nullable=True)
    status = Column(String, nullable=True)
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    tournament_id = Column(Integer, nullable=True)
    neutral_venue = Column(Boolean, nullable=True)
    match_round = Column(String, nullable=True)
    match_group = Column(String, nullable=True)
    match_phase = Column(String, nullable=True)
    actual_1x2 = Column(String, nullable=True)
    actual_over_2_5 = Column(Boolean, nullable=True)
    actual_btts = Column(Boolean, nullable=True)
    match_url = Column(Text, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_payload = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    raw_payload_excerpt = Column(Text, nullable=True)
    discovery_source = Column(String, nullable=True)
    scan_status = Column(String, nullable=True)
    scan_error = Column(Text, nullable=True)
    discovered_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "whoscored_match_id",
            name="uq_ws_match_provider_match",
        ),
    )


class WhoScoredFieldRegistry(Base):
    __tablename__ = "whoscored_field_registry"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    stage_id = Column(String, nullable=True, index=True)
    scope = Column(String, nullable=True)
    category_group = Column(String, nullable=True)
    category_label = Column(String, nullable=True)
    category_key = Column(String, nullable=True, index=True)
    subcategory_label = Column(String, nullable=True)
    subcategory_key = Column(String, nullable=True)
    xg_mode = Column(String, nullable=True)
    rate_mode = Column(String, nullable=True)
    raw_field_name = Column(String, nullable=False)
    normalized_field_name = Column(String, nullable=False)
    metric_type = Column(String, nullable=True)
    used_by_module = Column(Boolean, default=False)
    raw_url = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    discovered_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "stage_id", "scope", "category_key", "subcategory_key",
            "xg_mode", "rate_mode", "raw_field_name",
            name="uq_ws_field_registry_identity",
        ),
    )


class WhoScoredTeamStatsRaw(Base):
    __tablename__ = "whoscored_team_stats_raw"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    cache_key = Column(String, nullable=False, index=True)
    league_key_internal = Column(String, nullable=False, index=True)
    competition_key_internal = Column(String, nullable=True, index=True)
    competition_type = Column(String, nullable=True, index=True)
    season_id = Column(String, nullable=True, index=True)
    season_key_canonical = Column(String, nullable=True, index=True)
    stage_id = Column(String, nullable=True, index=True)
    stage_name = Column(String, nullable=True)
    stage_status = Column(String, nullable=True)
    stage_coverage_type = Column(String, nullable=True)
    tournament_coverage_status = Column(String, nullable=True)
    scope = Column(String, nullable=False)
    category_group = Column(String, nullable=True)
    category_key = Column(String, nullable=True)
    subcategory_key = Column(String, nullable=True)
    xg_mode = Column(String, nullable=True)
    rate_mode = Column(String, nullable=True)
    endpoint_param_against = Column(Boolean, nullable=True)
    team_id = Column(Integer, nullable=True, index=True)
    team_name = Column(String, nullable=True)
    is_national_team = Column(Boolean, nullable=True, default=False)
    source = Column(String, default="whoscored", nullable=True)
    raw_field_name = Column(String, nullable=False)
    raw_value = Column(Float, nullable=True)
    metric_type = Column(String, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    raw_payload = Column(Text, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "cache_key", "team_id", "rate_mode", "raw_field_name",
            name="uq_ws_raw_cache_team_field",
        ),
    )


class WhoScoredTeamStatsCanonical(Base):
    __tablename__ = "whoscored_team_stats_canonical"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String, default="whoscored", nullable=False, index=True)
    cache_key = Column(String, nullable=False, index=True)
    league_key_internal = Column(String, nullable=False, index=True)
    competition_key_internal = Column(String, nullable=True, index=True)
    competition_type = Column(String, nullable=True, index=True)
    season_id = Column(String, nullable=True, index=True)
    season_key_canonical = Column(String, nullable=True, index=True)
    stage_id = Column(String, nullable=True, index=True)
    stage_name = Column(String, nullable=True)
    stage_status = Column(String, nullable=True)
    stage_coverage_type = Column(String, nullable=True)
    tournament_coverage_status = Column(String, nullable=True)
    scope = Column(String, nullable=False)
    team_id = Column(Integer, nullable=False, index=True)
    team_name = Column(String, nullable=False)
    confederation = Column(String, nullable=True)
    is_national_team = Column(Boolean, nullable=True, default=False)
    source = Column(String, default="whoscored", nullable=True)
    apps = Column(Float, nullable=True)
    stats_json = Column(Text, nullable=True)
    xg_for_total = Column(Float, nullable=True)
    xg_for_pm = Column(Float, nullable=True)
    xg_for_per_shot = Column(Float, nullable=True)
    xga_total = Column(Float, nullable=True)
    xga_pm = Column(Float, nullable=True)
    xga_per_shot = Column(Float, nullable=True)
    shots_total = Column(Float, nullable=True)
    shots_for_pm = Column(Float, nullable=True)
    shots_against_pm = Column(Float, nullable=True)
    shots_on_target_for_pm = Column(Float, nullable=True)
    key_passes_pm = Column(Float, nullable=True)
    box_shot_rate = Column(Float, nullable=True)
    long_ball_share = Column(Float, nullable=True)
    aerial_win_rate = Column(Float, nullable=True)
    short_pass_accuracy = Column(Float, nullable=True)
    dribble_success_rate = Column(Float, nullable=True)
    defensive_pressure_score = Column(Float, nullable=True)
    goals_total = Column(Float, nullable=True)
    xg_diff = Column(Float, nullable=True)
    field_completeness = Column(Float, nullable=True)
    provider_confidence = Column(Float, nullable=True)
    competition_strength_weight = Column(Float, nullable=True)
    stage_recency_weight = Column(Float, nullable=True)
    tab_availability = Column(Text, nullable=True)
    valid_apps_per_metric = Column(Text, nullable=True)
    raw_url = Column(Text, nullable=True)
    raw_request_params = Column(Text, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "provider", "league_key_internal", "season_id", "stage_id", "scope", "team_id",
            name="uq_ws_canonical_provider_league_season_stage_scope_team",
        ),
    )


class FotMobMatchLineupRaw(Base):
    __tablename__ = "fotmob_match_lineup_raw"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    fotmob_match_id = Column(Text, nullable=False, index=True)
    provider = Column(Text, nullable=False, default="fotmob")
    raw_json = Column(JSON, nullable=False)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "fotmob_match_id", name="uq_fotmob_match_lineup_raw_match"),
    )


class FotMobMatchLineup(Base):
    __tablename__ = "fotmob_match_lineups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    fotmob_match_id = Column(Text, nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    fotmob_team_id = Column(Text, nullable=False)
    team_name = Column(Text, nullable=False)
    side = Column(Text, nullable=False)
    formation = Column(Text, nullable=True)
    coach_name = Column(Text, nullable=True)
    manager_name = Column(Text, nullable=True)
    fotmob_manager_id = Column(Text, nullable=True)
    manager_profile_url = Column(Text, nullable=True)
    manager_raw_json = Column(JSON, nullable=True)
    source = Column(Text, nullable=False, default="fotmob")
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "canonical_team_id", name="uq_fotmob_match_lineups_match_team"),
    )


class FotMobMatchLineupPlayer(Base):
    __tablename__ = "fotmob_match_lineup_players"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    fotmob_match_id = Column(Text, nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    fotmob_team_id = Column(Text, nullable=False)
    fotmob_player_id = Column(Text, nullable=False, index=True)
    player_name = Column(Text, nullable=False)
    side = Column(Text, nullable=False)
    lineup_role = Column(Text, nullable=False)
    shirt_number = Column(Text, nullable=True)
    position = Column(Text, nullable=True)
    position_label = Column(Text, nullable=True)
    grid_position = Column(Text, nullable=True)
    is_captain = Column(Boolean, nullable=False, default=False)
    rating = Column(Numeric(6, 3), nullable=True)
    minutes_played = Column(Integer, nullable=True)
    raw_json = Column(JSON, nullable=True)
    source = Column(Text, nullable=False, default="fotmob")
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "fotmob_player_id", name="uq_fotmob_lineup_players_match_player"),
        Index("ix_fotmob_lineup_players_match", "match_id"),
        Index("ix_fotmob_lineup_players_team", "canonical_team_id"),
        Index("ix_fotmob_lineup_players_player", "fotmob_player_id"),
    )


class FotMobMatchPlayerStatsRaw(Base):
    __tablename__ = "fotmob_match_player_stats_raw"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    fotmob_match_id = Column(Text, nullable=False, index=True)
    provider = Column(Text, nullable=False, default="fotmob")
    raw_json = Column(JSON, nullable=False)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "fotmob_match_id", name="uq_fotmob_match_player_stats_raw_match"),
    )


class FotMobMatchPlayerStats(Base):
    __tablename__ = "fotmob_match_player_stats"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    fotmob_match_id = Column(Text, nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    fotmob_team_id = Column(Text, nullable=False)
    fotmob_player_id = Column(Text, nullable=False, index=True)
    player_name = Column(Text, nullable=False)
    side = Column(Text, nullable=False)
    minutes_played = Column(Integer, nullable=True)
    starter = Column(Boolean, nullable=True)
    substitute = Column(Boolean, nullable=True)
    position = Column(Text, nullable=True)
    position_label = Column(Text, nullable=True)
    rating = Column(Numeric(6, 3), nullable=True)
    goals = Column(Numeric(8, 3), nullable=True)
    assists = Column(Numeric(8, 3), nullable=True)
    shots = Column(Numeric(8, 3), nullable=True)
    shots_on_target = Column(Numeric(8, 3), nullable=True)
    xg = Column(Numeric(10, 5), nullable=True)
    xa = Column(Numeric(10, 5), nullable=True)
    passes = Column(Numeric(8, 3), nullable=True)
    accurate_passes = Column(Numeric(8, 3), nullable=True)
    pass_accuracy = Column(Numeric(8, 5), nullable=True)
    chances_created = Column(Numeric(8, 3), nullable=True)
    tackles = Column(Numeric(8, 3), nullable=True)
    interceptions = Column(Numeric(8, 3), nullable=True)
    clearances = Column(Numeric(8, 3), nullable=True)
    blocks = Column(Numeric(8, 3), nullable=True)
    duels_won = Column(Numeric(8, 3), nullable=True)
    duels_lost = Column(Numeric(8, 3), nullable=True)
    aerials_won = Column(Numeric(8, 3), nullable=True)
    fouls_committed = Column(Numeric(8, 3), nullable=True)
    fouls_won = Column(Numeric(8, 3), nullable=True)
    yellow_cards = Column(Numeric(8, 3), nullable=True)
    red_cards = Column(Numeric(8, 3), nullable=True)
    saves = Column(Numeric(8, 3), nullable=True)
    goals_conceded = Column(Numeric(8, 3), nullable=True)
    raw_stats_json = Column(JSON, nullable=True)
    source = Column(Text, nullable=False, default="fotmob")
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "fotmob_player_id", name="uq_fotmob_player_stats_match_player"),
        Index("ix_fotmob_player_stats_match", "match_id"),
        Index("ix_fotmob_player_stats_team", "canonical_team_id"),
        Index("ix_fotmob_player_stats_player", "fotmob_player_id"),
    )


class FifaRankingSnapshot(Base):
    __tablename__ = "fifa_ranking_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(Text, nullable=False, default="fotmob")
    ranking_type = Column(Text, nullable=False, default="men")
    source_url = Column(Text, nullable=False)
    ranking_date = Column(Date, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    raw_json = Column(JSON, nullable=True)
    status = Column(Text, nullable=False, default="SUCCESS")
    error_summary = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_fifa_ranking_snapshots_type_date", "ranking_type", "ranking_date", "scraped_at"),
    )


class FifaTeamRanking(Base):
    __tablename__ = "fifa_team_rankings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(Integer, ForeignKey("fifa_ranking_snapshots.id"), nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True, index=True)
    source = Column(Text, nullable=False, default="fotmob")
    ranking_type = Column(Text, nullable=False, default="men")
    rank = Column(Integer, nullable=False)
    previous_rank = Column(Integer, nullable=True)
    rank_change = Column(Integer, nullable=True)
    team_name = Column(Text, nullable=False)
    country_code = Column(Text, nullable=True)
    confederation = Column(Text, nullable=True)
    points = Column(Numeric(12, 4), nullable=True)
    previous_points = Column(Numeric(12, 4), nullable=True)
    fotmob_team_id = Column(Text, nullable=True)
    mapping_status = Column(Text, nullable=False, default="UNMAPPED")
    mapping_confidence = Column(Numeric(5, 4), nullable=True)
    mapping_reason = Column(Text, nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("snapshot_id", "rank", name="ux_fifa_team_rankings_snapshot_rank"),
        Index("ix_fifa_team_rankings_canonical", "canonical_team_id"),
        Index("ix_fifa_team_rankings_latest_lookup", "ranking_type", "rank"),
    )


class WhoScoredMatchContextRaw(Base):
    __tablename__ = "whoscored_match_context_raw"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    whoscored_match_id = Column(Text, nullable=False, index=True)
    whoscored_url = Column(Text, nullable=True)
    provider = Column(Text, nullable=False, default="whoscored")
    raw_html = Column(Text, nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "whoscored_match_id", name="uq_whoscored_match_context_raw_match"),
    )


class MatchRecentForm(Base):
    __tablename__ = "match_recent_form"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    provider_team_id = Column(Text, nullable=True)
    source = Column(Text, nullable=False, default="whoscored")
    context_side = Column(Text, nullable=False)
    form_order = Column(Integer, nullable=False)
    form_match_provider_id = Column(Text, nullable=True)
    form_match_date = Column(Date, nullable=True)
    competition_name = Column(Text, nullable=True)
    venue_side = Column(Text, nullable=True)
    opponent_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    opponent_provider_team_id = Column(Text, nullable=True)
    opponent_name = Column(Text, nullable=False)
    team_score = Column(Integer, nullable=True)
    opponent_score = Column(Integer, nullable=True)
    result = Column(Text, nullable=True)
    is_home = Column(Boolean, nullable=True)
    is_away = Column(Boolean, nullable=True)
    is_neutral = Column(Boolean, nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "canonical_team_id", "form_order", name="ux_match_recent_form_match_team_order"),
        Index("ix_match_recent_form_match", "match_id"),
        Index("ix_match_recent_form_team", "canonical_team_id"),
    )


class MatchPreviousMeeting(Base):
    __tablename__ = "match_previous_meetings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    source = Column(Text, nullable=False, default="whoscored")
    meeting_order = Column(Integer, nullable=False)
    meeting_provider_match_id = Column(Text, nullable=True)
    meeting_date = Column(Date, nullable=True)
    competition_name = Column(Text, nullable=True)
    home_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    away_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    home_provider_team_id = Column(Text, nullable=True)
    away_provider_team_id = Column(Text, nullable=True)
    home_team_name = Column(Text, nullable=False)
    away_team_name = Column(Text, nullable=False)
    home_score = Column(Integer, nullable=True)
    away_score = Column(Integer, nullable=True)
    venue_name = Column(Text, nullable=True)
    venue_country = Column(Text, nullable=True)
    is_neutral = Column(Boolean, nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "meeting_order", name="ux_match_previous_meetings_match_order"),
        Index("ix_match_previous_meetings_match", "match_id"),
    )


class MatchVenueContext(Base):
    __tablename__ = "match_venue_context"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, unique=True, index=True)
    source = Column(Text, nullable=False, default="whoscored")
    venue_name = Column(Text, nullable=True)
    stadium_name = Column(Text, nullable=True)
    city = Column(Text, nullable=True)
    country = Column(Text, nullable=True)
    home_country = Column(Text, nullable=True)
    away_country = Column(Text, nullable=True)
    is_neutral = Column(Boolean, nullable=True)
    neutral_reason = Column(Text, nullable=True)
    timezone = Column(Text, nullable=True)
    kickoff_local_time = Column(DateTime, nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class FotMobManagerProfile(Base):
    __tablename__ = "fotmob_manager_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    fotmob_manager_id = Column(Text, nullable=False, unique=True, index=True)
    profile_url = Column(Text, nullable=True)
    manager_name = Column(Text, nullable=False)
    nationality = Column(Text, nullable=True)
    birth_date = Column(Date, nullable=True)
    age = Column(Integer, nullable=True)
    current_team_name = Column(Text, nullable=True)
    current_fotmob_team_id = Column(Text, nullable=True)
    current_canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=True)
    preferred_formation = Column(Text, nullable=True)
    matches_managed = Column(Integer, nullable=True)
    wins = Column(Integer, nullable=True)
    draws = Column(Integer, nullable=True)
    losses = Column(Integer, nullable=True)
    win_rate = Column(Numeric(8, 5), nullable=True)
    goals_for = Column(Integer, nullable=True)
    goals_against = Column(Integer, nullable=True)
    goals_for_per_match = Column(Numeric(8, 4), nullable=True)
    goals_against_per_match = Column(Numeric(8, 4), nullable=True)
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class MatchManagerAssignment(Base):
    __tablename__ = "match_manager_assignments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Text, nullable=False, index=True)
    canonical_team_id = Column(Integer, ForeignKey("teams_canonical.id"), nullable=False, index=True)
    fotmob_team_id = Column(Text, nullable=True)
    side = Column(Text, nullable=False)
    fotmob_manager_id = Column(Text, nullable=True)
    manager_name = Column(Text, nullable=True)
    manager_profile_url = Column(Text, nullable=True)
    source = Column(Text, nullable=False, default="fotmob")
    mapping_status = Column(Text, nullable=False, default="OBSERVED_FROM_LINEUP")
    raw_json = Column(JSON, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("match_id", "canonical_team_id", name="ux_match_manager_assignment_match_team"),
        Index("ix_match_manager_assignment_manager", "fotmob_manager_id"),
    )


class AccuracyLog(Base):
    __tablename__ = "accuracy_log"

    id = Column(Integer, primary_key=True, index=True)
    prediction_id = Column(Integer, ForeignKey("predictions.id"), nullable=False)
    was_correct = Column(Boolean, nullable=True)
    checked_at = Column(DateTime, nullable=True)
    # Skor yang DIPAKAI saat verdict di atas dihitung. Ditambahkan 2026-08-07 setelah
    # ditemukan 83 baris (33 laga, Maret 2026) yang verdict-nya dihitung terhadap skor
    # **0-0 palsu** — residu bug "laga ditunda tersimpan sebagai finished 0-0". Skor
    # aslinya masuk belakangan, tapi `check_accuracy` MELEWATI prediksi yang sudah
    # punya baris log (`if existing_log: continue`) sehingga verdict basi itu permanen.
    #
    # Tanpa kolom ini, "apakah baris ini masih sahih?" TIDAK BISA dijawab: satu-satunya
    # cara lain adalah menghitung ulang dengan evaluator HARI INI, dan itu mencampur
    # dua sebab berbeda — skor yang berubah (harus diperbaiki) vs aturan evaluator yang
    # berubah (TIDAK boleh diterapkan surut ke korpus lama).
    #
    # NULL = baris legacy pra-2026-08-07 yang belum di-backfill.
    home_score_at_check = Column(Integer, nullable=True)
    away_score_at_check = Column(Integer, nullable=True)

    prediction = relationship("Prediction", back_populates="accuracy")


class PlayerModuleSnapshot(Base):
    """Snapshot player-module (Tahap 1, report-only) saat predict — utk validasi forward
    leak-free (dibanding hasil aktual setelah match). report_json = output
    compute_player_module (delta/missing/coverage/would-be-multiplier)."""
    __tablename__ = "player_module_snapshot"

    id          = Column(Integer, primary_key=True, autoincrement=True)
    match_id    = Column(Integer, nullable=False, index=True)
    report_json = Column(Text, nullable=True)
    computed_at = Column(DateTime, default=datetime.utcnow)


class AbsenceOwnershipSnapshot(Base):
    """Per-event audit of the single lambda owner selected for an absence.

    Rows are append-only prediction-run observations.  The same absence may
    legitimately appear in a later prediction run, while provider duplicates
    inside one run are collapsed before this table is written.
    """
    __tablename__ = "absence_ownership_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_run_id = Column(String, nullable=False, index=True)
    match_id = Column(Integer, nullable=False, index=True)
    team_name = Column(String, nullable=False)
    side = Column(String, nullable=False)
    absence_id = Column(String, nullable=False, index=True)
    player_id = Column(String, nullable=True)
    source = Column(String, nullable=False)
    recognized_by_legacy = Column(Boolean, nullable=False, default=False)
    recognized_by_player_module = Column(Boolean, nullable=False, default=False)
    lambda_owner = Column(String, nullable=False)
    applied_effect = Column(JSON, nullable=True)
    skipped_duplicate = Column(Boolean, nullable=False, default=False)
    audit_json = Column(JSON, nullable=False)
    computed_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "prediction_run_id", "absence_id",
            name="uq_absence_ownership_run_event",
        ),
        Index("ix_absence_ownership_match_owner", "match_id", "lambda_owner"),
    )


class AiPanelSuggestionSnapshot(Base):
    """Snapshot APPEND-ONLY saran Panel Analisis AI — bukti forward yang tak menimpa diri.

    `Match.ai_analysis` adalah SATU kolom JSON yang ditimpa setiap regenerasi, jadi
    saran pra-kickoff LENYAP begitu match dibuka ulang setelah hasilnya keluar.
    Terukur 2026-07-29: dari 53 saran tersimpan hanya 9 yang masih bisa dievaluasi
    bebas-bocor; 37 ber-`generated_at` SESUDAH kickoff. Tabel ini merekam tiap
    generasi sebagai baris baru sehingga korpus evaluasi menumpuk, bukan tergerus.

    `kickoff_at` disalin saat snapshot dibuat supaya guard point-in-time tidak
    bergantung pada baris `matches` yang bisa berubah belakangan.
    Baris ber-`generated_at >= kickoff_at` SENGAJA tetap disimpan — dibuang saat
    evaluasi, bukan saat penulisan, supaya rasio bocor-vs-bersih ikut terukur.
    """
    __tablename__ = "ai_panel_suggestion_snapshot"

    id             = Column(Integer, primary_key=True, autoincrement=True)
    match_id       = Column(Integer, nullable=False, index=True)
    signature      = Column(String(32), nullable=True)
    generated_at   = Column(DateTime, nullable=False)
    kickoff_at     = Column(DateTime, nullable=True)
    is_nt          = Column(Boolean, default=False)

    # Saran panel (None = panel menolak merekomendasikan apa pun)
    market_type    = Column(String(32), nullable=True)
    selection      = Column(String(64), nullable=True)
    odds           = Column(Float, nullable=True)
    edge_pp        = Column(Float, nullable=True)
    edge_source    = Column(String(16), nullable=True)   # pasar | baseline | None
    confidence_pct = Column(Integer, nullable=True)
    data_quality_tier = Column(String(16), nullable=True)
    data_quality_issues = Column(Text, nullable=True)  # JSON list
    auto_selected  = Column(Boolean, default=False)      # fallback deterministik, bukan pilihan LLM
    no_value       = Column(Boolean, default=False)

    # Pembanding berpasangan: best_bet pipeline pada match yang SAMA saat itu juga
    bb_market      = Column(String(32), nullable=True)
    bb_selection   = Column(String(64), nullable=True)

    created_at     = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_ai_panel_snap_match_gen", "match_id", "generated_at"),
    )


class MatchContextBriefSnapshot(Base):
    """Snapshot APPEND-ONLY context brief berita pra-match (Opsi A peta BB×AI).

    Satu baris per generasi brief. Menyimpan artikel INPUT (ber-timestamp, sudah
    PIT-filtered) dan output LLM terstruktur, supaya forward-eval bisa menilai:
    (a) coverage berita per liga, (b) apakah brief mengubah/memperbaiki Turn 1
    (kolom `used_in_prompt` = penanda arm A/B). `kickoff_at` disalin saat tulis
    (pola AiPanelSuggestionSnapshot) agar guard PIT tak bergantung baris matches.
    Baris tak pernah di-UPDATE; kegagalan LLM pun direkam (kolom `error`).
    """
    __tablename__ = "match_context_brief_snapshot"

    id              = Column(Integer, primary_key=True, autoincrement=True)
    match_id        = Column(Integer, nullable=False, index=True)
    generated_at    = Column(DateTime, nullable=False)
    kickoff_at      = Column(DateTime, nullable=True)
    league          = Column(String(64), nullable=True)
    mode            = Column(String(16), nullable=True)    # shadow | on
    model           = Column(String(64), nullable=True)

    n_articles_home = Column(Integer, default=0)
    n_articles_away = Column(Integer, default=0)
    articles_json   = Column(Text, nullable=True)          # input PIT-filtered (judul+ts+sumber)
    brief_json      = Column(Text, nullable=True)          # output LLM terstruktur
    coverage        = Column(String(16), nullable=True)    # none | thin | adequate | rich
    used_in_prompt  = Column(Boolean, default=False)       # arm marker utk A/B Turn 1
    error           = Column(Text, nullable=True)

    created_at      = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_ctx_brief_match_gen", "match_id", "generated_at"),
    )


class Turn1VoteSnapshot(Base):
    """Snapshot APPEND-ONLY distribusi vote self-consistency Turn 1 (shadow).

    KENAPA ADA: conviction Turn 1 praktis mati. Jalur logprobs empiris kolaps —
    `p_pick` ~1.0 di HAMPIR SEMUA panggilan (`conv_src=logprobs_degenerate`),
    sehingga gate yang bergantung padanya (Home-skeptic butuh `!= "lean"`,
    Scenario D) sebenarnya disetir oleh self-report keyword-matching, bukan sinyal
    terkalibrasi. Diuji 2026-08-05: membalik urutan field schema (hipotesis lama
    "analysis dulu → model sudah komit") TIDAK menolong — 0/5 non-degenerate di
    KEDUA urutan, dan reorder justru bikin pick lebih goyah (4-1 vs 5-0). Jadi
    degenerasi itu properti model, bukan tata letak schema.

    Yang TERBUKTI menghasilkan sinyal: menjalankan Turn 1 N× lalu memakai sebaran
    vote. Probe terkontrol (N=7, schema sama) menunjukkan sebarannya DISKRIMINATIF
    dan bukan noise — match sengaja-ambigu pecah (share 0.57/0.71/0.86) sementara
    match timpang bulat 1.00 di temp 0.3/0.7/1.0. Bandingkan logprobs, yang memberi
    1.0 untuk KEDUA kelas match.

    KONTRAK SHADOW — tabel ini TIDAK menyetir apa pun. Pick 1x2, confidence, gate,
    dan best-bet identik dengan sistem tanpa fitur ini; `mapped_conviction` hanya
    mencatat "conviction-nya AKAN jadi apa" supaya promosi nanti = flip toggle,
    bukan tuning ulang. `vote_share` MENTAH ikut disimpan supaya ambang apa pun
    bisa diturunkan ulang retroaktif tanpa re-run.

    PILOT n=7 (2026-08-05, prompt produksi penuh) — mengukur apakah sebarannya
    hidup di kondisi nyata, BUKAN di prompt sintetis:
        23567 0/0/10 s=1.00 | 23558 10/0/0 s=1.00 | 23559 0/1/9 s=0.90
        23564 10/0/0 s=1.00 | 22925 8/2/0  s=0.80 | 23566 10/0/0 s=1.00
        23560 0/0/10 s=1.00
    Dua hal yang HARUS dibaca dari pilot ini:
      (a) Hanya 2/7 punya sebaran. Prompt produksi (~3rb token) bikin model jauh
          lebih tegas daripada prompt probe sintetis (yang memberi 0.57-0.86).
          Sinyalnya efektif BINER (bulat vs tidak), bukan kontinu → kriteria
          "monotonisitas antar-bucket" tak akan punya granularitas; framing utama
          diubah ke biner SEBELUM pengumpulan data, bukan sesudah.
      (b) Ambiguitas statistik != ambiguitas LLM. Match 23560 p1x2 nyaris seragam
          (33.6/30.3/36.0) tapi vote BULAT 10/10; 22925 yang lebih condong (43.1)
          justru pecah 8/2. Jadi `vote_share` TIDAK redundan dengan ketidakpastian
          Poisson — itu alasan fitur ini layak diuji, sekaligus alasan ia tak bisa
          diprediksi dari p1x2 yang sudah ada.
    7 baris pilot ini ikut masuk korpus (prediksi produksi nyata); pengaruhnya ke
    desain kriteria diakui di sini supaya kontaminasi pre-registration-nya terlihat,
    bukan disembunyikan — 7/300 dinilai dapat diabaikan.

    KRITERIA PROMOSI (PRE-REGISTERED 2026-08-05, ditulis SEBELUM korpus terkumpul —
    menetapkan ambang sesudah melihat hasil itu persis cara gerbang `promote_ready`
    context_brief dulu melapor "SIAP" atas korpus yang mayoritas karangan):
      1. n >= 300 prediksi terevaluasi, DAN >= 60 di antaranya non-bulat
         (share < 1.0). Syarat kedua esensial: dari pilot, ~29% match punya sebaran,
         jadi n=300 total memberi ~85 baris informatif. Tanpa syarat ini, korpus bisa
         mencapai 300 sambil nyaris seluruhnya share=1.0 — dan gerbangnya akan lolos
         atas dasar data yang tak punya daya beda sama sekali.
      2. UTAMA, head-to-head berpasangan: `vote_share` harus MENGALAHKAN
         `canonical_conviction` (self-report) dalam membedakan pick benar vs salah
         DI MATCH YANG SAMA. "Berkorelasi dengan kebenaran" saja TIDAK cukup — kalau
         self-report sama bagusnya, 10 panggilan/prediksi dibayar untuk nol perbaikan.
      3. Uji utama BINER (menyesuaikan temuan pilot (a)): hit-rate pick pada match
         vote-BULAT vs vote-PECAH, selisihnya dengan CI yang tidak memuat nol.
         Monotonisitas antar-bucket share hanya dinilai sebagai sekunder, dan hanya
         bila baris non-bulat >= 150 (sebelum itu bucket-nya terlalu tipis).
      4. Gagal = hasil yang SAH → `TURN1_VOTE_SHADOW=off`, dicatat sebagai temuan
         (preseden: A2 context_brief yang berakhir "tidak promote").

    `kickoff_at` disalin saat tulis (pola AiPanelSuggestionSnapshot) agar guard PIT
    tak bergantung baris `matches` yang bisa berubah. Baris tak pernah di-UPDATE;
    kegagalan sampling pun direkam (kolom `error`) supaya rasio sukses ikut terukur.
    """
    __tablename__ = "turn1_vote_snapshot"

    id                    = Column(Integer, primary_key=True, autoincrement=True)
    match_id              = Column(Integer, nullable=False, index=True)
    generated_at          = Column(DateTime, nullable=False)
    kickoff_at            = Column(DateTime, nullable=True)
    league                = Column(String(64), nullable=True)
    mode                  = Column(String(16), nullable=True)   # shadow | on
    model                 = Column(String(64), nullable=True)

    # Parameter sampling — DISIMPAN PER BARIS, bukan diasumsikan konstan: kalau N
    # atau temperature diubah kelak, korpus lama tetap bisa dipisahkan (disiplin
    # cutover yang berulang kali jadi masalah di repo ini).
    n_samples             = Column(Integer, default=0)
    temperature           = Column(Float, nullable=True)
    n_failed              = Column(Integer, default=0)          # sampel yang error/tak terparse

    # Pick kanonik = jalur produksi (temp 0.1) yang TIDAK disentuh fitur ini.
    canonical_pick        = Column(String(8), nullable=True)     # Home | Draw | Away
    canonical_conviction  = Column(String(16), nullable=True)    # incumbent (self-report/logprobs)
    canonical_conv_src    = Column(String(24), nullable=True)

    vote_home             = Column(Integer, default=0)
    vote_draw             = Column(Integer, default=0)
    vote_away             = Column(Integer, default=0)
    # Proporsi sampel yang SEPAKAT dgn canonical_pick (bukan share pemenang vote) —
    # ini ukuran ketidakpastian untuk pick yang benar-benar dipakai produksi.
    vote_share            = Column(Float, nullable=True)
    mapped_conviction     = Column(String(16), nullable=True)    # shadow-only, tak menyetir gate

    error                 = Column(Text, nullable=True)
    created_at            = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_turn1_vote_match_gen", "match_id", "generated_at"),
    )


class LLMRuntimeAuditSnapshot(Base):
    """Append-only operational provenance for a canonical DeepSeek Turn 1 call."""
    __tablename__ = "llm_runtime_audit_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    generated_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    league = Column(String(128), nullable=True)
    model = Column(String(128), nullable=True)
    policy_version = Column(String(64), nullable=False)
    prompt_version = Column(String(64), nullable=False)
    schema_version = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)
    detail = Column(Text, nullable=True)
    input_fingerprint = Column(String(64), nullable=True)
    attempt = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    runtime_json = Column(JSON, nullable=True)
    # Case 5 binds reliability metrics to the same exact treatment identity as
    # predictive/economic evidence; legacy rows remain explicitly unbound.
    treatment_identity_json = Column(JSON, nullable=True)


class LLMPolicyCounterfactualSnapshot(Base):
    """Frozen paired 1X2 policy evidence; never used as a production fallback."""
    __tablename__ = "llm_policy_counterfactual_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    generated_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    league = Column(String(128), nullable=True)
    policy_version = Column(String(64), nullable=False)
    model = Column(String(128), nullable=True)
    eligible = Column(Boolean, nullable=False, default=False)
    exclusion_reason = Column(String(128), nullable=True)
    baseline_json = Column(JSON, nullable=False)
    deepseek_json = Column(JSON, nullable=False)
    # v2 bounded-policy provenance.  Existing baseline/deepseek columns remain
    # populated for backward-compatible reports; these make the legacy output,
    # Python base, and bounded candidate independently reconstructable.
    legacy_json = Column(JSON, nullable=True)
    bounded_json = Column(JSON, nullable=True)
    mode = Column(String(16), nullable=True)
    production_arm = Column(String(32), nullable=True)
    canary_assigned = Column(Boolean, nullable=True)
    treatment_identity_json = Column(JSON, nullable=True)
    integrity_json = Column(JSON, nullable=True)
    evidence_context_json = Column(JSON, nullable=True)
    entry_odds = Column(Float, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_llm_counterfactual_match_policy", "match_id", "policy_version"),
    )


class LLMMarketCandidateSnapshot(Base):
    """Append-only exact AH/O-U candidate assessment; shadow-only by default."""
    __tablename__ = "llm_market_candidate_snapshots"
    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    candidate_id = Column(String(64), nullable=False, index=True)
    market = Column(String(32), nullable=False)
    candidate_json = Column(JSON, nullable=False)
    evidence_snapshot_json = Column(JSON, nullable=True)
    assessment_json = Column(JSON, nullable=False)
    validation_status = Column(String(64), nullable=False)
    treatment_identity_json = Column(JSON, nullable=True)


class PaperTradingExperimentSnapshot(Base):
    """Immutable control/treatment record for the PAPER_TRADING-only arm.

    This table is deliberately separate from ``predictions`` and ``best_bet``:
    the published row remains the Python control, while this record holds a
    hypothetical treatment result that can be settled and evaluated later.
    """
    __tablename__ = "paper_trading_experiment_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(String(64), nullable=False, unique=True, index=True)
    prediction_id = Column(String(128), nullable=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    treatment_id = Column(String(64), nullable=False, index=True)
    source_evidence_treatment_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    status = Column(String(64), nullable=False)
    real_money_execution = Column(Boolean, nullable=False, default=False)
    control_json = Column(JSON, nullable=False)
    treatment_json = Column(JSON, nullable=False)
    integrity_json = Column(JSON, nullable=False)
    settlement_json = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_paper_trading_treatment_created", "treatment_id", "created_at"),
        CheckConstraint("real_money_execution = 0", name="ck_paper_trading_no_real_money_execution"),
    )


class LLMProductionCanarySnapshot(Base):
    """Immutable control/treatment ledger for production early canary.

    It records prediction influence only.  The execution flag is constrained
    false and there is no relationship to a bookmaker/account/payment object.
    """
    __tablename__ = "llm_production_canary_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(String(64), nullable=False, unique=True, index=True)
    observation_id = Column(String(64), nullable=True)
    assignment_id = Column(String(64), nullable=True)
    prediction_id = Column(String(128), nullable=True, index=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    treatment_id = Column(String(64), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    kickoff_at = Column(DateTime, nullable=True)
    assigned_arm = Column(String(16), nullable=False)
    assignment_version = Column(String(64), nullable=False)
    assignment_salt = Column(String(128), nullable=False)
    assignment_hash = Column(String(64), nullable=False)
    assignment_bucket = Column(Integer, nullable=True)
    status = Column(String(64), nullable=False)
    llm_effect = Column(String(64), nullable=False, default="NONE")
    fallback_reason = Column(String(128), nullable=True)
    real_money_execution = Column(Boolean, nullable=False, default=False)
    control_json = Column(JSON, nullable=False)
    treatment_json = Column(JSON, nullable=True)
    integrity_json = Column(JSON, nullable=False)
    settlement_json = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_llm_production_canary_treatment_created", "treatment_id", "created_at"),
        Index("ix_llm_production_canary_assignment", "assignment_version", "assigned_arm"),
        Index("ux_llm_production_canary_observation_id", "observation_id", unique=True,
              sqlite_where=text("observation_id IS NOT NULL")),
        Index("ix_llm_production_canary_assignment_id", "assignment_id"),
        CheckConstraint("real_money_execution = 0", name="ck_llm_production_canary_no_execution"),
    )


class LLMV32ShadowObservation(Base):
    """One idempotent V3.2-512 research observation for one prediction run.

    Assignment and production output deliberately do not participate in the
    identity.  A retry of the same prediction run is idempotent, while a later
    prediction of the same match remains a new technical observation.
    """
    __tablename__ = "llm_v32_shadow_observations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    observation_id = Column(String(64), nullable=False, unique=True, index=True)
    prediction_id = Column(String(128), nullable=False, index=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False, index=True)
    treatment_id = Column(String(64), nullable=False, index=True)
    collection_version = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    completed_at = Column(DateTime, nullable=True)

    evidence_snapshot_id = Column(String(64), nullable=True, index=True)
    evidence_snapshot_hash = Column(String(64), nullable=True)
    eligible = Column(Boolean, nullable=False, default=False)
    skip_reason = Column(String(128), nullable=True)
    status = Column(String(64), nullable=False, default="STARTED")
    finish_reason = Column(String(64), nullable=True)

    production_assignment = Column(String(16), nullable=False, default="CONTROL")
    production_effect = Column(String(16), nullable=False, default="NONE")
    shadow_only = Column(Boolean, nullable=False, default=True)

    assessment = Column(String(32), nullable=True)
    target_outcome = Column(String(16), nullable=True)
    claim_count = Column(Integer, nullable=True)
    schema_valid = Column(Boolean, nullable=True)
    semantic_valid = Column(Boolean, nullable=True)
    evidence_valid = Column(Boolean, nullable=True)
    pit_valid = Column(Boolean, nullable=True)
    odds_leakage = Column(Boolean, nullable=True)
    response_hash = Column(String(64), nullable=True, index=True)

    completion_tokens = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    provider = Column(String(64), nullable=True)
    model = Column(String(128), nullable=True)
    model_fingerprint = Column(String(128), nullable=True)
    physical_max_tokens = Column(Integer, nullable=False, default=512)

    evidence_json = Column(JSON, nullable=True)
    claims_json = Column(JSON, nullable=True)
    provider_runtime_json = Column(JSON, nullable=True)
    v2_pair_json = Column(JSON, nullable=True)
    error_detail = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_llm_v32_shadow_treatment_created", "treatment_id", "created_at"),
        Index("ix_llm_v32_shadow_treatment_match", "treatment_id", "match_id"),
        CheckConstraint("production_effect = 'NONE'", name="ck_llm_v32_shadow_no_production_effect"),
        CheckConstraint("shadow_only = 1", name="ck_llm_v32_shadow_only"),
    )


class EvaluationTreatment(Base):
    """Canonical Case 5 treatment registry.

    A row is an immutable identity plus a separately controlled rollout state.
    It never scores a prediction; the runtime adapter only uses it as a
    fail-closed authorization check after explicit human action.
    """
    __tablename__ = "evaluation_treatments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    treatment_id = Column(String(64), nullable=False, unique=True, index=True)
    identity_json = Column(JSON, nullable=False)
    state = Column(String(32), nullable=False, default="SHADOW")
    approved_treatment_id = Column(String(64), nullable=True)
    kill_switch_active = Column(Boolean, nullable=False, default=False)
    kill_switch_reason = Column(Text, nullable=True)
    state_reason = Column(Text, nullable=True)
    scientific_evaluation_status = Column(String(32), nullable=True)
    promotion_decision = Column(String(48), nullable=False, default="NO_CHANGE")
    early_promotion_risk_label = Column(String(64), nullable=True)
    governance_policy_version = Column(String(64), nullable=True)
    canary_assignment_json = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "state IN ('SHADOW','ELIGIBLE_FOR_REVIEW','CANARY_APPROVED','CANARY','FULL_APPROVED','FULL','REVALIDATION_REQUIRED')",
            name="ck_evaluation_treatments_state",
        ),
        Index("ix_evaluation_treatments_state", "state", "updated_at"),
    )


class TreatmentPromotionDecision(Base):
    """Append-only Case 5 evaluation, review, rejection, and kill-switch log."""
    __tablename__ = "treatment_promotion_decisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    treatment_id = Column(String(64), nullable=False, index=True)
    event_type = Column(String(32), nullable=False)  # EVALUATION | TRANSITION | KILL_SWITCH | REVERSION
    evaluation_window_json = Column(JSON, nullable=True)
    sample_count = Column(Integer, nullable=True)
    metrics_snapshot_json = Column(JSON, nullable=True)
    threshold_config_version = Column(String(64), nullable=True)
    governance_policy_version = Column(String(64), nullable=True)
    decision = Column(String(48), nullable=False)
    scientific_evaluation_status = Column(String(32), nullable=True)
    promotion_decision = Column(String(48), nullable=True)
    previous_state = Column(String(32), nullable=True)
    new_state = Column(String(32), nullable=True)
    operator_override = Column(Boolean, nullable=False, default=False)
    hard_blocker_check_json = Column(JSON, nullable=True)
    acknowledgement_json = Column(JSON, nullable=True)
    metrics_snapshot_hash = Column(String(64), nullable=True)
    risk_label = Column(String(64), nullable=True)
    actor = Column(String(128), nullable=True)
    manual_approval = Column(Boolean, nullable=False, default=False)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)

    __table_args__ = (
        Index("ix_treatment_promotion_decisions_treatment_time", "treatment_id", "created_at"),
    )


# Promotion/rejection/override evidence is governance history, not mutable
# application state. Protect fresh databases at both ORM and SQLite levels;
# ``init_db`` installs equivalent triggers for existing databases below.
_sa_event.listen(TreatmentPromotionDecision, "before_update", _reject_snapshot_mutation)
_sa_event.listen(TreatmentPromotionDecision, "before_delete", _reject_snapshot_mutation)
_sa_event.listen(
    TreatmentPromotionDecision.__table__,
    "after_create",
    _install_append_only_triggers,
)


class LLMProviderAttemptAudit(Base):
    """Case 6 append-only audit for one physical provider/HTTP attempt."""
    __tablename__ = "llm_provider_attempt_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    attempt_id = Column(String(64), nullable=False, unique=True, index=True)
    logical_call_id = Column(String(160), nullable=False, index=True)
    prediction_id = Column(String(128), nullable=True, index=True)
    match_id = Column(Integer, nullable=True, index=True)
    treatment_id = Column(String(64), nullable=True, index=True)
    purpose = Column(String(64), nullable=False, index=True)
    provider = Column(String(64), nullable=True)
    requested_model = Column(String(128), nullable=True)
    actual_model = Column(String(128), nullable=True)
    model_fingerprint = Column(String(128), nullable=True)
    started_at = Column(DateTime, nullable=False, index=True)
    completed_at = Column(DateTime, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    status = Column(String(64), nullable=False)
    http_status = Column(Integer, nullable=True)
    input_tokens = Column(Integer, nullable=True)
    output_tokens = Column(Integer, nullable=True)
    reasoning_tokens = Column(Integer, nullable=True)
    cached_input_tokens = Column(Integer, nullable=True)
    cache_hit = Column(Boolean, nullable=True)
    estimated_cost = Column(Float, nullable=True)
    currency = Column(String(8), nullable=False, default="USD")
    pricing_version = Column(String(64), nullable=True)
    pricing_status = Column(String(64), nullable=True)
    retry_index = Column(Integer, nullable=False, default=0)
    error_class = Column(String(64), nullable=True)
    metadata_json = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_llm_attempt_treatment_purpose", "treatment_id", "purpose", "started_at"),
    )


class LLMLogicalCallAudit(Base):
    """Case 6 aggregate for a logical intent and its physical attempts."""
    __tablename__ = "llm_logical_call_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    logical_call_id = Column(String(160), nullable=False, unique=True, index=True)
    prediction_id = Column(String(128), nullable=True, index=True)
    match_id = Column(Integer, nullable=True, index=True)
    treatment_id = Column(String(64), nullable=True, index=True)
    purpose = Column(String(64), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    total_attempts = Column(Integer, nullable=False, default=0)
    retry_count = Column(Integer, nullable=False, default=0)
    total_latency_ms = Column(Integer, nullable=True)
    end_to_end_latency_ms = Column(Integer, nullable=True)
    total_input_tokens = Column(Integer, nullable=True)
    total_output_tokens = Column(Integer, nullable=True)
    total_reasoning_tokens = Column(Integer, nullable=True)
    total_estimated_cost = Column(Float, nullable=True)
    final_status = Column(String(64), nullable=False)
    budget_outcome = Column(String(64), nullable=True)
    metadata_json = Column(JSON, nullable=True)


class LLMPredictionObservabilityAudit(Base):
    """Case 6 append-only prediction lifecycle aggregate; not a decision input."""
    __tablename__ = "llm_prediction_observability_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    prediction_id = Column(String(128), nullable=False, unique=True, index=True)
    match_id = Column(Integer, nullable=True, index=True)
    treatment_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    total_logical_calls = Column(Integer, nullable=False, default=0)
    total_provider_attempts = Column(Integer, nullable=False, default=0)
    total_input_tokens = Column(Integer, nullable=True)
    total_output_tokens = Column(Integer, nullable=True)
    total_reasoning_tokens = Column(Integer, nullable=True)
    total_estimated_cost = Column(Float, nullable=True)
    llm_wall_clock_ms = Column(Integer, nullable=True)
    provider_failures = Column(Integer, nullable=False, default=0)
    schema_failures = Column(Integer, nullable=False, default=0)
    evidence_failures = Column(Integer, nullable=False, default=0)
    budget_skips = Column(Integer, nullable=False, default=0)
    probe_skips = Column(Integer, nullable=False, default=0)
    deferred_operations = Column(Integer, nullable=False, default=0)
    cost_soft_limit_exceeded = Column(Boolean, nullable=False, default=False)
    aggregate_json = Column(JSON, nullable=True)


class DeploymentComplianceAudit(Base):
    """Append-only Case 7 scope/terms/approval decision snapshot."""
    __tablename__ = "deployment_compliance_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    deployment_scope = Column(String(64), nullable=False, index=True)
    jurisdiction = Column(String(64), nullable=True)
    provider = Column(String(64), nullable=False)
    provider_terms_version = Column(String(128), nullable=True)
    internal_policy_version = Column(String(128), nullable=True)
    approval_id = Column(String(128), nullable=True)
    disclosure_version = Column(String(128), nullable=True)
    public_branding_mode = Column(String(64), nullable=True)
    execution_capability_status = Column(String(64), nullable=True)
    deepseek_policy_effect_allowed = Column(Boolean, nullable=False, default=False)
    statuses_json = Column(JSON, nullable=False)
    treatment_id = Column(String(64), nullable=True, index=True)


class ForwardEvalSnapshot(Base):
    """Dual-snapshot forward evaluation for WhoScored candidate vs production.

    Two rows per predict call (when WHOSCORED_CANDIDATE_SHADOW_ENABLED=true):
      snapshot_type = "production_current"   — actual production lambdas + probs
      snapshot_type = "whoscored_candidate"  — WhoScored-adjusted lambdas + probs

    Validity labels (set at compute time):
      FORWARD_VALID_WHOSCORED_CANDIDATE  — pre-kickoff + WhoScored data available
      BACKFILL_DIAGNOSTIC_ONLY           — post-kickoff (no CLV)
      WS_DATA_UNAVAILABLE                — WhoScored canonical stats not found in ws_cache
      FORWARD_INVALID_LAMBDA_PROB_MISMATCH — legacy row excluded from metrics

    Close snapshot labels (updated after match / by close-batch endpoint):
      CLOSE_SNAPSHOT_MISSING             — no odds_at_close captured
      CLOSE_SNAPSHOT_VALID               — odds_at_close available for CLV comparison

    Eval columns (filled by POST /api/eval/forward-eval/evaluate):
      log_loss_1x2, brier_1x2, hit_1x2 — per-market outcome evaluation
    """
    __tablename__ = "forward_eval_snapshots"

    id              = Column(Integer, primary_key=True, autoincrement=True)
    match_id        = Column(Integer, nullable=False, index=True)
    snapshot_type   = Column(String, nullable=False)   # production_current | whoscored_candidate
    provider        = Column(String, nullable=True)    # production | whoscored
    source          = Column(String, nullable=True)    # ws_cache / prediction_service
    computed_at     = Column(DateTime, default=datetime.utcnow)
    kickoff_time    = Column(DateTime, nullable=True)
    validity_label  = Column(String, nullable=True)
    close_snapshot_status = Column(String, nullable=True)  # MISSING | VALID (updated later)

    # Lambda represented by the persisted ensemble probabilities.  Diagnostic
    # pre-ensemble lambda is retained only in guard_debug.
    lambda_home     = Column(Float, nullable=True)
    lambda_away     = Column(Float, nullable=True)

    # Ensemble output probabilities (1x2)
    prob_home       = Column(Float, nullable=True)
    prob_draw       = Column(Float, nullable=True)
    prob_away       = Column(Float, nullable=True)

    # Ensemble output probabilities (total / btts)
    prob_over25     = Column(Float, nullable=True)
    prob_btts_yes   = Column(Float, nullable=True)

    # Production market picks (same for both snapshots — candidate probs only change lambda)
    pick_1x2        = Column(String, nullable=True)
    conf_1x2        = Column(Float, nullable=True)
    pick_ah         = Column(String, nullable=True)
    conf_ah         = Column(Float, nullable=True)
    pick_ou         = Column(String, nullable=True)
    conf_ou         = Column(Float, nullable=True)
    pick_btts       = Column(String, nullable=True)
    conf_btts       = Column(Float, nullable=True)

    # WhoScored features used in candidate (candidate only; None for production)
    ws_shots_home       = Column(Float, nullable=True)
    ws_shots_away       = Column(Float, nullable=True)
    ws_dps_home         = Column(Float, nullable=True)
    ws_dps_away         = Column(Float, nullable=True)
    ws_league_avg_shots = Column(Float, nullable=True)
    ws_blend_alpha      = Column(Float, nullable=True)
    ws_field_completeness_home = Column(Float, nullable=True)
    ws_field_completeness_away = Column(Float, nullable=True)

    # Debug / guard output (JSON blob)
    guard_debug     = Column(Text, nullable=True)

    # Outcome (filled after match finishes — filled by evaluate endpoint)
    outcome_home_goals = Column(Integer, nullable=True)
    outcome_away_goals = Column(Integer, nullable=True)
    outcome_result     = Column(String, nullable=True)  # home_win | draw | away_win

    # Eval scores (filled by evaluate endpoint)
    log_loss_1x2    = Column(Float, nullable=True)
    brier_1x2       = Column(Float, nullable=True)
    hit_1x2         = Column(Boolean, nullable=True)    # did top pick match outcome?
    log_loss_ou     = Column(Float, nullable=True)
    brier_ou        = Column(Float, nullable=True)
    hit_ou          = Column(Boolean, nullable=True)
    evaluated_at    = Column(DateTime, nullable=True)


class ScrapeJob(Base):
    __tablename__ = "scrape_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_type = Column(Text, nullable=False)
    scope_type = Column(Text, nullable=True)
    scope_key = Column(Text, nullable=True)
    mode = Column(Text, nullable=False, default="missing_only")
    status = Column(Text, nullable=False, default="QUEUED")

    total_items = Column(Integer, nullable=False, default=0)
    processed_items = Column(Integer, nullable=False, default=0)
    success_count = Column(Integer, nullable=False, default=0)
    failed_count = Column(Integer, nullable=False, default=0)
    skipped_count = Column(Integer, nullable=False, default=0)

    payload_json = Column(JSON, nullable=True)
    result_json = Column(JSON, nullable=True)
    error_summary = Column(Text, nullable=True)
    worker_id = Column(Text, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_scrape_jobs_status", "status"),
        Index("ix_scrape_jobs_type_scope", "job_type", "scope_type", "scope_key"),
        Index("ix_scrape_jobs_created_at", "created_at"),
        Index(
            "ux_scrape_jobs_active_sofascore_provider",
            "job_type",
            unique=True,
            sqlite_where=text(
                "job_type = 'TEAM_STATS' AND scope_type = 'all' "
                "AND scope_key LIKE 'sofascore-tier-%' "
                "AND status IN ('QUEUED', 'RUNNING')"
            ),
        ),
        Index(
            "ux_scrape_jobs_active_espn_all",
            "job_type",
            unique=True,
            sqlite_where=text(
                "job_type = 'ESPN_ALL' AND scope_type = 'all' "
                "AND scope_key = 'espn-all' "
                "AND status IN ('QUEUED', 'RUNNING')"
            ),
        ),
        Index(
            "ux_scrape_jobs_active_tier_a_whoscored",
            "job_type",
            unique=True,
            sqlite_where=text(
                "job_type = 'TIER_A_TEAM_STATS' "
                "AND status IN ('QUEUED', 'RUNNING')"
            ),
        ),
    )


class BestBetDecisionSnapshot(Base):
    """Append-only economic Best Bet decision and shadow diagnostics.

    ``Match.best_bet`` is a mutable UI cache. This ledger is the immutable
    point-in-time record used to compare legacy and robust-EV selector arms.
    """
    __tablename__ = "best_bet_decision_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    match_id = Column(Integer, ForeignKey("matches.id", ondelete="RESTRICT"), nullable=False)
    decision_id = Column(String, nullable=False, unique=True)
    selector_arm = Column(String, nullable=False, default="legacy")
    policy_version = Column(String, nullable=False, default="robust_ev_v1")
    feature_version = Column(String, nullable=True)
    computed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    kickoff_at = Column(DateTime, nullable=True)
    selection_status = Column(String, nullable=False, default="NO_BET")
    active_contract_key = Column(String, nullable=True)
    active_market = Column(String, nullable=True)
    active_selection = Column(String, nullable=True)
    active_line = Column(Float, nullable=True)
    active_odds = Column(Float, nullable=True)
    quote_source = Column(String, nullable=True)
    model_probability = Column(Float, nullable=True)
    calibrated_probability = Column(Float, nullable=True)
    robust_probability = Column(Float, nullable=True)
    implied_probability = Column(Float, nullable=True)
    expected_value = Column(Float, nullable=True)
    robust_expected_value = Column(Float, nullable=True)
    candidate_payload = Column(JSON, nullable=True)
    legacy_candidate_payload = Column(JSON, nullable=True)
    settlement_status = Column(String, nullable=False, default="PENDING")
    profit_units = Column(Float, nullable=True)
    closing_odds = Column(Float, nullable=True)
    clv = Column(Float, nullable=True)
    evaluated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    match = relationship("Match", foreign_keys=[match_id])

    __table_args__ = (
        Index("ix_best_bet_snapshot_match", "match_id", "computed_at"),
        Index("ix_best_bet_snapshot_arm_status", "selector_arm", "selection_status"),
    )


class GraphForwardEvalSnapshot(Base):
    """PIT (point-in-time) prematch snapshot for graph shadow forward evaluation.

    snapshot_at MUST be < kickoff_at (enforced in code, marked POST_KICKOFF_BLOCKED if violated).
    Multiple snapshots per match are allowed (T_48H, T_24H, T_12H, T_6H, T_1H, T_30M, T_CURRENT).
    Duplicate labels are blocked by default (use force=True to create additional rows).

    Never writes to Prediction, AccuracyLog, or Match tables.
    used_for_final_prediction=False always.
    """
    __tablename__ = "graph_forward_eval_snapshots"

    id                      = Column(Integer, primary_key=True, autoincrement=True)
    match_id                = Column(Integer, nullable=False, index=True)
    fixture                 = Column(String, nullable=True)
    kickoff_at              = Column(DateTime, nullable=True)
    snapshot_at             = Column(DateTime, nullable=False)
    snapshot_label          = Column(String, nullable=False, default="T_CURRENT")
    is_pre_kickoff          = Column(Boolean, nullable=False, default=True)
    minutes_before_kickoff  = Column(Integer, nullable=True)
    odds_bookmaker          = Column(String, nullable=True, default="1xBet")
    feature_snapshot_json   = Column(Text, nullable=True)   # home_stats, away_stats only
    legacy_lambda_json      = Column(Text, nullable=True)   # {"home": x, "away": y}
    graph_shadow_lambda_json = Column(Text, nullable=True)  # {"home": x, "away": y}
    legacy_probs_json       = Column(Text, nullable=True)   # {home_win, draw, away_win}
    shadow_probs_json       = Column(Text, nullable=True)   # {home_win, draw, away_win}
    odds_snapshot_json      = Column(Text, nullable=True)   # 1xBet implied at snapshot time
    lambda_trace_json       = Column(Text, nullable=True)   # full lambda_trace output
    dataset_reliability_json = Column(Text, nullable=True)  # reliability per group
    graph_audit_json        = Column(Text, nullable=True)   # hard failure count, warnings
    lambda_warnings_json    = Column(Text, nullable=True)   # warnings from compute_legacy_lambda
    forced                  = Column(Boolean, nullable=False, default=False)  # True if --force
    created_at              = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_gfe_snap_match_id", "match_id"),
        Index("ix_gfe_snap_label", "match_id", "snapshot_label"),
    )


class GraphForwardEvalResult(Base):
    """Match result ingested after the match finishes.

    Separate from feature_snapshot_json — update_forward_eval_results.py writes here
    and NEVER touches feature_snapshot_json.
    result_source: espn_db | manual | espn_api
    """
    __tablename__ = "graph_forward_eval_results"

    match_id        = Column(Integer, primary_key=True)  # one row per match
    home_score      = Column(Integer, nullable=True)
    away_score      = Column(Integer, nullable=True)
    result_1x2      = Column(String, nullable=True)   # home_win | draw | away_win
    total_goals     = Column(Integer, nullable=True)
    btts_result     = Column(Boolean, nullable=True)
    finished_at     = Column(DateTime, nullable=True)
    result_source   = Column(String, nullable=True)
    updated_at      = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class GraphShadowCandidateEvidence(Base):
    """Forward evidence ledger for shadow_v2_pit_candidate_v1 (Phase 27).

    Shadow-only forward-tracking table.
    NEVER touches Prediction or Match.best_bet.
    uses_llm / production_allowed / used_for_final_prediction are always False.
    Frozen pre-kickoff (snapshot_mode=FORWARD); CLV + result filled later.
    Duplicate guard: application-level check on (candidate_id, match_id, market, selection, line).
    """
    __tablename__ = "shadow_candidate_evidence"

    id                       = Column(Integer, primary_key=True, autoincrement=True)
    candidate_id             = Column(String, nullable=False, index=True)
    match_id                 = Column(Integer, nullable=False, index=True)
    fixture                  = Column(String, nullable=True)
    competition_scope        = Column(String, nullable=True)
    kickoff_at               = Column(DateTime, nullable=True)

    snapshot_at              = Column(DateTime, nullable=True)
    snapshot_mode            = Column(String, nullable=False, default="FORWARD")
    bookmaker                = Column(String, nullable=False, default="1xBet")
    market                   = Column(String, nullable=False)
    selection                = Column(String, nullable=False)
    line                     = Column(Float, nullable=True)

    raw_odds                 = Column(Float, nullable=True)
    devig_implied_prob       = Column(Float, nullable=True)
    model_prob               = Column(Float, nullable=True)
    edge                     = Column(Float, nullable=True)
    required_edge            = Column(Float, nullable=True)
    passes_threshold         = Column(Boolean, nullable=True)

    lambda_home              = Column(Float, nullable=True)
    lambda_away              = Column(Float, nullable=True)
    lambda_total             = Column(Float, nullable=True)
    lambda_source            = Column(String, nullable=True)
    dc_applied               = Column(Boolean, nullable=True)
    opponent_adjustment_applied = Column(Boolean, nullable=True)

    probability_engine       = Column(String, nullable=True)
    market_selector          = Column(String, nullable=True)
    decision_contract        = Column(String, nullable=True)
    uses_llm                 = Column(Boolean, nullable=False, default=False)
    use_pit_lambda           = Column(Boolean, nullable=False, default=True)
    calibration              = Column(String, nullable=True)

    thesis_id                = Column(String, nullable=True)
    is_primary_thesis        = Column(Boolean, nullable=False, default=True)
    quote_bound              = Column(Boolean, nullable=False, default=True)

    closing_odds             = Column(Float, nullable=True)
    closing_snapshot_at      = Column(DateTime, nullable=True)
    closing_devig_implied_prob = Column(Float, nullable=True)
    clv                      = Column(Float, nullable=True)
    clv_status               = Column(String, nullable=True)

    actual_result            = Column(String, nullable=True)   # H / D / A
    market_result            = Column(String, nullable=True)   # WIN/LOSS/PUSH/VOID/UNKNOWN
    settlement_status        = Column(String, nullable=True)   # pending/settled/void

    excluded_from_metrics    = Column(Boolean, nullable=False, default=False)
    exclusion_reason         = Column(String, nullable=True)

    # Phase 29 — bias/anomaly tags + market universe audit snapshot
    anomaly_tags             = Column(Text, nullable=True)       # JSON list of tag strings
    market_universe_audit    = Column(Text, nullable=True)       # JSON dict (funnel snapshot at freeze)

    created_at               = Column(DateTime, default=datetime.utcnow)
    updated_at               = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("ix_shadow_cand_ev_candidate", "candidate_id"),
        Index("ix_shadow_cand_ev_match", "match_id"),
        Index("ix_shadow_cand_ev_settlement", "settlement_status"),
    )


class GraphShadowWatchlistSnapshot(Base):
    """Point-in-time freeze of a shadow watchlist candidate (Phase 11).

    SHADOW-ONLY forward-tracking table. NEVER touches Prediction or
    Match.best_bet. used_for_final_prediction / production_allowed are
    hardcoded False. Frozen pre-kickoff; results/CLV filled later by
    update_shadow_watchlist_results.py.
    """
    __tablename__ = "graph_shadow_watchlist_snapshots"

    id              = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id     = Column(String, nullable=False, index=True)   # uuid per freeze run
    match_id        = Column(Integer, nullable=False, index=True)
    fixture         = Column(String, nullable=True)
    kickoff_at      = Column(DateTime, nullable=True)
    bookmaker       = Column(String, nullable=False, default="1xBet")
    odds_snapshot_at = Column(String, nullable=True)

    trace_version   = Column(String, nullable=True)
    prob_engine     = Column(String, nullable=True)
    selector_version = Column(String, nullable=True)

    thesis_id       = Column(String, nullable=True, index=True)
    thesis_role     = Column(String, nullable=True)
    market          = Column(String, nullable=False)
    side            = Column(String, nullable=True)
    line            = Column(Float, nullable=True)

    raw_odds            = Column(Float, nullable=True)
    raw_implied_prob    = Column(Float, nullable=True)
    devig_implied_prob  = Column(Float, nullable=True)
    model_prob          = Column(Float, nullable=True)
    edge                = Column(Float, nullable=True)
    score               = Column(Float, nullable=True)

    tier                     = Column(String, nullable=True, index=True)
    robustness_classification = Column(String, nullable=True)
    robustness_pass_rate     = Column(Float, nullable=True)
    min_edge                 = Column(Float, nullable=True)
    median_edge              = Column(Float, nullable=True)

    warnings_json   = Column(Text, nullable=True)
    banner_json     = Column(Text, nullable=True)
    correlated_with_json = Column(Text, nullable=True)   # sibling markets (metadata, not exposure)

    used_for_final_prediction = Column(Boolean, nullable=False, default=False)
    production_allowed         = Column(Boolean, nullable=False, default=False)

    frozen_at       = Column(DateTime, default=datetime.utcnow)
    source_cutoff   = Column(String, nullable=True)
    is_pre_kickoff  = Column(Boolean, nullable=True)

    # PIT hygiene (Phase 11.5): FORWARD = valid pre-kickoff forward sample;
    # RETROSPECTIVE_DEBUG = post-kickoff debug freeze, excluded from all metrics.
    snapshot_mode         = Column(String, nullable=False, default="FORWARD")
    is_retrospective_debug = Column(Boolean, nullable=False, default=False)
    excluded_from_metrics = Column(Boolean, nullable=False, default=False)
    exclusion_reason      = Column(String, nullable=True)

    # Phase 18 — PIT-safe LLM-free forward sample provenance.
    decision_contract     = Column(String, nullable=True)
    uses_llm              = Column(Boolean, nullable=False, default=False)
    use_pit_lambda        = Column(Boolean, nullable=False, default=False)
    pit_lambda_status     = Column(String, nullable=True)
    pit_feature_contract_status = Column(String, nullable=True)
    model_core_status     = Column(String, nullable=True)
    production_candidate_allowed = Column(Boolean, nullable=False, default=False)
    forward_sample_eligible = Column(Boolean, nullable=False, default=False)

    result_status   = Column(String, nullable=False, default="pending")  # pending|evaluated|void|postponed
    outcome_json    = Column(Text, nullable=True)
    closing_odds_json = Column(Text, nullable=True)
    clv_json        = Column(Text, nullable=True)

    created_at      = Column(DateTime, default=datetime.utcnow)
    updated_at      = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("match_id", "market", "odds_snapshot_at",
                         name="uq_shadow_watchlist_match_market_snap"),
        Index("ix_shadow_watchlist_status", "result_status"),
    )


def init_db():
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        with engine.begin() as conn:
            for operation in ("UPDATE", "DELETE"):
                conn.execute(text(f"""CREATE TRIGGER IF NOT EXISTS ou_replay_no_{operation.lower()}
                    BEFORE {operation} ON ou_replay_snapshots
                    BEGIN SELECT RAISE(ABORT, 'immutable O/U replay snapshot'); END"""))
    PlayerStats.__table__.create(bind=engine, checkfirst=True)
    # Tambah kolom baru ke tabel yang sudah ada (ALTER TABLE SQLite)
    with engine.connect() as conn:
        for table, col, typedef in [
            ("predictions", "model_probability", "REAL"),
            ("predictions", "probability_policy_version", "TEXT"),
            ("ou_forward_evaluations", "probability_policy_version", "TEXT"),
            ("ou_forward_evaluations", "time_policy_version", "TEXT"),
            ("ou_forward_evaluations", "settlement_probabilities", "JSON"),
            ("ou_forward_evaluations", "replay_snapshot_id", "INTEGER REFERENCES ou_replay_snapshots(id)"),
            ("predictions",  "is_value_bet",          "BOOLEAN"),
            ("predictions",  "value_bet_edge",         "REAL"),
            ("predictions",  "market_implied_prob",    "REAL"),
            ("predictions",  "execution_status",       "TEXT"),
            ("predictions",  "quote_source",           "TEXT"),
            ("predictions",  "entry_odds",             "REAL"),
            ("predictions",  "odds_at_prediction",    "TEXT"),
            ("predictions",  "odds_at_close",         "TEXT"),
            ("ou_forward_evaluations", "selector_arm", "TEXT NOT NULL DEFAULT 'legacy_production'"),
            ("ou_forward_evaluations", "evidence_status", "TEXT NOT NULL DEFAULT 'QUARANTINED_PRE_INTEGRITY_FIX'"),
            ("ah_forward_evaluations", "selector_arm", "TEXT NOT NULL DEFAULT 'legacy_production'"),
            ("ah_forward_evaluations", "direction_policy_version", "TEXT"),
            ("ah_forward_evaluations", "model_edge_unit", "TEXT"),
            ("ah_forward_evaluations", "model_edge_metric", "TEXT"),
            ("matches",      "best_bet",               "TEXT"),
            ("matches",      "best_bet_suppressed",    "TEXT"),
            ("matches",      "ai_analysis",            "TEXT"),
            ("matches",      "forebet_url",            "TEXT"),
            ("matches",      "forebet_data",           "TEXT"),
            ("matches",      "whoscored_url",          "TEXT"),
            ("ai_panel_suggestion_snapshot", "data_quality_tier", "TEXT"),
            ("ai_panel_suggestion_snapshot", "data_quality_issues", "TEXT"),
            ("matches",      "home_team_espn_id",      "TEXT"),
            ("matches",      "away_team_espn_id",      "TEXT"),
            ("matches",      "home_canonical_team_id", "INTEGER"),
            ("matches",      "away_canonical_team_id", "INTEGER"),
            ("matches",      "mapping_status",         "TEXT"),
            # `team_stats` satu-satunya tabel stats yang masih dikunci NAMA
            # (`matches`, `player_stats`, `team_stat_snapshots`,
            # `fifa_team_rankings` sudah terikat identitas). Kolom ini diisi
            # `backfill_team_stats_identity.py`; PEMBACA belum dialihkan ke sini
            # — pengalihan itu langkah terpisah dengan review sendiri.
            ("team_stats",   "canonical_team_id",      "INTEGER"),
            ("match_lineups", "h2h_data",              "TEXT"),
            ("match_lineups", "home_bench",            "TEXT"),
            ("match_lineups", "away_bench",            "TEXT"),
            ("match_lineups", "home_form",             "TEXT"),
            ("match_lineups", "away_form",             "TEXT"),
            ("player_stats", "motm",                  "REAL"),
            ("player_stats", "pass_accuracy",         "REAL"),
            ("player_stats", "fouled_pg",             "REAL"),
            ("player_stats", "dispossessed_pg",       "REAL"),
            ("player_stats", "turnovers_pg",          "REAL"),
            ("player_stats", "def_rating",            "REAL"),
            ("player_stats", "off_rating",            "REAL"),
            ("player_stats", "pass_rating",           "REAL"),
            ("player_stats", "home_stats",            "TEXT"),
            ("player_stats", "away_stats",            "TEXT"),
            ("player_stats", "xgot",                   "REAL"),
            ("player_stats", "npxg",                   "REAL"),
            ("player_stats", "xg_against_on_pitch",     "REAL"),
            ("player_stats", "goals_conceded_on_pitch", "REAL"),
            ("player_stats", "shots_on_target_total",   "REAL"),
            ("player_stats", "headed_shots_total",      "REAL"),
            ("player_stats", "chances_created_total",    "REAL"),
            ("player_stats", "big_chances_created_total","REAL"),
            ("player_stats", "passes_total",            "REAL"),
            ("player_stats", "long_balls_total",        "REAL"),
            ("player_stats", "dribbles_total",          "REAL"),
            ("player_stats", "duels_won_total",         "REAL"),
            ("player_stats", "duels_won_pct",           "REAL"),
            ("player_stats", "aerials_won_total",       "REAL"),
            ("player_stats", "touches_total",           "REAL"),
            ("player_stats", "touches_opp_box_total",   "REAL"),
            ("player_stats", "dispossessed_total",      "REAL"),
            ("player_stats", "fouls_won_total",         "REAL"),
            ("player_stats", "defensive_actions_total", "REAL"),
            ("player_stats", "blocks_total",            "REAL"),
            ("player_stats", "recoveries_total",        "REAL"),
            ("player_stats", "poss_won_final_third_total","REAL"),
            ("player_stats", "fouls_total",             "REAL"),
            ("player_stats", "dribbled_past_total",     "REAL"),
            ("player_stats", "clearances_total",        "REAL"),
            ("player_stats", "height_cm",               "REAL"),
            ("player_stats", "preferred_foot",          "TEXT"),
            ("player_stats", "market_value_eur",        "REAL"),
            ("player_stats", "shirt_number",            "INTEGER"),
            ("player_stats", "season_stats_json",       "TEXT"),
            ("player_stats", "recent_matches_json",     "TEXT"),
            ("player_stats", "info_json",               "TEXT"),
            ("player_stats", "shotmap_json",            "TEXT"),
            ("player_stats", "canonical_team_id",       "INTEGER"),
            ("player_stats", "fotmob_team_id",          "TEXT"),
            ("player_stats", "fotmob_player_id",        "TEXT"),
            ("player_stats", "fotmob_mapping_tier",     "TEXT"),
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
            ("team_stats",   "xg_home_matches",        "INTEGER"),
            ("team_stats",   "xg_away_matches",        "INTEGER"),
            ("team_stats",   "xg_home_last5",          "REAL"),
            ("team_stats",   "xga_home_last5",         "REAL"),
            ("team_stats",   "xg_away_last5",          "REAL"),
            ("team_stats",   "xga_away_last5",         "REAL"),
            ("team_stats",   "var_goals_home",         "REAL"),
            ("team_stats",   "var_goals_away",         "REAL"),
            ("team_stats",   "var_goals_overall",      "REAL"),
            ("team_stats",   "var_goals_home_matches", "INTEGER"),
            ("team_stats",   "var_goals_away_matches", "INTEGER"),
            ("team_stats",   "ppda",                    "REAL"),
            ("team_stats",   "accurate_passes_pm",      "REAL"),
            ("team_stats",   "sofascore_team_id",        "INTEGER"),
            ("team_stats",   "big_chances_created_pm",   "REAL"),
            ("team_stats",   "big_chances_missed_pm",    "REAL"),
            ("team_stats",   "accurate_passes_pct",      "REAL"),
            ("team_stats",   "key_passes_pm",            "REAL"),
            ("team_stats",   "tackles_pm",               "REAL"),
            ("team_stats",   "interceptions_pm",         "REAL"),
            ("team_stats",   "clearances_pm",            "REAL"),
            ("team_stats",   "fouls_pm",                 "REAL"),
            ("team_stats",   "clean_sheets",             "INTEGER"),
            ("team_stats",   "clean_sheet_pct",          "REAL"),
            ("team_stats",   "dribbles_pm",              "REAL"),
            ("team_stats",   "sc_xg_per_match",          "REAL"),
            ("team_stats",   "sc_xga_per_match",         "REAL"),
            ("team_stats",   "ws_xg_per_match",          "REAL"),
            ("team_stats",   "ws_xga_per_match",         "REAL"),
            ("team_stats",   "ws_xg_apps",               "INTEGER"),
            ("team_stats",   "ws_xg_competition",        "TEXT"),
            ("team_stats",   "ws_xg_home_pm",            "REAL"),
            ("team_stats",   "ws_xga_home_pm",           "REAL"),
            ("team_stats",   "ws_xg_away_pm",            "REAL"),
            ("team_stats",   "ws_xga_away_pm",           "REAL"),
            ("team_stats",   "ws_xg_home_apps",          "INTEGER"),
            ("team_stats",   "ws_xg_away_apps",          "INTEGER"),
            # Sofascore extended stats
            ("team_stats",   "sc_avg_rating",            "REAL"),
            ("team_stats",   "sc_assists_pm",            "REAL"),
            ("team_stats",   "sc_big_chances_pm",        "REAL"),
            ("team_stats",   "sc_shots_off_target_pm",   "REAL"),
            ("team_stats",   "sc_blocked_shots_pm",      "REAL"),
            ("team_stats",   "sc_free_kicks_pm",         "REAL"),
            ("team_stats",   "sc_hit_woodwork",          "INTEGER"),
            ("team_stats",   "sc_fast_breaks",           "INTEGER"),
            ("team_stats",   "sc_fast_break_goals",      "INTEGER"),
            ("team_stats",   "sc_penalty_goals",         "INTEGER"),
            ("team_stats",   "sc_penalties_taken",       "INTEGER"),
            ("team_stats",   "sc_free_kick_goals",       "INTEGER"),
            ("team_stats",   "sc_free_kick_shots",       "INTEGER"),
            ("team_stats",   "sc_goals_inside_box",      "INTEGER"),
            ("team_stats",   "sc_shots_inside_box",      "INTEGER"),
            ("team_stats",   "sc_goals_outside_box",     "INTEGER"),
            ("team_stats",   "sc_shots_outside_box",     "INTEGER"),
            ("team_stats",   "sc_left_foot_goals",       "INTEGER"),
            ("team_stats",   "sc_right_foot_goals",      "INTEGER"),
            ("team_stats",   "sc_headed_goals",          "INTEGER"),
            ("team_stats",   "sc_own_half_passes_pm",    "REAL"),
            ("team_stats",   "sc_own_half_passes_pct",   "REAL"),
            ("team_stats",   "sc_opp_half_passes_pm",    "REAL"),
            ("team_stats",   "sc_opp_half_passes_pct",   "REAL"),
            ("team_stats",   "sc_long_balls_pm",         "REAL"),
            ("team_stats",   "sc_long_balls_pct",        "REAL"),
            ("team_stats",   "sc_crosses_pm",            "REAL"),
            ("team_stats",   "sc_crosses_pct",           "REAL"),
            ("team_stats",   "sc_saves_pm",              "REAL"),
            ("team_stats",   "sc_ball_recovery_pm",      "REAL"),
            ("team_stats",   "sc_errors_leading_to_shot","INTEGER"),
            ("team_stats",   "sc_errors_leading_to_goal","INTEGER"),
            ("team_stats",   "sc_penalties_committed",   "INTEGER"),
            ("team_stats",   "sc_penalty_goals_conceded","INTEGER"),
            ("team_stats",   "sc_clearances_off_line",   "INTEGER"),
            ("team_stats",   "sc_last_man_tackles",      "INTEGER"),
            ("team_stats",   "sc_duels_won_pm",          "REAL"),
            ("team_stats",   "sc_duels_won_pct",         "REAL"),
            ("team_stats",   "sc_ground_duels_won_pm",   "REAL"),
            ("team_stats",   "sc_ground_duels_won_pct",  "REAL"),
            ("team_stats",   "sc_aerial_duels_won_pm",   "REAL"),
            ("team_stats",   "sc_aerial_duels_won_pct",  "REAL"),
            ("team_stats",   "sc_possession_lost_pm",    "REAL"),
            ("team_stats",   "sc_throw_ins_pm",          "REAL"),
            ("team_stats",   "sc_goal_kicks_pm",         "REAL"),
            ("team_stats",   "sc_offsides_pm",           "REAL"),
            ("player_stats", "xg_diff",                  "REAL"),
            ("player_stats", "shots_total",               "INTEGER"),
            ("player_stats", "xg_per_shot",               "REAL"),
            ("player_stats", "xg_rating",                 "REAL"),
            ("match_statistics", "home_xg",               "REAL"),
            ("match_statistics", "away_xg",               "REAL"),
            ("standings",        "group_name",             "TEXT"),
            ("predictions",      "raw_confidence",         "REAL"),
            ("predictions",      "is_gated",               "BOOLEAN"),
            ("predictions",      "source_snapshot",        "TEXT"),
            ("predictions",      "feature_snapshot",       "TEXT"),
            ("predictions",      "audit_snapshot",         "TEXT"),
            ("predictions",      "model_version",          "TEXT"),
            ("predictions",      "feature_version",        "TEXT"),
            ("predictions",      "snapshot_created_at",    "TIMESTAMP"),
            ("whoscored_field_registry", "rate_mode",        "TEXT"),
            ("whoscored_team_stats_raw", "rate_mode",        "TEXT"),
            ("whoscored_team_stats_raw", "competition_key_internal", "TEXT"),
            ("whoscored_team_stats_raw", "competition_type",         "TEXT"),
            ("whoscored_team_stats_raw", "season_key_canonical",     "TEXT"),
            ("whoscored_team_stats_raw", "stage_name",               "TEXT"),
            ("whoscored_team_stats_raw", "stage_status",             "TEXT"),
            ("whoscored_team_stats_raw", "stage_coverage_type",      "TEXT"),
            ("whoscored_team_stats_raw", "tournament_coverage_status","TEXT"),
            ("whoscored_team_stats_raw", "is_national_team",         "BOOLEAN"),
            ("whoscored_team_stats_raw", "source",                   "TEXT"),
            ("whoscored_team_stats_canonical", "competition_key_internal", "TEXT"),
            ("whoscored_team_stats_canonical", "competition_type",         "TEXT"),
            ("whoscored_team_stats_canonical", "season_key_canonical",     "TEXT"),
            ("whoscored_team_stats_canonical", "stage_name",               "TEXT"),
            ("whoscored_team_stats_canonical", "stage_status",             "TEXT"),
            ("whoscored_team_stats_canonical", "stage_coverage_type",      "TEXT"),
            ("whoscored_team_stats_canonical", "tournament_coverage_status","TEXT"),
            ("whoscored_team_stats_canonical", "confederation",            "TEXT"),
            ("whoscored_team_stats_canonical", "is_national_team",         "BOOLEAN"),
            ("whoscored_team_stats_canonical", "source",                   "TEXT"),
            ("whoscored_team_stats_canonical", "shots_for_pm",             "REAL"),
            ("whoscored_team_stats_canonical", "shots_against_pm",         "REAL"),
            ("whoscored_team_stats_canonical", "shots_on_target_for_pm",   "REAL"),
            ("whoscored_team_stats_canonical", "key_passes_pm",            "REAL"),
            ("whoscored_team_stats_canonical", "box_shot_rate",            "REAL"),
            ("whoscored_team_stats_canonical", "long_ball_share",          "REAL"),
            ("whoscored_team_stats_canonical", "aerial_win_rate",          "REAL"),
            ("whoscored_team_stats_canonical", "short_pass_accuracy",      "REAL"),
            ("whoscored_team_stats_canonical", "dribble_success_rate",     "REAL"),
            ("whoscored_team_stats_canonical", "defensive_pressure_score", "REAL"),
            ("whoscored_team_stats_canonical", "provider_confidence",      "REAL"),
            ("whoscored_team_stats_canonical", "competition_strength_weight","REAL"),
            ("whoscored_team_stats_canonical", "stage_recency_weight",     "REAL"),
            ("whoscored_competitions", "raw_payload_excerpt", "TEXT"),
            ("whoscored_competitions", "discovery_source",    "TEXT"),
            ("whoscored_competitions", "season_label_raw",    "TEXT"),
            ("whoscored_competitions", "season_key_canonical","TEXT"),
            ("whoscored_competitions", "competition_type",    "TEXT"),
            ("whoscored_competitions", "season_completeness", "TEXT"),
            ("whoscored_competitions", "expected_matches_mode","TEXT"),
            ("whoscored_competitions", "fixture_count_status", "TEXT"),
            ("whoscored_competitions", "scan_status",         "TEXT"),
            ("whoscored_competitions", "scan_error",          "TEXT"),
            ("whoscored_stages", "raw_payload_excerpt",       "TEXT"),
            ("whoscored_stages", "discovery_source",          "TEXT"),
            ("whoscored_stages", "competition_type",          "TEXT"),
            ("whoscored_stages", "season_completeness",       "TEXT"),
            ("whoscored_stages", "expected_matches_mode",     "TEXT"),
            ("whoscored_stages", "fixture_count_status",      "TEXT"),
            ("whoscored_stages", "scan_status",               "TEXT"),
            ("whoscored_stages", "scan_error",                "TEXT"),
            ("whoscored_teams", "team_url",                   "TEXT"),
            ("whoscored_teams", "country_name",               "TEXT"),
            ("whoscored_teams", "is_national_team",           "BOOLEAN"),
            ("whoscored_teams", "confederation",              "TEXT"),
            ("whoscored_teams", "raw_request_params",         "TEXT"),
            ("whoscored_teams", "raw_payload_excerpt",        "TEXT"),
            ("whoscored_teams", "discovery_source",           "TEXT"),
            ("whoscored_teams", "scan_status",                "TEXT"),
            ("whoscored_teams", "scan_error",                 "TEXT"),
            ("whoscored_matches", "match_url",                "TEXT"),
            ("whoscored_matches", "tournament_id",            "INTEGER"),
            ("whoscored_matches", "neutral_venue",            "BOOLEAN"),
            ("whoscored_matches", "match_round",              "TEXT"),
            ("whoscored_matches", "match_group",              "TEXT"),
            ("whoscored_matches", "match_phase",              "TEXT"),
            ("whoscored_matches", "raw_request_params",       "TEXT"),
            ("whoscored_matches", "raw_payload_excerpt",      "TEXT"),
            ("whoscored_matches", "discovery_source",         "TEXT"),
            ("whoscored_matches", "scan_status",              "TEXT"),
            ("whoscored_matches", "scan_error",               "TEXT"),
            # forward_eval_snapshots — added via create_all, but ALTER for safety
            ("forward_eval_snapshots", "close_snapshot_status",       "TEXT"),
            ("forward_eval_snapshots", "ws_field_completeness_home",  "REAL"),
            ("forward_eval_snapshots", "ws_field_completeness_away",  "REAL"),
            ("forward_eval_snapshots", "log_loss_ou",                 "REAL"),
            ("forward_eval_snapshots", "brier_ou",                    "REAL"),
            ("forward_eval_snapshots", "hit_ou",                      "BOOLEAN"),
            ("scrape_jobs", "payload_json",                            "JSON"),
            ("scrape_jobs", "result_json",                             "JSON"),
            ("scrape_jobs", "worker_id",                               "TEXT"),
            ("scrape_jobs", "heartbeat_at",                            "TIMESTAMP"),
            ("team_stat_snapshots", "metric_count",                    "INTEGER NOT NULL DEFAULT 0"),
            ("match_provider_ids", "provider_match_url",                "TEXT"),
            ("fotmob_match_lineups", "manager_name",                    "TEXT"),
            ("fotmob_match_lineups", "fotmob_manager_id",               "TEXT"),
            ("fotmob_match_lineups", "manager_profile_url",             "TEXT"),
            ("fotmob_match_lineups", "manager_raw_json",                "JSON"),
            # Phase 11.5 — shadow watchlist PIT hygiene
            ("graph_shadow_watchlist_snapshots", "snapshot_mode",          "TEXT"),
            ("graph_shadow_watchlist_snapshots", "is_retrospective_debug", "BOOLEAN"),
            ("graph_shadow_watchlist_snapshots", "excluded_from_metrics",  "BOOLEAN"),
            ("graph_shadow_watchlist_snapshots", "exclusion_reason",       "TEXT"),
            # Phase 18 — PIT-safe LLM-free forward sample provenance
            ("graph_shadow_watchlist_snapshots", "decision_contract",       "TEXT"),
            ("graph_shadow_watchlist_snapshots", "uses_llm",                "BOOLEAN"),
            ("graph_shadow_watchlist_snapshots", "use_pit_lambda",          "BOOLEAN"),
            ("graph_shadow_watchlist_snapshots", "pit_lambda_status",       "TEXT"),
            ("graph_shadow_watchlist_snapshots", "pit_feature_contract_status", "TEXT"),
            ("graph_shadow_watchlist_snapshots", "model_core_status",       "TEXT"),
            ("graph_shadow_watchlist_snapshots", "production_candidate_allowed", "BOOLEAN"),
            ("graph_shadow_watchlist_snapshots", "forward_sample_eligible", "BOOLEAN"),
            # Phase 29 — bias tags + market universe audit
            ("shadow_candidate_evidence", "anomaly_tags",          "TEXT"),
            ("shadow_candidate_evidence", "market_universe_audit", "TEXT"),
            # 2026-08-07 — skor yang dipakai saat verdict dihitung (deteksi log basi)
            ("accuracy_log", "home_score_at_check", "INTEGER"),
            ("accuracy_log", "away_score_at_check", "INTEGER"),
            ("llm_policy_counterfactual_snapshots", "legacy_json", "JSON"),
            ("llm_policy_counterfactual_snapshots", "bounded_json", "JSON"),
            ("llm_policy_counterfactual_snapshots", "mode", "TEXT"),
            ("llm_policy_counterfactual_snapshots", "production_arm", "TEXT"),
            ("llm_policy_counterfactual_snapshots", "canary_assigned", "BOOLEAN"),
            ("llm_policy_counterfactual_snapshots", "treatment_identity_json", "JSON"),
            ("llm_policy_counterfactual_snapshots", "integrity_json", "JSON"),
            ("llm_policy_counterfactual_snapshots", "evidence_context_json", "JSON"),
            ("llm_market_candidate_snapshots", "evidence_snapshot_json", "JSON"),
            ("llm_runtime_audit_snapshots", "treatment_identity_json", "JSON"),
            # Production-canary assignment is stable, while each prediction run
            # is an independently evaluable observation.
            ("llm_production_canary_snapshots", "observation_id", "TEXT"),
            ("llm_production_canary_snapshots", "assignment_id", "TEXT"),
            # Case 5 governance v2 — scientific conclusion, operator decision,
            # and runtime state are deliberately persisted as separate facts.
            ("evaluation_treatments", "scientific_evaluation_status", "TEXT"),
            ("evaluation_treatments", "promotion_decision", "TEXT NOT NULL DEFAULT 'NO_CHANGE'"),
            ("evaluation_treatments", "early_promotion_risk_label", "TEXT"),
            ("evaluation_treatments", "governance_policy_version", "TEXT"),
            ("evaluation_treatments", "canary_assignment_json", "JSON"),
            ("treatment_promotion_decisions", "governance_policy_version", "TEXT"),
            ("treatment_promotion_decisions", "scientific_evaluation_status", "TEXT"),
            ("treatment_promotion_decisions", "promotion_decision", "TEXT"),
            ("treatment_promotion_decisions", "previous_state", "TEXT"),
            ("treatment_promotion_decisions", "new_state", "TEXT"),
            ("treatment_promotion_decisions", "operator_override", "BOOLEAN NOT NULL DEFAULT 0"),
            ("treatment_promotion_decisions", "hard_blocker_check_json", "JSON"),
            ("treatment_promotion_decisions", "acknowledgement_json", "JSON"),
            ("treatment_promotion_decisions", "metrics_snapshot_hash", "TEXT"),
            ("treatment_promotion_decisions", "risk_label", "TEXT"),
        ]:
            ensure_additive_column(conn, table, col, typedef)
        ensure_canonical_redirect_schema(conn)
        ensure_production_canary_observation_schema(conn)
        for stmt in [
            """
            CREATE TRIGGER IF NOT EXISTS trg_treatment_promotion_decisions_no_update
            BEFORE UPDATE ON treatment_promotion_decisions
            BEGIN
                SELECT RAISE(ABORT, 'treatment_promotion_decisions is append-only');
            END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_treatment_promotion_decisions_no_delete
            BEFORE DELETE ON treatment_promotion_decisions
            BEGIN
                SELECT RAISE(ABORT, 'treatment_promotion_decisions is append-only');
            END
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_teams_canonical_name_country_type
            ON teams_canonical (
                LOWER(canonical_name),
                COALESCE(LOWER(country), ''),
                is_national_team
            )
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_team_stat_snapshots_metric_count_guard
            BEFORE INSERT ON team_stat_snapshots
            WHEN NEW.metric_count < 0
            BEGIN
                SELECT RAISE(ABORT, 'team_stat_snapshots metric_count must be non-negative');
            END
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_team_provider_ids_provider_id
            ON team_provider_ids (provider, provider_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_team_provider_ids_canonical
            ON team_provider_ids (canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_team_provider_ids_provider_name
            ON team_provider_ids (provider, LOWER(provider_team_name))
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_team_aliases_canonical_alias
            ON team_aliases_canonical (
                canonical_team_id,
                LOWER(alias),
                COALESCE(provider, '')
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_matches_home_canonical_team_id
            ON matches (home_canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_matches_away_canonical_team_id
            ON matches (away_canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_scrape_jobs_status
            ON scrape_jobs (status)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_scrape_jobs_type_scope
            ON scrape_jobs (job_type, scope_type, scope_key)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_scrape_jobs_created_at
            ON scrape_jobs (created_at DESC)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_scrape_jobs_active_sofascore_provider
            ON scrape_jobs (job_type)
            WHERE job_type = 'TEAM_STATS'
              AND scope_type = 'all'
              AND scope_key LIKE 'sofascore-tier-%'
              AND status IN ('QUEUED', 'RUNNING')
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_scrape_jobs_active_espn_all
            ON scrape_jobs (job_type)
            WHERE job_type = 'ESPN_ALL'
              AND scope_type = 'all'
              AND scope_key = 'espn-all'
              AND status IN ('QUEUED', 'RUNNING')
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_scrape_jobs_active_tier_a_whoscored
            ON scrape_jobs (job_type)
            WHERE job_type = 'TIER_A_TEAM_STATS'
              AND status IN ('QUEUED', 'RUNNING')
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_team_stat_values_no_late_insert
            BEFORE INSERT ON team_stat_values
            WHEN (
                SELECT COUNT(*)
                FROM team_stat_values
                WHERE snapshot_id = NEW.snapshot_id
            ) >= COALESCE((
                SELECT metric_count
                FROM team_stat_snapshots
                WHERE id = NEW.snapshot_id
            ), 0)
            BEGIN
                SELECT RAISE(ABORT, 'team_stat_values snapshot is sealed');
            END
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_provider_ids_provider_match
            ON match_provider_ids (provider, provider_match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_provider_ids_match_provider
            ON match_provider_ids (match_id, provider)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_provider_ids_match
            ON match_provider_ids (match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fotmob_match_lineup_raw_match
            ON fotmob_match_lineup_raw (match_id, fotmob_match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fotmob_match_lineups_match_team
            ON fotmob_match_lineups (match_id, canonical_team_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fotmob_lineup_players_match_player
            ON fotmob_match_lineup_players (match_id, fotmob_player_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_lineup_players_match
            ON fotmob_match_lineup_players (match_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_lineup_players_team
            ON fotmob_match_lineup_players (canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_lineup_players_player
            ON fotmob_match_lineup_players (fotmob_player_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fotmob_match_player_stats_raw_match
            ON fotmob_match_player_stats_raw (match_id, fotmob_match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fotmob_player_stats_match_player
            ON fotmob_match_player_stats (match_id, fotmob_player_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_player_stats_match
            ON fotmob_match_player_stats (match_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_player_stats_team
            ON fotmob_match_player_stats (canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_player_stats_player
            ON fotmob_match_player_stats (fotmob_player_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fifa_ranking_snapshots_type_date
            ON fifa_ranking_snapshots (ranking_type, ranking_date DESC, scraped_at DESC)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_fifa_team_rankings_snapshot_rank
            ON fifa_team_rankings (snapshot_id, rank)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fifa_team_rankings_canonical
            ON fifa_team_rankings (canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fifa_team_rankings_team_name
            ON fifa_team_rankings (LOWER(team_name))
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fifa_team_rankings_latest_lookup
            ON fifa_team_rankings (ranking_type, rank)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_whoscored_match_context_raw_match
            ON whoscored_match_context_raw (match_id, whoscored_match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_recent_form_match_team_order
            ON match_recent_form (match_id, canonical_team_id, form_order)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_recent_form_match
            ON match_recent_form (match_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_recent_form_team
            ON match_recent_form (canonical_team_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_previous_meetings_match_order
            ON match_previous_meetings (match_id, meeting_order)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_previous_meetings_match
            ON match_previous_meetings (match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_venue_context_match
            ON match_venue_context (match_id)
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_match_manager_assignment_match_team
            ON match_manager_assignments (match_id, canonical_team_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_manager_assignment_manager
            ON match_manager_assignments (fotmob_manager_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_fotmob_manager_profiles_name
            ON fotmob_manager_profiles (LOWER(manager_name))
            """,
        ]:
            try:
                conn.execute(__import__("sqlalchemy").text(stmt))
                conn.commit()
            except Exception:
                pass
