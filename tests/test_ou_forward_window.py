from datetime import datetime, timezone
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base
from backend.tools import evaluate_ou_forward_window as forward


def test_window_is_next_wib_midnight_exactly_21_days_and_never_overwrites(tmp_path):
    path = tmp_path / 'manifest.json'
    manifest = forward.start(path, datetime(2026, 9, 5, 18, tzinfo=timezone.utc))
    assert manifest['start_wib'] == '2026-09-07T00:00:00+07:00'
    assert manifest['end_exclusive_wib'] == '2026-09-28T00:00:00+07:00'
    assert forward.start(path, datetime(2026, 10, 1, tzinfo=timezone.utc)) == manifest


def test_day_22_without_sample_is_inconclusive_and_manifest_cannot_be_tuned(tmp_path, monkeypatch):
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    monkeypatch.setattr(forward, 'SessionLocal', sessionmaker(bind=engine))
    path = tmp_path / 'manifest.json'
    forward.start(path, datetime(2026, 9, 5, 1, tzinfo=timezone.utc))
    report = forward.run(path, tmp_path/'report', datetime(2026, 9, 27, 1, tzinfo=timezone.utc))
    assert report['status'] == 'INCONCLUSIVE'
    assert not report['strategy_ready']
    assert report['window'][1] == '2026-09-27T00:00:00+07:00'
    data = json.loads(path.read_text())
    data['min_unique_fixtures'] = 1
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='MANIFEST_CHANGED'):
        forward.run(path, tmp_path/'bad')


def test_paired_bootstrap_uses_same_matches_and_is_deterministic():
    rows = [{'match_id': 1, 'day': '2026-09-06', 'delta': -.2},
            {'match_id': 2, 'day': '2026-09-06', 'delta': .1},
            {'match_id': 3, 'day': '2026-09-07', 'delta': -.1}]
    paired = forward.paired_ci(rows, 'delta')
    assert paired == forward.paired_ci(rows, 'delta')
    assert paired['mean'] == pytest.approx(-.2/3)
    assert forward.paired_ci(rows, 'delta', day_blocks=True)['blocks'] == 2


def test_forward_report_keeps_roi_when_close_invalid_and_does_not_mix_versions(tmp_path, monkeypatch):
    from copy import deepcopy
    from backend.models.database import Match, OuReplaySnapshot, OuForwardEvaluation
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.core.ou_probability import PROBABILITY_POLICY_VERSION
    from backend.services.market_service import _python_select_markets
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(forward, 'SessionLocal', factory)
    path = tmp_path/'manifest.json'
    forward.start(path, datetime(2026, 9, 5, 1, tzinfo=timezone.utc))
    stamp = '2026-09-06T01:00:00'
    market = {'fetched_at': stamp, 'totals_lines': [{'line': line, 'over': 2., 'under': 2., 'implied_over': .5, 'implied_under': .5, 'fetched_at': stamp} for line in (2.5, 3.5)]}
    result = _python_select_markets(poisson_data=_compute_ensemble_markets(1.1, .9), market_odds=market, h2h=[], turn1_verdict='', home_team='A', away_team='B')
    payload = deepcopy(result['_ou_replay'])
    payload['published'] = {'over_under': {'prediction': 'Under', 'line': '3.5', 'gated': False}, 'best_bet': {'market': 'over_under'}}
    with factory() as db:
        for mid in (1, 2):
            db.add(Match(id=mid, home_team='A', away_team='B', league='Demo', match_date=datetime(2026, 9, 6, 15), status='finished', home_score=1, away_score=1))
            db.flush()
            data = deepcopy(payload)
            if mid == 2:
                data['versions']['code_hash'] = 'changed'
            snapshot = OuReplaySnapshot(match_id=mid, captured_at=datetime(2026, 9, 6, 1), input_hash=data['input_hash'], code_hash=data['versions']['code_hash'], probability_policy_version=PROBABILITY_POLICY_VERSION, payload=data)
            db.add(snapshot)
            db.flush()
            db.add(OuForwardEvaluation(match_id=mid, replay_snapshot_id=snapshot.id, direction='Under', line=3.5,
                    entry_status='VALID', entry_odds=1.8, entry_snapshot_at=datetime(2026, 9, 6, 1), entry_debug_json={'captured_at': stamp},
                    settlement_status='SETTLED', profit_units=.8, closing_status='EXCLUDED_OUTSIDE_CLOSE_WINDOW'))
        db.commit()
    summary = forward.run(path, tmp_path/'out', datetime(2026, 9, 27, 1, tzinfo=timezone.utc))
    data = json.loads((tmp_path/'out.json').read_text())
    assert summary['status'] == 'INCONCLUSIVE'
    assert data['coverage']['version_deviation'] == 1
    assert data['metrics']['all/2.5']['n'] == 1
    assert data['metrics']['all/3.5']['pnl'] == .8
    assert data['metrics']['all/3.5']['clv_pp'] is None
    assert {r['match_id'] for r in data['rows']} == {1}
