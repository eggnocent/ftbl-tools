from datetime import datetime
import importlib.util
import json
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]

def module(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/'reports'/f'{name}.py')
    obj=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def test_archived_ladder_requires_its_own_time_before_capture_and_kickoff():
    run=module('rerun_ou_three_weeks')
    quote={'line':2.5,'over':1.9,'under':1.9,'implied_over':.5,'implied_under':.5,'fetched_at':'2026-08-14T16:00:00Z'}
    raw={'fetched_at':'2026-08-14T16:00:00Z','totals_lines':[quote,{**quote,'line':3.5,'fetched_at':None},{**quote,'line':4.5,'fetched_at':'2026-08-14T17:01:00Z'}]}
    summary,excluded=run.archived_quotes(json.dumps(raw),datetime(2026,8,15),datetime(2026,8,14,16,5))
    assert [r['line'] for r in summary['totals_lines']]==[2.5]
    assert {r['reason'] for r in excluded}=={'MISSING_EXACT_TIMESTAMP','EXCLUDED_NOT_PRE_KICKOFF'}
    assert summary['totals']['line']==2.5


def test_quality_rejects_a_single_missing_team_lambda_as_complete():
    run=module('rerun_ou_three_weeks')
    assert run.stats_quality({'home_stats':{'xg_home_pm':1.4},'away_stats':{}})['status']=='DEFAULT_LAMBDA_INPUT'
    assert run.stats_quality({'home_stats':{'adj_lambda':1.4},'away_stats':{'xg_per_match':1.1}})['status']=='RECONSTRUCTED_INPUTS_AVAILABLE'


def test_matched_comparison_uses_same_fixtures_and_keeps_gated_zero_stakes():
    report=module('summarize_ou_three_week_rerun')
    def row(odds_available=True):
        return {'old':{'selection':'Under 3.5','outcome':'WIN','is_gated':'0','pnl':'.8','model_probability':.7,'validated_exact_quote':True},
          'latest':{'selection':'Over 2.5','actual':0,'gated':True,'pnl':-1 if odds_available else None,'model_probability':.6,'brier':.36},
          'legacy_reconstructed':{'selection':'Over 2.5','actual':0,'gated':False,'pnl':-1 if odds_available else None,'model_probability':.62,'brier':.3844},
          'fixed_contracts':{line:{'actual':0,'canonical':.6,'legacy':.62,'market':.5 if odds_available else None} for line in ('2.5','3.5')}}
    result=report.compare([row(),row(False)])
    assert result['matched_exact_quote_n']==1
    assert result['matched_quotes']['old']['n']==result['matched_quotes']['latest']['n']==1
    assert result['paired_ungated_policy_delta_vs_legacy_reconstructed']['pnl_units']==1
    assert result['matched_quotes_ungated_each_arm']['latest']['n']==0


def test_stored_pnl_cannot_enter_matched_comparison_with_missing_or_changed_quote():
    report=module('summarize_ou_three_week_rerun')
    row={'old':{'selection':'Under 3.5','entry_odds':'1.8'}}
    report.validate_old_quote(row,{'totals_lines':[{'line':2.5,'under':1.8}]})
    assert not row['old']['validated_exact_quote']
    report.validate_old_quote(row,{'totals_lines':[{'line':3.5,'under':1.75}]})
    assert not row['old']['validated_exact_quote']
    report.validate_old_quote(row,{'totals_lines':[{'line':3.5,'under':1.8}]})
    assert row['old']['validated_exact_quote']
