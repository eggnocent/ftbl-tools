from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.ou_evidence import entry_status, close_status
from backend.core.ou_probability import canonical_table, probability, settlement, PROBABILITY_POLICY_VERSION
from backend.core.math.ensemble import _compute_ensemble_markets
from backend.models.database import Base, Match, Prediction, OuForwardEvaluation
from backend.services.market_service import _python_select_markets
from backend.services.ou_forward_evaluation_service import capture_entry_snapshot
from backend.services.ou_replay_service import replay, persist_snapshot, digest
from backend.tools.migrate_ou_time_evidence import run as migrate

KO = datetime(2026, 9, 6, 1)  # WIB; UTC is September 5 at 18:00
UTC_KO = datetime(2026, 9, 5, 18)


@pytest.mark.parametrize('minutes,state,expected', [
    (-16, 'UNKNOWN', 'EXCLUDED_OUTSIDE_CLOSE_WINDOW'), (-15, 'UNKNOWN', 'VALID'),
    (-1, 'UNKNOWN', 'VALID'), (0, 'PREMATCH', 'VALID'), (5, 'PREMATCH', 'VALID'),
    (6, 'PREMATCH', 'EXCLUDED_OUTSIDE_CLOSE_WINDOW'), (0, 'UNKNOWN', 'EXCLUDED_UNKNOWN_MARKET_STATE'),
    (3, 'LIVE', 'EXCLUDED_LIVE_QUOTE'), (-1, 'LIVE', 'EXCLUDED_LIVE_QUOTE'),
])
def test_closing_window_utc_wib_and_market_state(minutes, state, expected):
    observed = UTC_KO + timedelta(minutes=minutes)
    assert close_status(KO, observed, observed, state) == expected
    aware = observed.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=7)))
    assert close_status(KO, aware.isoformat(), aware, state) == expected


def test_entry_strict_before_kickoff_and_no_missing_or_future_timestamp():
    pre = UTC_KO - timedelta(minutes=1)
    assert entry_status(KO, pre, pre) == 'VALID'
    assert entry_status(KO, UTC_KO, UTC_KO) == 'EXCLUDED_NOT_PRE_KICKOFF'
    assert entry_status(KO, pre, UTC_KO) == 'EXCLUDED_NOT_PRE_KICKOFF'
    assert entry_status(KO, None, pre) == 'MISSING_EXACT_TIMESTAMP'
    assert entry_status(KO, pre, pre - timedelta(seconds=1)) == 'EXCLUDED_FUTURE_QUOTE'


def inputs():
    return dict(poisson_data=_compute_ensemble_markets(1.4, 1.1), market_odds={
        'totals_lines': [{'line': line, 'over': 2.0, 'under': 2.0, 'implied_over': .5,
                          'implied_under': .5, 'fetched_at': '2026-09-05T17:00:00Z'} for line in (2.5, 3.5)],
        'fetched_at': '2026-09-05T17:00:00Z'}, h2h=[], turn1_verdict='', home_team='A', away_team='B')


def test_selector_canonical_probability_is_independent_of_display_smile_and_survives_flip(monkeypatch):
    from backend.services import market_service as ms
    # λ dipatok 1.0 (anchor mati) supaya yang diuji memang probabilitas KANONIK.
    # Tanpa pin ini, test bergantung pada OU_MARKET_ANCHOR_LAMBDA yang di-set .env
    # (0.5 di produksi) — dan `model_probability` yang ter-anchor <1 memang sengaja
    # tidak sama dengan angka kanonik (lihat market_service "Anchor dipasang DI SINI JUGA").
    monkeypatch.setattr(ms, '_OU_MARKET_ANCHOR_LAMBDA_CFG', 1.0)
    kwargs = inputs()
    kwargs['poisson_data']['ou_table'] = {'2.5': 99.0, '3.5': 99.0}
    selected = _python_select_markets(**kwargs)['over_under']
    expected = probability(kwargs['poisson_data']['total_distribution'], selected['prediction'], float(selected['line']))
    assert selected['model_probability'] == expected
    assert selected['probability_policy_version'] == PROBABILITY_POLICY_VERSION
    assert sum(selected['settlement_probabilities'].values()) == pytest.approx(1)


@pytest.mark.parametrize('distribution', [None, {}, {'0': 99}, {'0': .2}, {'-1': 1}, {'0': float('nan')}])
def test_invalid_canonical_distribution_cannot_become_best_bet(distribution):
    kwargs = inputs()
    kwargs['poisson_data']['total_distribution'] = distribution
    result = _python_select_markets(**kwargs)
    assert result['over_under']['gated']
    assert not result['over_under']['best_bet_eligible']
    assert (result.get('best_bet') or {}).get('market') != 'over_under'
    assert result['over_under']['model_probability'] is None


def test_one_percent_has_unambiguous_fraction_units_and_quarters_have_five_states():
    assert probability({'0': .99, '4': .01}, 'Over', 3.5) == .01
    assert probability({'4': 1.0}, 'Over', 3.5) == 1.0
    assert settlement({'2': .3, '3': .4, '4': .3}, 'Over', 2.75) == pytest.approx({'win': .3, 'half_win': .4, 'push': 0, 'half_loss': 0, 'loss': .3})


def test_replay_is_deterministic_and_ablation_does_not_mutate_snapshot_or_environment():
    payload = _python_select_markets(**inputs())['_ou_replay']
    before = deepcopy(payload)
    assert replay(payload)['status'] == 'REPLAYABLE'
    for rule in ('gap', 'h2h', 'xga', 'dci', 'pl_redirect', 'cross_market'):
        assert replay(payload, rule) == replay(payload, rule)
    assert payload == before
    assert replay({}, 'dci')['status'] == 'INSUFFICIENT_SNAPSHOT'
    payload['control']['over_under']['prediction'] = 'bad'
    assert replay(payload)['status'] == 'BASELINE_MISMATCH'


def test_migration_backup_idempotence_closing_does_not_destroy_valid_entry_pnl(tmp_path):
    path = tmp_path / 'test.db'
    engine = create_engine(f'sqlite:///{path}')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        match = Match(id=1, home_team='A', away_team='B', league='Demo', match_date=KO)
        db.add(match)
        db.flush()
        for i in range(6):
            db.add(OuForwardEvaluation(match_id=1, direction='Under', line=3.5, entry_status='VALID',
                    entry_snapshot_at=UTC_KO-timedelta(hours=1), entry_debug_json={'captured_at': (UTC_KO-timedelta(hours=1)).isoformat()},
                    closing_status='VALID', closing_snapshot_at=KO-timedelta(minutes=2),
                    closing_debug_json={'captured_at': (KO-timedelta(minutes=2)).isoformat()},
                    profit_units=.8, settlement_status='SETTLED'))
        db.add(OuForwardEvaluation(match_id=1, direction='Over', line=2.5, entry_status='VALID',
                    entry_snapshot_at=KO-timedelta(hours=1), entry_debug_json={'captured_at': (KO-timedelta(hours=1)).isoformat()},
                    evidence_status='QUARANTINED_PRE_INTEGRITY_FIX', profit_units=-1))
        db.commit()
    first = migrate(path)
    assert first['invalidated_closes'] == 6
    assert not (tmp_path / 'backups').exists()
    applied = migrate(path, apply=True)
    assert applied['backup']
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM ou_forward_evaluations WHERE entry_status='VALID' AND profit_units=.8").fetchone()[0] == 6
        assert conn.execute("SELECT count(*) FROM ou_time_evidence_audit").fetchone()[0] == 7
        assert conn.execute("SELECT evidence_status FROM ou_forward_evaluations WHERE id=7").fetchone()[0] == 'QUARANTINED_PRE_INTEGRITY_FIX'
    assert migrate(path, apply=True)['already_applied']


def test_exact_entry_does_not_borrow_global_timestamp():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        match = Match(id=1, home_team='A', away_team='B', league='Demo', match_date=KO)
        db.add(match)
        db.flush()
        kwargs = inputs()
        result = _python_select_markets(**deepcopy(kwargs))
        result['poisson_probs'] = kwargs['poisson_data']
        for quote in kwargs['market_odds']['totals_lines']:
            quote.pop('fetched_at')
        row = capture_entry_snapshot(db, match=match, result=result, market_odds=kwargs['market_odds'], captured_at=UTC_KO-timedelta(minutes=30))
        assert row.entry_status == 'MISSING_EXACT_TIMESTAMP'
        assert row.entry_snapshot_at is None


def test_snapshot_survives_prediction_replacement_and_database_rejects_edit(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    from backend.models.database import OuReplaySnapshot
    from backend.tools.migrate_ou_time_evidence import apply_schema
    path = tmp_path / 'immutable.db'
    engine = create_engine(f'sqlite:///{path}')
    Base.metadata.create_all(engine)
    with sqlite3.connect(path) as conn:
        apply_schema(conn)
    with sessionmaker(bind=engine)() as db:
        match = Match(id=1, home_team='A', away_team='B', league='Demo', match_date=KO)
        db.add(match)
        db.flush()
        pred = Prediction(match_id=1, prediction_type='over_under', prediction_value='Under 3.5')
        db.add(pred)
        result = _python_select_markets(**inputs())
        snapshot = persist_snapshot(db, match, result)
        db.commit()
        snapshot_id = snapshot.id
        db.delete(pred)
        db.commit()
        assert db.get(OuReplaySnapshot, snapshot_id).input_hash == result['_ou_replay']['input_hash']
        with pytest.raises(IntegrityError, match='immutable'):
            db.execute(text('UPDATE ou_replay_snapshots SET input_hash="changed" WHERE id=:id'), {'id': snapshot_id})
        db.rollback()


def test_production_economics_cannot_borrow_global_time_for_versioned_ou():
    from backend.services.best_bet_economics_service import build_economic_shadow
    kwargs = inputs()
    result = _python_select_markets(**deepcopy(kwargs))
    result['poisson_probs'] = kwargs['poisson_data']
    result['over_under'].update(quote_observed_at=None, gated=False)
    build_economic_shadow(result, kwargs['market_odds'])
    assert not result['over_under']['best_bet_eligible']


def test_value_detection_reads_structured_probability_not_reasoning_or_confidence(monkeypatch):
    from backend.services import odds_service
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        db.add(Match(id=1, home_team='A', away_team='B', league='Demo', match_date=KO))
        pred = Prediction(match_id=1, prediction_type='over_under', prediction_value='Over 2.5', confidence=.95,
                          model_probability=.01, probability_policy_version=PROBABILITY_POLICY_VERSION,
                          reasoning='model=99.0%', is_gated=False)
        db.add(pred)
        db.commit()
        monkeypatch.setattr(odds_service, 'get_odds_summary', lambda *_: inputs()['market_odds'])
        odds_service.detect_value_bets(1, db)
        assert pred.value_bet_edge == -.49
        assert not pred.is_value_bet
        pred.model_probability = None
        db.commit()
        odds_service.detect_value_bets(1, db)
        assert pred.value_bet_edge is None
        assert not pred.is_value_bet


def test_venue_ablation_uses_saved_pretransform_values_and_same_opponent_reference():
    from backend.core.ou_upstream import without_venue_blend, opponent_adjusted_lambdas
    before_h = {'xg_home_pm': 2.0, 'xga_home_pm': 1.0, 'xg_per_match': 1.2}
    before_a = {'xg_away_pm': 1.0, 'xga_away_pm': 2.0, 'xg_per_match': 1.8}
    home = {**before_h, 'xg_home_pm': 1.6, 'xga_home_pm': 1.5}
    away = {**before_a, 'xg_away_pm': 1.4, 'xga_away_pm': 1.5}
    reference = {'home': 1.4, 'away': 1.6}
    control = opponent_adjusted_lambdas(home, away, reference)
    for index, (s, before) in enumerate(((home, before_h), (away, before_a))):
        s['_ou_pre_venue'] = {'before': before, 'after': {k: s[k] for k in before}, 'blend': .5}
        s['_ou_opponent_reference'] = reference
        s['adj_lambda'] = control[index]
    h, a = without_venue_blend(home, away)
    assert (h['adj_lambda'], a['adj_lambda']) == opponent_adjusted_lambdas(before_h, before_a, reference)
    assert (home['adj_lambda'], away['adj_lambda']) == control


def test_math_only_cup_replay_never_calls_llm_and_matches_distribution(monkeypatch):
    from backend.services import llm_service
    monkeypatch.setattr(llm_service, '_react_predict', lambda **_: pytest.fail('math replay called LLM pipeline'))
    monkeypatch.setattr(llm_service, 'get_or_create_budget', lambda **_: pytest.fail('math replay allocated LLM budget'))
    kwargs = dict(home_team='A', away_team='B', home_stats={'xg_home_pm': 1.8, 'xg_per_match': 1.8},
                  away_stats={'xg_away_pm': 1.3, 'xg_per_match': 1.3}, h2h=[], match_league='FA Cup',
                  cup_context={'single_match': True}, ou_math_only=True, use_llm_turn1=False)
    baseline = llm_service.predict_match(**deepcopy(kwargs))
    again = llm_service.predict_match(**deepcopy(kwargs))
    ablated = llm_service.predict_match(**deepcopy(kwargs), ou_disabled_math_rules=('cup_dampen',))
    assert baseline['poisson_data']['total_distribution'] == again['poisson_data']['total_distribution']
    assert baseline['poisson_data']['total_distribution'] != ablated['poisson_data']['total_distribution']


def test_closing_fetch_uses_current_batch_not_old_database_ladder(monkeypatch):
    from backend.models.database import MatchOdds
    from backend.services import odds_service, ou_forward_evaluation_service
    from backend.scraper import oneXbet_odds
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        db.add(Match(id=1, home_team='A', away_team='B', league='Demo', match_date=KO))
        db.add(MatchOdds(match_id=1, source='1xbet', bookmaker='1xbet', market='totals',
                        home_odds=1.9, away_odds=1.9, over_under_line=3.5, fetched_at=UTC_KO-timedelta(hours=3)))
        db.commit()
        monkeypatch.setattr(oneXbet_odds, 'fetch_match_odds', lambda *_: [dict(source='1xbet', bookmaker='1xbet', market='totals', home_odds=1.9,
                               draw_odds=None, away_odds=1.9, over_under_line=2.5, handicap_line=None)])
        batches = []
        def capture(*args, **kwargs):
            batches.append(kwargs['closing_odds'])
            return dict(valid=0, retry_pending=0, missing_exact_quote=0, outside_window=0)
        monkeypatch.setattr(ou_forward_evaluation_service, 'capture_closing_snapshots', capture)
        odds_service.fetch_closing_odds(1, db)
        assert {r['line'] for r in batches[0]['totals_lines']} == {2.5}
        assert batches[0]['totals_lines'][0]['market_state'] == 'UNKNOWN'
        assert batches[0]['totals_lines'][0]['fetched_at']
        assert {r['line'] for r in odds_service.get_odds_summary(1, db)['totals_lines']} == {2.5, 3.5}


def test_entry_guard_blocks_ou_after_kickoff_even_with_an_old_valid_quote():
    from types import SimpleNamespace
    from backend.services.ou_forward_evaluation_service import enforce_entry_contract
    kwargs = inputs()
    result = _python_select_markets(**deepcopy(kwargs))
    result['poisson_probs'] = kwargs['poisson_data']
    result['best_bet'] = {'market': 'over_under'}
    reason = enforce_entry_contract(result, SimpleNamespace(match_date=KO), kwargs['market_odds'], captured_at=UTC_KO)
    assert reason == 'EXCLUDED_NOT_PRE_KICKOFF'
    assert result['best_bet'] is None
    assert not result['over_under']['best_bet_eligible']
    # Sebab gate harus terbaca dari data yang dipersist — alasan spesifiknya, bukan
    # satu string tetap yang menyembunyikan kuotasi/pra-kickoff/anchor/snapshot.
    assert result['over_under']['execution_status'] == 'EXCLUDED_NOT_PRE_KICKOFF'
    assert result['over_under']['gate_reason'] == 'EXCLUDED_NOT_PRE_KICKOFF'
    assert '[GATED: EXCLUDED_NOT_PRE_KICKOFF]' in result['over_under']['reasoning']


def test_entry_contract_verifies_canonical_probability_not_anchored_value(monkeypatch):
    """λ anchor <1 (produksi) menggeser `model_probability`; kontrak tak boleh memblokir.

    Bug produksi 2026-10-14: 5/5 pick O/U diblokir karena `model_probability`
    (ter-anchor) dibandingkan dengan probabilitas kanonik dari `total_distribution`.
    λ anchor hanya <1 di produksi (OU_MARKET_ANCHOR_LAMBDA=0.5), jadi suite ini tak
    pernah melihatnya.
    """
    from types import SimpleNamespace
    from backend.services import market_service as ms
    from backend.services.ou_forward_evaluation_service import enforce_entry_contract
    monkeypatch.setattr(ms, '_OU_MARKET_ANCHOR_LAMBDA_CFG', 0.5)
    kwargs = inputs()
    result = ms._python_select_markets(**kwargs)
    result['poisson_probs'] = kwargs['poisson_data']
    ou = result['over_under']
    canonical = ou['settlement_probabilities']['win']
    # Inilah kondisi yang dulu memicu blokir palsu: `model_probability` bergeser
    # dari probabilitas kanonik lebih dari toleransi kontrak (1e-12).
    assert abs(ou['model_probability'] - canonical) > 1e-12
    assert ou['model_probability'] == pytest.approx(0.5 * canonical + 0.5 * 0.5)
    captured = UTC_KO - timedelta(minutes=30)          # pra-kickoff, setelah quote
    assert enforce_entry_contract(
        result, SimpleNamespace(match_date=KO), kwargs['market_odds'], captured_at=captured) == 'VALID'
    # `block_execution` menimpa `execution_status` dengan alasannya — nilai yang tetap
    # `EXECUTABLE` membuktikan kontrak tidak memblokir.
    assert ou['execution_status'] == 'EXECUTABLE'
    assert 'INVALID_CANONICAL_OU_PROBABILITY' not in (ou.get('reasoning') or '')


def test_entry_contract_blocks_when_canonical_probability_drifts_from_distribution():
    from types import SimpleNamespace
    from backend.services.ou_forward_evaluation_service import enforce_entry_contract
    kwargs = inputs()
    result = _python_select_markets(**kwargs)
    result['poisson_probs'] = kwargs['poisson_data']
    result['best_bet'] = {'market': 'over_under'}
    ou = result['over_under']
    ou['settlement_probabilities'] = dict(
        ou['settlement_probabilities'], win=ou['settlement_probabilities']['win'] - .05)
    reason = enforce_entry_contract(result, SimpleNamespace(match_date=KO), kwargs['market_odds'],
                                    captured_at=UTC_KO - timedelta(minutes=30))
    assert reason == 'INVALID_CANONICAL_OU_PROBABILITY'
    assert ou['gated'] and not ou['best_bet_eligible']
    assert ou['execution_status'] == 'INVALID_CANONICAL_OU_PROBABILITY'
    assert ou['gate_reason'] == 'INVALID_CANONICAL_OU_PROBABILITY'
    assert '[GATED: INVALID_CANONICAL_OU_PROBABILITY]' in ou['reasoning']
    assert result['best_bet'] is None


def test_entry_contract_still_fails_closed_without_settlement_probabilities():
    """Item lama tanpa `settlement_probabilities` → fallback ke `model_probability`."""
    from types import SimpleNamespace
    from backend.services.ou_forward_evaluation_service import enforce_entry_contract
    kwargs = inputs()
    result = _python_select_markets(**kwargs)
    result['poisson_probs'] = kwargs['poisson_data']
    ou = result['over_under']
    ou.pop('settlement_probabilities')
    ou['model_probability'] = float(ou['model_probability']) + .05
    assert enforce_entry_contract(result, SimpleNamespace(match_date=KO), kwargs['market_odds'],
                                  captured_at=UTC_KO - timedelta(minutes=30)) == 'INVALID_CANONICAL_OU_PROBABILITY'
    assert ou['gated']


@pytest.mark.parametrize('rule', ['cup_dampen', 'cup_venue_blend'])
def test_complete_cup_snapshot_replays_upstream_ablation(rule):
    from backend.services.llm_service import predict_match
    from backend.core.prediction.selector_xga import _resolve_xga
    raw_h = {'xg_home_pm': 2., 'xg_per_match': 1.2, 'xga_home_pm': 1., 'xga_per_match': 1.5}
    raw_a = {'xg_away_pm': 1., 'xg_per_match': 1.8, 'xga_away_pm': 2., 'xga_per_match': 1.5}
    home, away = {**raw_h, 'xg_home_pm': 1.6, 'xga_home_pm': 1.25}, {**raw_a, 'xg_away_pm': 1.4, 'xga_away_pm': 1.75}
    for stats, before in ((home, raw_h), (away, raw_a)):
        stats['_ou_pre_venue'] = {'before': before, 'after': {k: stats[k] for k in before}, 'blend': .5}
    upstream = dict(home_team='A', away_team='B', home_stats=home, away_stats=away, h2h=[], match_league='FA Cup',
                    cup_context={'single_match': True}, market_odds=inputs()['market_odds'], use_llm_turn1=False)
    math_result = predict_match(**deepcopy(upstream), ou_math_only=True)
    kwargs = inputs()
    kwargs.update(poisson_data=math_result['poisson_data'], match_league='FA Cup', cup_context=upstream['cup_context'],
                  home_xg_home_pm=home['xg_home_pm'], away_xg_away_pm=away['xg_away_pm'])
    for side, stats in (('home', home), ('away', away)):
        kwargs[f'{side}_xga_pm'], kwargs[f'{side}_xga_source'] = _resolve_xga(stats, f'xga_{side}_pm', 'FA Cup')
    payload = _python_select_markets(**kwargs)['_ou_replay']
    payload['upstream_inputs'] = upstream
    before = deepcopy(payload)
    outcome = replay(payload, rule)
    assert outcome['status'] == 'REPLAYABLE'
    assert outcome['candidate_distribution'] != payload['selector_inputs']['poisson_data']['total_distribution']
    assert payload == before
    assert outcome['control']['over_under']['rule_trace']


def test_backup_pins_consistent_read_snapshot_while_source_receives_writes(tmp_path):
    from backend.tools.migrate_ou_time_evidence import consistent_backup
    source, backup = tmp_path/'live.db', tmp_path/'backup.db'
    with sqlite3.connect(source) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE events (id INTEGER, payload TEXT)')
        conn.executemany('INSERT INTO events VALUES (?,?)', [(i, 'a'*8192) for i in range(4)])
    writes = []
    def on_page(*_):
        if not writes:
            with sqlite3.connect(source) as writer:
                writer.execute('INSERT INTO events VALUES (?, ?)', (99, 'later'))
            writes.append(99)
    consistent_backup(source, backup, pages=1, progress=on_page)
    with sqlite3.connect(backup) as copy:
        assert copy.execute('SELECT count(*) FROM events').fetchone()[0] == 4
    with sqlite3.connect(source) as live:
        assert live.execute('SELECT count(*) FROM events').fetchone()[0] == 5
