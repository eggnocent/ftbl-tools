"""Offline reconstructed O/U comparison. Never writes production or claims exact historical replay."""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import copy
import csv
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
COHORT = ROOT/'reports/ou_results_2026-08-15_to_2026-09-04.csv'
OUT = ROOT/'reports/ou_rerun_2026-08-15_to_2026-09-04'


def hash_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def load_json(value):
    try:
        return json.loads(value or '{}')
    except (ValueError, TypeError):
        return {}


class Captured(BaseException):
    def __init__(self, inputs, result):
        self.inputs, self.result = inputs, result


class FixtureTimeout(BaseException):
    pass


def init_worker(database, out):
    global MODELS, PS, ORIGINAL, SESSION, SERVICE
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.models import database as models
    logging.basicConfig(filename=str(Path(out)/'worker.log'), level=logging.WARNING)
    uri = f'file:{Path(database).resolve()}?mode=ro&immutable=1'
    def connect():
        c = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=20)
        c.execute('PRAGMA query_only=ON')
        return c
    engine = create_engine('sqlite://', creator=connect)
    models.engine = engine
    models.SessionLocal = sessionmaker(bind=engine, autoflush=False)
    # Fail closed even if an auxiliary service tries an external provider.
    def deny(*args, **kwargs):
        raise RuntimeError('NETWORK_DISABLED_FOR_OFFLINE_REPLAY')
    socket.socket.connect = deny
    socket.create_connection = deny
    from backend.services import prediction_service as ps
    MODELS, PS, ORIGINAL, SESSION = models, ps, ps.predict_match, models.SessionLocal
    SERVICE = None
    def expired(*_):
        raise FixtureTimeout()
    signal.signal(signal.SIGALRM, expired)


def archived_quotes(raw, kickoff, captured):
    from backend.core.ou_evidence import entry_status
    summary = copy.deepcopy(load_json(raw))
    valid, excluded = [], []
    for q in summary.get('totals_lines') or []:
        reason = entry_status(kickoff, q.get('fetched_at'), captured, q.get('market_state', 'UNKNOWN'))
        executable = all(isinstance(q.get(k), (int,float)) and math.isfinite(q[k]) for k in ('line','over','under','implied_over','implied_under'))
        if reason == 'VALID' and executable and q['over']>1 and q['under']>1:
            valid.append(q)
        else:
            excluded.append({'line': q.get('line'), 'reason': reason if reason!='VALID' else 'INVALID_QUOTE'})
    summary['totals_lines'] = valid
    summary['totals'] = next((q for q in valid if q['line']==2.5), {})
    return summary, excluded


def stats_quality(inputs):
    result = {}
    for side, venue in (('home','home'),('away','away')):
        s = inputs.get(f'{side}_stats') or {}
        keys = ('adj_lambda',f'xg_{venue}_pm','xg_per_match')
        native = any(isinstance(s.get(k),(int,float)) and math.isfinite(s[k]) and s[k]>0 for k in keys)
        result[side] = {'lambda_input_available':native,'lambda_inputs':{k:s.get(k) for k in keys},
                        'matches_played':s.get('matches_played'),'stats_source':s.get('stats_source'),
                        'source_observed_at':s.get('source_observed_at') or s.get('observed_at')}
    result['status'] = 'RECONSTRUCTED_INPUTS_AVAILABLE' if all(result[s]['lambda_input_available'] for s in ('home','away')) else 'DEFAULT_LAMBDA_INPUT'
    return result


def evaluate_pick(item, pd, quotes, total):
    from backend.core.ou_probability import probability
    from backend.core.bet_candidate import settlement_economics
    from backend.services.ou_forward_evaluation_service import _exact_totals_quote, _asian_total_result
    direction, line = item.get('prediction'), float(item.get('line') or 2.5)
    quote = _exact_totals_quote(quotes, line, direction)
    p = item.get('model_probability')
    actual = int(total>line) if direction=='Over' else int(total<line)
    settlement, mult = _asian_total_result(total,line,direction)
    pnl = ((quote['odds']-1)*mult if mult>0 else mult) if quote else None
    ev = settlement_economics(market='over_under',selection=direction,line=line,odds=quote['odds'],distribution=pd['total_distribution'])['python_expected_return'] if quote else None
    return {'selection':f'{direction} {line:g}', 'direction':direction, 'line':line,
            'model_probability':p,'confidence':item.get('confidence'),'gated':bool(item.get('gated')),
            'gate_reason':item.get('gate_reason'),'economics_status':item.get('economics_status'),
            'best_bet_eligible':bool(item.get('best_bet_eligible')), 'edge':item.get('edge'),
            'entry_odds':quote['odds'] if quote else None,'market_probability':quote['devig_implied'] if quote else None,
            'actual':actual,'outcome':settlement,'pnl':pnl,'canonical_ev':ev,
            'brier':(p-actual)**2 if p is not None else None,
            'ungated_strategy_pnl':pnl if not item.get('gated') else 0.0,
            'reasoning':item.get('reasoning'),'rule_trace':item.get('rule_trace')}


def run_fixture(record, database, out):
    global SERVICE
    mid = int(record['match_id'])
    started=time.monotonic()
    dest=Path(out)/'fixtures'/f'{mid}.json'
    if dest.exists():
        return load_json(dest.read_text())
    output={'match_id':mid,'prediction_id':int(record['prediction_id']),'fixture':record['home_team']+' vs '+record['away_team'],
            'match_date':record['match_date'],'league':record['league'],'status':'ERROR',
            'old':{k:record.get(k) for k in ('selection','outcome','confidence','is_gated','entry_odds','pnl')}}
    signal.alarm(180)
    with SESSION() as db:
        try:
            match=db.get(MODELS.Match,mid)
            pred=db.get(MODELS.Prediction,int(record['prediction_id']))
            if not match or not pred or pred.match_id!=mid:
                raise ValueError('FROZEN_PREDICTION_NOT_FOUND')
            quotes, excluded=archived_quotes(pred.odds_at_prediction,match.match_date,pred.created_at)
            output['quote_exclusions']=excluded
            output['exact_prematch_lines']=[q['line'] for q in quotes['totals_lines']]
            oldprob=PS.odds_service._parse_model_prob(pred)
            output['old']['model_probability']=oldprob
            output['snapshot_feature_keys']=list(load_json(pred.feature_snapshot))
            output['old_input_snapshot_complete']=False
            def capture(**kwargs):
                kwargs['market_odds']=quotes
                kwargs['use_llm_turn1']=False
                kwargs['vote_shadow']=False
                kwargs['v32_shadow_mirror']=False
                for key in ('production_canary_assignment','paper_trading_assignment','shadow_collection_assignment'):
                    kwargs[key]=None
                frozen=copy.deepcopy(kwargs)
                result=ORIGINAL(**kwargs)
                raise Captured(frozen,result)
            PS.predict_match=capture
            # A service owns ORM-backed player caches. Never reuse those across
            # rolled-back sessions: detached rows silently drop player inputs.
            SERVICE=PS.PredictionService(db)
            SERVICE._read_season=match.season
            result=SERVICE.predict_by_match_id(mid,backtest=True,persist=False,use_llm_turn1=False,analysis_only=True)
            output['error']='PIPELINE_STOPPED_BEFORE_MODEL: '+str(result.get('error') or result.get('prediction_status') or result)[:500]
        except Captured as cap:
            r=cap.result
            payload=r.get('_ou_replay')
            if not payload:
                output['error']='NO_SELECTOR_SNAPSHOT: '+str(r.get('error') or r.get('prediction_status'))
            else:
                quality=stats_quality(cap.inputs)
                pd=payload['selector_inputs']['poisson_data']
                total=int(match.home_score)+int(match.away_score)
                output.update(status='RECONSTRUCTED',quality=quality,
                    historical_pit_provenance=r.get('historical_pit_provenance'),
                    lambda_home=pd.get('lambda_home'),lambda_away=pd.get('lambda_away'),
                    cup=bool(cap.inputs.get('cup_context') or cap.inputs.get('uefa_phase_policy')),
                    latest=evaluate_pick(payload['control']['over_under'],pd,quotes,total),
                    legacy_reconstructed=evaluate_pick(payload['legacy']['over_under'],pd,quotes,total),
                    input_hash=payload['input_hash'], total_goals=total)
                from backend.core.ou_probability import probability
                from backend.services.ou_forward_evaluation_service import _exact_totals_quote
                output['fixed_contracts']={}
                for line in (2.5,3.5):
                    q=_exact_totals_quote(quotes,line,'Over')
                    output['fixed_contracts'][str(line)]={'actual':int(total>line),
                        'canonical':probability(pd['total_distribution'],'Over',line),
                        'legacy':payload['legacy_over_probabilities'].get(str(line)),
                        'market':q['devig_implied'] if q else None}
                # Store exact reconstructed inputs for reproducibility, separate from historical evidence.
                dump(Path(out)/'inputs'/f'{mid}.json', {'evidence_mode':'RECONSTRUCTED_NOT_HISTORICAL_REPLAY',
                     'prediction_pipeline_inputs':cap.inputs,'selector_snapshot':payload,'quality':quality})
        except FixtureTimeout:
            output['error']='FIXTURE_TIMEOUT_180S'
        except Exception as exc:
            import traceback
            output['error']=type(exc).__name__+': '+str(exc)[:500]
            output['traceback']=traceback.format_exc()[-2000:]
        finally:
            signal.alarm(0)
            db.rollback()
    output['seconds']=round(time.monotonic()-started,2)
    dump(dest,output)
    return output


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--limit',type=int)
    parser.add_argument('--workers',type=int,default=3)
    parser.add_argument('--database',type=Path)
    args=parser.parse_args()
    database=args.database or Path(json.loads((ROOT/'reports/ou_time_migration_2026-09-05.json').read_text())['backup'])
    for d in (OUT,OUT/'fixtures',OUT/'inputs'):d.mkdir(parents=True,exist_ok=True)
    records=list(csv.DictReader(COHORT.open()))
    if args.limit:records=records[:args.limit]
    from backend.services.ou_replay_service import identity
    meta={'period_wib':['2026-08-15','2026-09-04'],'cohort_sha256':hash_file(COHORT),'source_database':str(database),
          'source_database_bytes':database.stat().st_size,'versions':identity(),'script_sha256':hash_file(Path(__file__)),
          'mode':'RECONSTRUCTED_NOT_HISTORICAL_REPLAY','network':'disabled','database_access':'read_only_immutable_backup',
          'llm':'disabled; no recreated historical LLM or actual Best Bet',
          'odds':'frozen prediction snapshot, exact line timestamp strictly pre-kickoff and <= prediction capture',
          'configuration_tuning':False,'fixtures_requested':len(records),'started_at_utc':datetime.utcnow().isoformat()}
    dump(OUT/'run_manifest.json',meta)
    with ProcessPoolExecutor(max_workers=args.workers,initializer=init_worker,initargs=(str(database),str(OUT))) as pool:
        futures={pool.submit(run_fixture,r,str(database),str(OUT)):r for r in records}
        for idx,future in enumerate(as_completed(futures),1):
            result=future.result()
            print(json.dumps({'done':idx,'total':len(records),'match_id':result['match_id'],'status':result['status'],
                  'quality':(result.get('quality') or {}).get('status'),'old':result['old'].get('selection'),
                  'new':(result.get('latest') or {}).get('selection'),'seconds':result['seconds'],'error':result.get('error')},ensure_ascii=False),flush=True)
    meta['completed_at_utc']=datetime.utcnow().isoformat()
    dump(OUT/'run_manifest.json',meta)


if __name__=='__main__':main()
