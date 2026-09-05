"""Evaluate frozen O/U evidence; no model fitting and no production mutations."""
import csv
import json
import math
import sqlite3
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'reports' / 'ou_results_2026-08-15_to_2026-09-04'
OUT = ROOT / 'reports' / 'ou_evaluation_2026-09-05.json'
N_BOOT = 10000


def ci_mean(values, scale=1):
    a = np.asarray(values, dtype=float)
    if not len(a):
        return None
    rng = np.random.default_rng(20260905)
    means = a[rng.integers(0, len(a), size=(N_BOOT, len(a)))].mean(axis=1)
    return [round(float(v) * scale, 5) for v in np.quantile(means, [.025, .975])]


def day_ci(rows):
    days = defaultdict(list)
    for r in rows:
        days[r['match_date'][:10]].append(r['pnl'])
    sums = np.array([sum(v) for v in days.values()])
    counts = np.array([len(v) for v in days.values()])
    rng = np.random.default_rng(20260905)
    indexes = rng.integers(0, len(days), size=(N_BOOT, len(days)))
    means = sums[indexes].sum(axis=1) / counts[indexes].sum(axis=1)
    return {'days':len(days), 'roi_ci95_pct':[round(float(v)*100,4) for v in np.quantile(means,[.025,.975])]}


def metrics(rows):
    if not rows:
        return {'n':0}
    y = np.array([r['y'] for r in rows],float)
    p = np.array([r['model_probability'] for r in rows],float)
    q = np.array([r['entry_devig_implied_prob'] for r in rows],float)
    conf = np.array([r['confidence'] for r in rows],float)
    pnl = np.array([r['pnl'] for r in rows],float)
    odds = np.array([r['entry_odds'] for r in rows],float)
    bp, bq = (p-y)**2, (q-y)**2
    loss = lambda prob: float(np.mean(-y*np.log(np.clip(prob,1e-8,1-1e-8))-(1-y)*np.log(np.clip(1-prob,1e-8,1-1e-8))))
    return {'n':len(rows),'wins':int(y.sum()),'hit_pct':round(float(y.mean()*100),3),
      'model_mean_pct':round(float(p.mean()*100),3),'market_mean_pct':round(float(q.mean()*100),3),
      'confidence_mean_pct':round(float(conf.mean()*100),3),
      'model_bias_pp':round(float((p-y).mean()*100),3),
      'model_bias_ci95_pp':ci_mean(p-y,100),
      'market_bias_pp':round(float((q-y).mean()*100),3),
      'model_brier':round(float(bp.mean()),6),'market_brier':round(float(bq.mean()),6),
      'brier_delta_model_minus_market':round(float((bp-bq).mean()),6),
      'brier_delta_ci95':ci_mean(bp-bq),
      'brier_delta_day_block_ci95':[round(v/100,6) for v in day_ci([{**r,'pnl':float(d)} for r,d in zip(rows,bp-bq)])['roi_ci95_pct']],
      'model_logloss':round(loss(p),6),'market_logloss':round(loss(q),6),
      'mean_odds':round(float(odds.mean()),4),
      'mean_probability_edge_pp':round(float((p-q).mean()*100),3),
      'mean_stored_edge_pp':round(sum(r['model_edge'] or 0 for r in rows)/len(rows),3),
      'mean_model_ev_pct':round(float((p*odds-1).mean()*100),3),
      'pnl_units':round(float(pnl.sum()),4),'roi_pct':round(float(pnl.mean()*100),3),
      'roi_ci95_pct':ci_mean(pnl,100),'roi_day_block_ci':day_ci(rows)}


def grouped(rows,key):
    groups=defaultdict(list)
    for r in rows:
        groups[str(r[key])].append(r)
    return {k:metrics(v) for k,v in sorted(groups.items())}


def main():
    cohort=list(csv.DictReader(Path(str(BASE)+'_forward.csv').open()))
    ids={int(r['id']) for r in cohort}
    cached={int(r['id']):r for r in cohort}
    db=sqlite3.connect(f'file:{ROOT / "football.db"}?mode=ro',uri=True)
    db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON')
    query='''SELECT e.*,m.match_date,m.home_team,m.away_team,m.league,
       p.reasoning, p.prediction_value FROM ou_forward_evaluations e JOIN matches m ON m.id=e.match_id
       LEFT JOIN predictions p ON p.id=e.prediction_id AND p.match_id=e.match_id
           AND p.created_at<=e.created_at
       WHERE e.id IN (%s)''' % ','.join('?' for _ in ids)
    rows=[dict(r) for r in db.execute(query,sorted(ids))]
    db.close()
    for r in rows:
        old=cached[r['id']]
        r['y']=int(old['outcome']=='WIN');r['pnl']=float(old['pnl'])
        r['selection']=old['selection']
        edge=100*(r['model_probability']-r['entry_devig_implied_prob'])
        r['edge_band']='<0pp' if edge<0 else '0–5pp' if edge<5 else '5–10pp' if edge<10 else '10–20pp' if edge<20 else '≥20pp'
        o=r['entry_odds'];r['odds_band']='<1.30' if o<1.3 else '1.30–1.59' if o<1.6 else '1.60–1.99' if o<2 else '≥2.00'
        day=int(r['match_date'][8:10]);month=r['match_date'][5:7]
        r['week']='15–21 Aug' if month=='08' and day<22 else '22–28 Aug' if month=='08' and day<29 else '29 Aug–4 Sep'
        r['prob_band']='<50%' if r['model_probability']<.5 else '50–59%' if r['model_probability']<.6 else '60–69%' if r['model_probability']<.7 else '70–79%' if r['model_probability']<.8 else '≥80%'
        reason=r['reasoning'] or ''
        r['gate_reason']='SOURCE_ROW_DELETED' if not reason else 'MinOdds' if 'MinOdds' in reason else 'OU-EdgeFloor' if 'FLOORED' in reason or 'OU-EdgeFloor' in reason else 'OTHER'
    assert len(rows)==263 and len({r['match_id'] for r in rows})==263
    ungated=[r for r in rows if not r['is_gated']]
    u35=[r for r in rows if r['selection']=='Under 3.5']
    result={'cohort':'263 frozen exact prematch entries, 15 Aug–4 Sep WIB; one match each',
      'method':'10,000 percentile bootstrap resamples, seed 20260905; paired differences on same match. Day-block ROI sensitivity resamples observed kickoff dates. Descriptive selected-cohort analysis, no fitting.',
      'all':metrics(rows),'ungated':metrics(ungated),'gated':metrics([r for r in rows if r['is_gated']]),
      'line_all':grouped(rows,'selection'),'line_ungated':grouped(ungated,'selection'),
      'edge_all':grouped(rows,'edge_band'),'edge_ungated':grouped(ungated,'edge_band'),
      'probability_buckets':grouped(rows,'prob_band'),
      'weeks_ungated':grouped(ungated,'week'),
      'u35_by_gate':grouped(u35,'is_gated'),
      'u35_odds_gate':grouped([{**r,'odds_gate':r['odds_band']+' gated='+str(r['is_gated'])} for r in u35],'odds_gate'),
      'u35_ungated_leagues':grouped([r for r in u35 if not r['is_gated']],'league'),
      'sensitivity_u35_without_two_cup_extremes':metrics([r for r in u35 if not r['is_gated'] and r['id'] not in (287,319)]),
      'sensitivity_all_without_two_cup_extremes':metrics([r for r in rows if r['id'] not in (287,319)]),
      'gated_reasons_matched_rows':grouped([r for r in rows if r['is_gated']],'gate_reason'),
      'u35_dci_flip_matched':[{'id':r['id'],'match_id':r['match_id'],'selection':r['selection'],'outcome':cached[r['id']]['outcome'],'reasoning':r['reasoning']} for r in u35 if r['reasoning'] and '[FLIP Over' in r['reasoning']],
      'matched_original_prediction_rows':sum(r['reasoning'] is not None for r in rows)}
    earlier=json.loads(BASE.with_suffix('.json').read_text())
    bb=earlier['frozen_best_bet_matches']
    result['best_bet']={'n':len(bb),'wins':sum(r['outcome']=='WIN' for r in bb),
      'roi_pct':100*sum(r['pnl'] for r in bb)/len(bb),
      'roi_ci95_pct':ci_mean([r['pnl'] for r in bb],100),'roi_day_block_ci':day_ci(bb)}
    OUT.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({k:result[k] for k in ('all','ungated','gated','line_ungated','edge_all','u35_odds_gate','best_bet','matched_original_prediction_rows')},ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
