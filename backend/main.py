import logging
import logging.handlers
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.models.database import init_db, SessionLocal
from backend.api.routes import router

import os
_LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
_log_file = os.path.join(_LOG_DIR, "backend.log")

_file_handler = logging.handlers.RotatingFileHandler(
    _log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(name)s] %(levelname)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(), _file_handler],
)

# Filter uvicorn access log — sembunyikan polling & health check yang berisik
class _SuppressNoisyEndpoints(logging.Filter):
    _SKIP = ("/api/predict/task/", "/api/health/")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(s in msg for s in self._SKIP)

logging.getLogger("uvicorn.access").addFilter(_SuppressNoisyEndpoints())


def _cleanup_orphaned_jobs() -> None:
    """Fail work that an in-process worker cannot resume after a restart."""
    from datetime import datetime
    from sqlalchemy import text
    db = SessionLocal()
    try:
        result = db.execute(text("""
            UPDATE scrape_jobs
            SET status = 'FAILED',
                error_summary = CASE
                    WHEN job_type = 'TIER_A_TEAM_STATS'
                    THEN 'orphaned: server restarted; retry the Tier A scrape job'
                    ELSE 'orphaned: server restarted while job was running'
                END,
                finished_at = :now,
                updated_at = :now
            WHERE status = 'RUNNING'
               OR (job_type = 'TIER_A_TEAM_STATS' AND status = 'QUEUED')
        """), {"now": datetime.utcnow()})
        db.commit()
        if result.rowcount:
            logging.getLogger(__name__).warning(
                f"[Startup] {result.rowcount} orphaned in-process job(s) → FAILED"
            )
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    # Case 7 validates explicitly configured scope at startup. Sensitive
    # combinations fail closed for DeepSeek/public exposure while baseline
    # analytics remains available; this is a control, not a legal conclusion.
    from backend.core.deepseek_compliance import compliance_audit_snapshot
    from backend.services.deepseek_compliance_service import persist_compliance_audit
    _compliance = compliance_audit_snapshot()
    _compliance_db = SessionLocal()
    try:
        persist_compliance_audit(_compliance_db, _compliance)
        _compliance_db.commit()
    except Exception as exc:
        _compliance_db.rollback()
        logging.getLogger(__name__).warning("[Compliance] audit persistence failed: %s", exc)
    finally:
        _compliance_db.close()
    if _compliance["statuses"]:
        logging.getLogger(__name__).warning("[Compliance] scope statuses=%s", _compliance["statuses"])
    _cleanup_orphaned_jobs()
    yield


app = FastAPI(
    title="Football Predictor",
    description="Prediksi betting sepakbola dengan Ollama",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api")


@app.get("/")
def root():
    return {"message": "Football Predictor API", "docs": "/docs"}
