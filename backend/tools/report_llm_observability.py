"""Read-only Case 6 dashboard report."""
from __future__ import annotations

import json

from backend.models.database import SessionLocal
from backend.services.llm_observability_service import observability_dashboard, retention_policy


def report() -> dict:
    db = SessionLocal()
    try:
        return {"dashboard": observability_dashboard(db), "retention": retention_policy(),
                "observational_only": True}
    finally:
        db.close()


if __name__ == "__main__":
    print(json.dumps(report(), indent=2, default=str))
