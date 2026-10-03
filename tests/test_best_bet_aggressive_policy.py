from copy import deepcopy
from datetime import datetime, timedelta, timezone
import pytest


def fixture():
    result={'poisson_probs': {'p1x2': {'home':55.,'draw':25.,'away':20.},
        'total_distribution': {'2':.45,'3':.55},'margin_distribution': {'1':.55,'0':.25,'-1':.2}},
        '1x2': {'prediction':'Home'},
        'btts': {'prediction':'Yes','model_probability':.6,'gated':True,'gate_reason':'confidence'},
        'over_under':{'prediction':'Under','line':3.5,'gated':True},
        'bb_excluded_markets':['1x2','btts','over_under']}
    context={'kickoff_wib':'2026-09-06T19:00:00','captured_at':'2026-09-06T10:00:00',
             'input_eligible':True,'analysis_only':False,'blocking_reasons':[]}
    quotes={'exact_best_bet_quotes':[
        {'market':'btts','home':1.8,'away':1.9,'bookmaker':'1xBet','observed_at':'2026-09-06T09:58:00'},
        {'market':'h2h','home':1.9,'draw':3.,'away':4.,'bookmaker':'1xBet','observed_at':'2026-09-06T09:58:00'},
        {'market':'totals','line':2.5,'home':2.,'away':1.8,'bookmaker':'1xBet','observed_at':'2026-09-06T09:58:00'}]}
    return result,quotes,context


def test_prefiltered_markets_are_ineligible_without_mutating_analysis():
    """A match-level Best Bet exclusion is a gate, even for positive EV."""
    from backend.services.best_bet_aggressive_service import build_candidates
    result,quotes,context=fixture(); result['btts']['gated']=False; before=deepcopy(result)
    diagnostic=build_candidates(result,quotes,context)
    yes=next(c for c in diagnostic['candidates'] if c['selection']=='Yes')
    assert not yes['eligible'] and yes['net_expected_value']==pytest.approx(.075)
    assert yes['robust_expected_value']<.02
    assert 'BEST_BET_EXCLUDED_FOR_MATCH' in yes['reasons']
    assert diagnostic['best'] is None
    assert diagnostic['selection_status'] == 'NO_BET'
    assert not any(c['market'] in {'1x2','eu_handicap','double_chance'} for c in diagnostic['candidates'])
    assert diagnostic['coverage']['input_eligible'] is True
    assert result==before


@pytest.mark.parametrize('change',[{'observed_at':'2026-09-06T10:01:00'},
    {'observed_at':None},{'market_state':'LIVE'},{'bookmaker':'other'}, {'home':float('nan'),'away':None}])
def test_invalid_quotes_never_become_candidates(change):
    from backend.services.best_bet_aggressive_service import build_candidates
    result,quotes,context=fixture();quotes['exact_best_bet_quotes']=quotes['exact_best_bet_quotes'][:1]
    quotes['exact_best_bet_quotes'][0].update(change)
    assert not build_candidates(result,quotes,context)['candidates']


def test_negative_ev_never_forced_for_coverage_and_denominator_retained():
    from backend.services.best_bet_aggressive_service import build_candidates
    result,quotes,context=fixture();quotes['exact_best_bet_quotes']=quotes['exact_best_bet_quotes'][:1]
    quotes['exact_best_bet_quotes'][0].update(home=1.3,away=1.3)
    diagnostic=build_candidates(result,quotes,context)
    assert diagnostic['coverage']['input_eligible'] is True
    assert diagnostic['best'] is None
    context['input_eligible']=False
    assert not build_candidates(result,quotes,context)['candidates']


def test_gate_advice_belongs_to_exact_analysis_contract():
    from backend.services.best_bet_aggressive_service import build_candidates
    result, quotes, context = fixture()
    result['btts']['gate_reason'] = 'xga_low'
    result['over_under']['gate_reason'] = 'OU-EdgeFloor: Under 3.5'
    candidates = build_candidates(result, quotes, context)['candidates']
    yes = next(c for c in candidates if c['selection'] == 'Yes')
    assert not any(c['selection'] == 'No' for c in candidates)
    assert 'xga_low' in yes['preference_advisories']
    assert not yes['eligible']
    for candidate in candidates:
        if candidate['market'] == 'over_under':
            assert not any('OU-EdgeFloor' in a for a in candidate['preference_advisories'])


def test_stage_deadline_leaves_final_selector_budget(monkeypatch):
    from backend.core.prediction_llm_budget import PredictionLLMBudget,PredictionLLMBudgetConfig,LLMBudgetError
    now=datetime(2026,9,6,tzinfo=timezone.utc)
    clock=[now]
    budget=PredictionLLMBudget(prediction_id='reserve',match_id=1,created_at=now,absolute_deadline=now+timedelta(seconds=90),
        config=PredictionLLMBudgetConfig(minimum_provider_budget_s=0))
    monkeypatch.setattr(budget,'_now',lambda:clock[0])
    budget.reserve_final_selection(30)
    budget.admit_logical(purpose='evidence_assessment',priority='P0',logical_id='evidence')
    budget.reserve_provider_attempt(logical_id='evidence')
    clock[0]=now+timedelta(seconds=61)
    with pytest.raises(LLMBudgetError,match='LLM_STAGE_DEADLINE_EXCEEDED'):
        budget.assert_response_usable(logical_id='evidence')
    assert budget.status=='ACTIVE'
    budget.admit_logical(purpose='deepseek_best_bet_selection',priority='P0',logical_id='final')
    budget.reserve_provider_attempt(logical_id='final')
    assert budget.deadline_for('final')==budget.absolute_deadline


def test_displayed_contract_publishes_and_revalidates_after_analysis_gate():
    from backend.services.best_bet_economics_service import apply_configured_selector
    from backend.services.deepseek_best_bet_service import select_validated_candidate
    from backend.services.ou_forward_evaluation_service import block_execution
    from backend.services.best_bet_aggressive_service import validate_published
    result,quotes,context=fixture();result['_best_bet_context']=context
    result['bb_excluded_markets'].remove('over_under')
    result['over_under'].update(prediction='Over',line=2.5,gated=False,confidence=.67,edge=8.5,implied_source='market_average')
    diagnostic=apply_configured_selector(result,quotes)
    candidate=next(c for c in diagnostic['candidates'] if c['market']=='over_under' and c['eligible'])
    select_validated_candidate(result,diagnostic,chooser=lambda _: {
        'selected_candidate_id':candidate['market_candidate_id'],
        'risk_summary':'Under 2.5 has a half-loss outcome.',
    })
    assert result['best_bet']['selection']=='Over 2.5'
    assert result['over_under']['prediction']=='Over' and result['over_under']['line']==2.5
    assert result['best_bet']['confidence'] == .67
    assert result['best_bet']['edge'] is None
    assert result['best_bet']['reference_edge_pp'] == 8.5
    assert result['best_bet']['reference_edge_source'] == 'market_average'
    assert result['best_bet']['execution_expected_value'] == pytest.approx(candidate['expected_value'])
    assert result['best_bet']['execution_net_expected_value'] == pytest.approx(candidate['net_expected_value'])
    assert result['best_bet']['execution_quote_odds'] == candidate['odds']
    assert result['best_bet']['deepseek_risk_summary'] == 'Possible settlements: full win, full loss.'
    assert result['deepseek_best_bet']['risk_summary'] == result['best_bet']['deepseek_risk_summary']
    assert result['best_bet']['price_edge'] == pytest.approx(
        candidate['odds'] / candidate['fair_odds'] - 1)
    validate_published(result,quotes,now=datetime.fromisoformat('2026-09-06T10:00:01'))
    assert result['best_bet']['selection']=='Over 2.5'
    block_execution(result,'MISSING_ANALYSIS_LINE_QUOTE')
    validate_published(result,quotes,now=datetime.fromisoformat('2026-09-06T10:00:02'))
    assert result['best_bet'] is None


def test_dynamic_exclusion_blocks_published_pick_at_final_validation():
    from backend.services.best_bet_aggressive_service import build_candidates, validate_published
    from backend.services.deepseek_best_bet_service import select_validated_candidate

    result, quotes, context = fixture()
    result['_best_bet_context'] = context
    result['bb_excluded_markets'].remove('btts')
    result['btts'].update(gated=False)
    diagnostic = build_candidates(result, quotes, context)
    candidate = next(c for c in diagnostic['candidates'] if c['market'] == 'btts' and c['eligible'])
    select_validated_candidate(result, diagnostic, chooser=lambda _: {'selected_candidate_id': candidate['market_candidate_id']})
    result['bb_excluded_markets'].append('btts')
    validate_published(result, quotes, now=datetime.fromisoformat('2026-09-06T10:00:01'))
    assert result['best_bet'] is None
    assert result['best_bet_selection_status'] == 'NO_BET'


def test_dynamic_exclusion_added_during_selection_blocks_publication():
    from backend.services.best_bet_aggressive_service import build_candidates
    from backend.services.deepseek_best_bet_service import select_validated_candidate

    result, quotes, context = fixture()
    result['bb_excluded_markets'].remove('btts')
    result['btts'].update(gated=False)
    diagnostic = build_candidates(result, quotes, context)
    candidate = next(c for c in diagnostic['candidates'] if c['market'] == 'btts' and c['eligible'])
    result['bb_excluded_markets'].append('btts')
    with pytest.raises(ValueError, match='excluded from Best Bet'):
        select_validated_candidate(result, diagnostic, chooser=lambda _: {'selected_candidate_id': candidate['market_candidate_id']})
    assert result['best_bet'] is None
    assert result['best_bet_suppressed']['blocking_reason_codes'] == ['BEST_BET_EXCLUDED_FOR_MATCH']


def test_provider_attempt_audit_records_the_enforced_stage_deadline(monkeypatch):
    """Attempt audit harus membawa batas yang DITEGAKKAN, bukan `absolute_deadline`.

    Ringkasan canary membaca field ini untuk melaporkan `provider_time_available_ms`.
    Kalau ia absen (atau berisi absolute deadline), log kembali menerbitkan "waktu
    tersedia" yang bertentangan dengan klasifikasi deadline-nya sendiri — persis
    yang terjadi pada run 2026-09-20.

    Pembagiannya: call non-final (mis. research P2) dipotong reserve final-selection;
    canary `1x2_context` DAN selektor best-bet keduanya final → pakai jatah penuh.
    """
    from backend.core.prediction_llm_budget import PredictionLLMBudget,PredictionLLMBudgetConfig
    now=datetime(2026,9,20,11,22,tzinfo=timezone.utc)
    budget=PredictionLLMBudget(prediction_id='stage-audit',match_id=49008,created_at=now,
        absolute_deadline=now+timedelta(seconds=90),
        config=PredictionLLMBudgetConfig(minimum_provider_budget_s=0))
    monkeypatch.setattr(budget,'_now',lambda:now)
    budget.reserve_final_selection(30)
    budget.admit_logical(purpose='consensus_probe',priority='P2',logical_id='probe')
    budget.reserve_provider_attempt(logical_id='probe')
    budget.admit_logical(purpose='1x2_context_assessment',priority='P0',logical_id='critical')
    budget.reserve_provider_attempt(logical_id='critical')
    budget.admit_logical(purpose='deepseek_best_bet_selection',priority='P0',logical_id='final')
    budget.reserve_provider_attempt(logical_id='final')
    events={row['logical_id']:row for row in budget.snapshot()['attempts']}
    # Non-final kehilangan jatah reserve; canary & selektor final TIDAK.
    assert events['probe']['deadline_at']==(now+timedelta(seconds=60)).isoformat()
    assert events['critical']['deadline_at']==budget.absolute_deadline.isoformat()
    assert events['final']['deadline_at']==budget.absolute_deadline.isoformat()
    assert all(events[k]['deadline_at']==budget.deadline_for(k).isoformat() for k in events)


def test_real_worker_stage_timeout_does_not_cancel_final_selector(monkeypatch):
    import threading
    from backend.core import llm_runtime_policy as runtime
    from backend.core.prediction_llm_budget import PredictionLLMBudget,PredictionLLMBudgetConfig
    now=datetime.now(timezone.utc)
    budget=PredictionLLMBudget(prediction_id='stage-worker',match_id=1,created_at=now,
        absolute_deadline=now+timedelta(seconds=3),config=PredictionLLMBudgetConfig(minimum_provider_budget_s=0))
    budget.reserve_final_selection(2.8)
    monkeypatch.setattr(runtime,'_open_until',0)
    monkeypatch.setattr(runtime,'_half_open_inflight',False)
    release=threading.Event()
    try:
        # `canonical_turn1` = worker P0 NON-final: ia dipotong reserve dan mati di
        # stage deadline. (`1x2_context` kini final, jadi bukan kendaraan yang tepat
        # untuk menguji kematian worker non-final.)
        with pytest.raises(runtime.LLMDeferredError) as error:
            runtime.execute_canonical(lambda:release.wait(3),budget=budget,purpose='canonical_turn1',priority='P0')
        assert error.value.status=='LLM_STAGE_DEADLINE_EXCEEDED'
        assert budget.status=='ACTIVE'
        value,_=runtime.execute_canonical(lambda:'selected',budget=budget,purpose='deepseek_best_bet_selection',priority='P0')
        assert value=='selected'
    finally:
        release.set()


def test_frozen_decision_settles_and_coverage_keeps_negative_ev_denominator():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.models.database import Base,Match,BestBetDecisionSnapshot
    from backend.services.best_bet_economics_service import apply_configured_selector,capture_economic_shadow
    from backend.services.deepseek_best_bet_service import select_validated_candidate
    from backend.services.best_bet_coverage_service import coverage_report
    from backend.services.best_bet_forward_evaluation_service import settle_finished_best_bet_snapshots
    engine=create_engine('sqlite:///:memory:');Base.metadata.create_all(engine)
    with Session(engine) as db:
        for ident in (1,2):
            match=Match(id=ident,home_team='H',away_team='A',league='Liga Uji',match_date=datetime(2026,9,6,19),status='finished',home_score=2,away_score=1)
            db.add(match);db.flush()
            result,quotes,context=fixture();result['_best_bet_context']=context
            result['bb_excluded_markets'].remove('over_under')
            result['over_under'].update(prediction='Over',line=2.5,gated=False)
            if ident==2:
                quotes['exact_best_bet_quotes']=quotes['exact_best_bet_quotes'][:1]
                quotes['exact_best_bet_quotes'][0].update(home=1.3,away=1.3)
            diagnostic=apply_configured_selector(result,quotes)
            if ident==1:
                selected=next(c for c in diagnostic['candidates'] if c['market']=='over_under' and c['eligible'])
                select_validated_candidate(result,diagnostic,chooser=lambda _: {'selected_candidate_id':selected['market_candidate_id']})
            else:
                result['deepseek_best_bet']={'validated':False,'reason':'NO_EXECUTABLE_CANDIDATE'}
            row=capture_economic_shadow(db,match=match,result=result,market_odds=quotes)
            row.computed_at=datetime(2026,9,6,10)
        db.commit()
        stats=settle_finished_best_bet_snapshots(db)
        assert stats=={'settled':1,'unsettleable':0}
        assert settle_finished_best_bet_snapshots(db)=={'settled':0,'unsettleable':0}
        report=coverage_report(db,now=datetime(2026,9,7))
        assert report['input_eligible_fixtures']==2 and report['best_bet_fixtures']==1
        assert report['coverage']==.5 and report['roi']==1
        # Later regeneration must not erase the original no-bet from coverage.
        db.add(BestBetDecisionSnapshot(match_id=2,decision_id='retry',selector_arm='deepseek',
            policy_version='displayed_markets_net_ev_v3',computed_at=datetime(2026,9,6,11),
            selection_status='PRODUCTION_PICK',active_market='btts',candidate_payload={'coverage':{'input_eligible':True}}))
        db.commit()
        assert coverage_report(db,now=datetime(2026,9,7))['coverage']==.5
        # A retry cannot become a new first observation after the original
        # decision leaves the rolling reporting window.
        shifted = coverage_report(db, days=1, now=datetime(2026,9,7,10,30))
        assert shifted['input_eligible_fixtures'] == 0
        assert shifted['coverage'] is None


def test_quote_summary_uses_single_latest_bookmaker_price():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend.models.database import Base,Match,MatchOdds
    from backend.services.odds_service import get_odds_summary
    engine=create_engine('sqlite:///:memory:');Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Match(id=1,home_team='H',away_team='A',league='Liga Uji'));db.flush()
        for ident,book,price in ((1,'1xBet',1.8),(2,'1xBet',1.9),(3,'Other',3.0)):
            # `source` sengaja NETRAL: `_is_1xbet` meng-OR bookmaker dan source,
            # jadi ini menguji identifikasi lewat BOOKMAKER, bukan lewat source.
            db.add(MatchOdds(id=ident,match_id=1,source='test',bookmaker=book,market='h2h',
                home_odds=price,draw_odds=3.,away_odds=4.,fetched_at=datetime(2026,9,6,10,0,ident)))
        db.flush()
        exact=get_odds_summary(1,db)['exact_best_bet_quotes']
        assert len(exact)==1 and exact[0]['home']==1.9 and exact[0]['quote_row_id']==2


def _results_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.models.database import Base, BestBetDecisionSnapshot, Match
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team='H', away_team='A', league='Liga Uji',
                 status='finished', home_score=2, away_score=1))
    db.add(BestBetDecisionSnapshot(match_id=1, decision_id='d1', selector_arm='deepseek',
        policy_version='displayed_markets_net_ev_v3', selection_status='PRODUCTION_PICK',
        active_market='btts', active_selection='Yes', active_odds=1.8))
    db.commit()
    return db


def test_results_processing_settles_the_best_bet_ledger():
    """Tanpa ini ledger tetap PENDING selamanya dan coverage tak punya ROI.

    Sebelum perbaikan, satu-satunya pemanggil settlement adalah CLI manual —
    sehingga policy agresif menambah volume taruhan tanpa jalur umpan balik.
    """
    from backend.api.routes import _evaluate_finished_matches
    from backend.models.database import BestBetDecisionSnapshot
    db = _results_db()
    payload = _evaluate_finished_matches(db)
    assert payload['best_bet_settlement'] == {'settled': 1, 'unsettleable': 0}
    row = db.query(BestBetDecisionSnapshot).one()
    assert row.settlement_status == 'SETTLED' and row.profit_units == pytest.approx(.8)
    # Idempoten: pemicu berjalan tiap scrape, bukan sekali.
    assert _evaluate_finished_matches(db)['best_bet_settlement'] == {'settled': 0, 'unsettleable': 0}


def test_accuracy_contract_is_preserved_and_settlement_failure_is_contained(monkeypatch):
    """KONTROL: ledger tak boleh menjatuhkan penilaian akurasi.

    Tanpa test ini, implementasi yang memanggil settlement tanpa isolasi juga
    lolos hijau — dan satu error ledger akan menghentikan `check_accuracy`
    di `/scrape/espn/all`, yaitu jalur hasil pertandingan untuk SELURUH liga.
    """
    from backend.api import routes
    from backend.services import best_bet_forward_evaluation_service as forward
    db = _results_db()
    baseline = routes._evaluate_finished_matches(db)
    assert {'checked', 'correct', 'accuracy', 'accuracy_pct'} <= set(baseline)

    def _boom(*_a, **_k):
        raise RuntimeError('ledger down')

    monkeypatch.setattr(forward, 'settle_finished_best_bet_snapshots', _boom)
    payload = routes._evaluate_finished_matches(db)
    assert 'error' in payload['best_bet_settlement']
    assert {'checked', 'correct', 'accuracy', 'accuracy_pct'} <= set(payload)
