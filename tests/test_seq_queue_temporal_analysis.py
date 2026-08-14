"""Temporal queue admission contracts for analysis-only generation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from queue import Queue
from types import SimpleNamespace

from backend.api import routes


class _MatchQuery:
    def __init__(self, match):
        self._match = match

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self._match


class _Db:
    def __init__(self, match):
        self._match = match

    def query(self, _model):
        return _MatchQuery(self._match)

    def close(self):
        pass


def test_expired_prematch_match_is_enqueued_as_analysis_only(monkeypatch):
    """A stale request remains runnable but cannot claim prematch execution."""
    stale_match = SimpleNamespace(
        id=987654,
        status="scheduled",
        match_date=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    isolated_queue = Queue()
    isolated_state = {"items": [], "is_running": False}

    monkeypatch.setattr(routes, "_seq_queue", isolated_queue)
    monkeypatch.setattr(routes, "_seq_state", isolated_state)
    monkeypatch.setattr(routes, "SessionLocal", lambda: _Db(stale_match))

    response = routes.queue_enqueue({"match_ids": [stale_match.id]})

    assert response["waiting"] == 1
    assert response["error_count"] == 0
    assert response["analysis_only_temporal"] == [stale_match.id]
    assert isolated_queue.get_nowait() == stale_match.id
    item = isolated_state["items"][0]
    assert item["match_id"] == stale_match.id
    assert item["status"] == "waiting"
    assert item["error"] is None
    assert item["analysis_only"] is True
    assert item["temporal_status"] == "KICKOFF_DEADLINE_EXPIRED"
