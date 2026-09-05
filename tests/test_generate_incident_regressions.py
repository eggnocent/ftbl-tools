"""Regressions from the five-match generate batch of 2026-09-05."""
from datetime import datetime, timedelta, timezone
import threading
import time
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from backend.models.database import Base, Match
from backend.services.prediction_service import PredictionService
from backend.core.prediction.seasonal_stats_blend import blend_lambda_inputs
from backend.core.math.sc_features import compute_sc_features


def test_provider_totals_keep_their_own_denominator_through_repeated_blends():
    stats = {'matches_played': 25, 'sc_errors_leading_to_shot': 8,
             'sc_errors_leading_to_goal': 5, 'sc_penalties_committed': 0}
    for count in (1, 0, 12):
        stats = blend_lambda_inputs(stats, None, completed_matches=count, prior_source=None)
        assert stats['matches_played'] == count
        assert compute_sc_features(stats)['dvi'] == pytest.approx(.92)


def test_calendar_provider_label_included_but_other_season_and_future_excluded():
    engine = create_engine('sqlite:///:memory:'); Base.metadata.create_all(engine)
    with Session(engine) as db:
        for i, season in enumerate(('2026', 'K-League 1 2026', '2025-2026', 'K-League 1 2025', 'K-League 1 2026')):
            db.add(Match(id=i+1,league='K League 1',season=season,home_team='Pohang Steelers',away_team='Other',
                         status='finished',home_score=1,away_score=0,match_date=datetime(2026,3 if i<4 else 8,1)))
        target=Match(id=99,league='K League 1',season='2026',home_team='Pohang Steelers',away_team='Target',match_date=datetime(2026,7,1))
        db.add(target); db.commit()
        service=PredictionService(db,read_season='2026')
        count,_=service._seasonal_observed_rates(target,'Pohang Steelers','2026')
        assert count==2
        out=service._blend_one_early_season_stats({'stats_source':'arbitrated:sofascore_pit','league':'K League 1','xg_per_match':1.2},target,'Pohang Steelers',None)
        assert out['seasonal_blend']['current_completed_matches']==2


def test_deadline_returns_without_waiting_for_blocked_provider(monkeypatch):
    from backend.core import llm_runtime_policy as runtime
    from backend.core.prediction_llm_budget import PredictionLLMBudget,PredictionLLMBudgetConfig
    now=datetime.now(timezone.utc)
    budget=PredictionLLMBudget(prediction_id='deadline-test',match_id=1,created_at=now,absolute_deadline=now+timedelta(seconds=.15),
        config=PredictionLLMBudgetConfig(estimated_request_s=0,minimum_provider_budget_s=0))
    monkeypatch.setattr(runtime,'_open_until',0);monkeypatch.setattr(runtime,'_half_open_inflight',False)
    released=threading.Event()
    timer=threading.Timer(1.0,released.set);timer.start()
    start=time.monotonic()
    try:
        with pytest.raises(runtime.LLMDeferredError) as error:
            runtime.execute_canonical(lambda: released.wait(2),budget=budget)
        assert error.value.status=='LLM_DEADLINE_EXCEEDED'
        assert time.monotonic()-start < .7
    finally:
        released.set();timer.cancel()


def test_mirror_default_runner_supplies_generation_contract(monkeypatch):
    from backend.services import llm_service
    from backend.services.deepseek_v32_shadow_service import _default_assessment_runner
    from backend.core.deepseek_v32_shadow_mirror import load_v32_shadow_mirror_config
    from backend.core.deepseek_compact_candidate import candidate_identity_for_cap
    def producer(**kwargs):
        cfg=kwargs['config']
        assert cfg.get('runtime_authorization')=='RESEARCH_SHADOW_ONLY'
        assert cfg.get('production_assignment_allowed') is False
        assert candidate_identity_for_cap(cfg,512)['treatment_id']==load_v32_shadow_mirror_config()['treatment_id']
        return {'validation_status':'VALID'}
    monkeypatch.setattr(llm_service,'_candidate_compact_assessment_v32',producer)
    assert _default_assessment_runner({'candidate':{},'evidence_snapshot':{}},config=load_v32_shadow_mirror_config())['validation_status']=='VALID'


@pytest.mark.parametrize('content,expected', [('', 'EMPTY_LLM_RESPONSE'), ('  ', 'EMPTY_LLM_RESPONSE'), ('not json', 'INVALID_LLM_JSON')])
def test_assessment_parse_failure_keeps_stable_status_and_provider_facts(monkeypatch, content, expected):
    from backend.services import llm_service as llm
    monkeypatch.setattr(llm,'evidence_for_prompt',lambda *a,**k:[{'evidence_id':'e1'}])
    monkeypatch.setattr(llm,'execute_canonical',lambda call,**k:(call(),{'latency_ms':3}))
    monkeypatch.setattr(llm,'chat_structured_logprobs',lambda **k:(content,None))
    monkeypatch.setattr(llm,'get_last_response_metadata',lambda:{'finish_reason':'stop','reasoning_tokens':416,'visible_content_chars':len(content)})
    out=llm._candidate_shadow_assessment(candidate={'subject_id':'c','selection':'Home'},evidence_snapshot={'evidence_snapshot_id':'e'},use_case='1x2_context',model='test')
    assert out['validation_status']==expected
    assert out['provider_runtime']['reasoning_tokens']==416
    assert out['raw']['policy_eligible'] is False


def test_final_readiness_reflects_economic_rejection_and_preserves_prior_candidate():
    from backend.services.prediction_readiness_service import finalize_best_bet_readiness
    before={'selection_status':'ACTIVE','candidate_market':'asian_handicap','ready_for_probability_model':True}
    final=finalize_best_bet_readiness(before, {'best_bet':None,'best_bet_suppressed':{'blocking_reason_codes':['ROBUST_EV_NO_EXECUTABLE_POSITIVE_CONTRACT']}})
    assert final['selection_status']=='SUPPRESSED'
    assert final['candidate_market'] is None
    assert final['ready_for_probability_model'] is True
    assert before['selection_status']=='ACTIVE'
    active=finalize_best_bet_readiness(before, {'best_bet':{'market':'btts'}})
    assert active['selection_status']=='ACTIVE' and active['candidate_market']=='btts'


def test_empty_structured_answer_retries_once_without_increasing_token_cap():
    from types import SimpleNamespace
    from backend.core.llm_provider import _call_with_truncation_retry
    calls=[]
    def provider(**kwargs):
        calls.append(dict(kwargs))
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop', message=SimpleNamespace(
            content='' if len(calls)==1 else '{"assessment":"unavailable"}', tool_calls=None))])
    response=_call_with_truncation_retry(provider,{'max_tokens':350,'response_format':{'type':'json_object'}},'max_tokens',None)
    assert len(calls)==2
    assert calls[0]['max_tokens']==calls[1]['max_tokens']==350
    assert response.choices[0].message.content


def test_fixture_refresh_normalizes_match_without_rewriting_provider_payload(monkeypatch):
    from backend.api.routes import _persist_fixture_competition_context
    from backend.services import competition_state_ingestion,domestic_cup_ingestion_service
    monkeypatch.setattr(competition_state_ingestion,'persist_fixture_competition_evidence',lambda *args:{})
    monkeypatch.setattr(domestic_cup_ingestion_service,'persist_fixture_domestic_cup_evidence',lambda *args:{})
    m=Match(id=1,league='K League 1',season='K-League 1 2026',home_team='A',away_team='B')
    payload={'season':'K-League 1 2026','provider':'sofascore'}
    _persist_fixture_competition_context(None,m,payload)
    assert m.season=='2026'
    assert payload['season']=='K-League 1 2026'


def test_worker_transfers_provider_metadata_and_passes_remaining_http_timeout(monkeypatch):
    from types import SimpleNamespace
    from backend.core import llm_runtime_policy as runtime, llm_provider
    from backend.core.prediction_llm_budget import PredictionLLMBudget, PredictionLLMBudgetConfig
    now = datetime.now(timezone.utc)
    budget = PredictionLLMBudget(prediction_id='metadata-test', match_id=1, created_at=now,
        absolute_deadline=now+timedelta(seconds=5),
        config=PredictionLLMBudgetConfig(estimated_request_s=0, minimum_provider_budget_s=0))
    monkeypatch.setattr(runtime, '_open_until', 0)
    monkeypatch.setattr(runtime, '_half_open_inflight', False)
    def provider(**kwargs):
        assert 0 < kwargs['timeout'] <= 5
        llm_provider.restore_call_metadata({'completion_tokens': 12}, {'max_tokens': 350})
        return SimpleNamespace(choices=[])
    runtime.execute_canonical(lambda: llm_provider._call_with_truncation_retry(
        provider, {'max_tokens': 350}, 'max_tokens', None), budget=budget)
    assert llm_provider.get_last_response_metadata()['completion_tokens'] == 12
    assert llm_provider.get_last_request_metadata()['max_tokens'] == 350
