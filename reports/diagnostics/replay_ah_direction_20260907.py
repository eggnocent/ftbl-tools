"""Read-only paired selector replay; outcomes are diagnostics, never threshold inputs.

Two questions, deliberately separated:
  1. the AH CARD — which side/line the selector would print, and how it settles;
  2. the intermediate Python best-bet candidate before final candidate building.
Neither is a replay of the final published DeepSeek recommendation. The aggressive
six-card builder and final selector are not called by this diagnostic.
"""
import copy
import json
import logging
import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

LEGACY = 'legacy_underdog_diagnostic'


def _roi(rows, arm, only=None):
    picked = [r for r in rows if (only is None or only(r))]
    profit = [r['arms'][arm]['profit_at_quote'] for r in picked
              if r['arms'][arm]['profit_at_quote'] is not None]
    if not profit:
        return None
    return {'n_priced': len(profit), 'profit': round(sum(profit), 3),
            'roi_pct': round(sum(profit) / len(profit) * 100, 2)}


def main():
    from dotenv import load_dotenv
    load_dotenv('.env',override=True)
    logging.disable(logging.CRITICAL)
    from backend.services.market_service import _python_select_markets, AH_DIRECTION_POLICY
    from backend.services.best_bet_forward_evaluation_service import _settle
    cohort=json.loads(Path('reports/ah_diagnosis_2026-09-06.json').read_text())['rows']
    db=sqlite3.connect('file:football.db?mode=ro',uri=True)
    arms_order=(LEGACY,AH_DIRECTION_POLICY)
    rows=[]
    for saved in cohort:
        raw=db.execute('SELECT id,payload FROM ou_replay_snapshots WHERE match_id=? AND captured_at>=? AND captured_at<? ORDER BY captured_at DESC LIMIT 1',
           (saved['match_id'],'2026-09-05 17:00:00','2026-09-06 17:00:00')).fetchone()
        inputs=json.loads(raw[1])['selector_inputs']
        outcomes={}
        for arm in arms_order:
            args=copy.deepcopy(inputs)
            args.update(ah_direction_policy=arm,legacy_diagnostic_authorized=(arm==LEGACY))
            full=_python_select_markets.__wrapped__(**args)
            ah=full['asian_handicap']; ah.setdefault('prediction',f"{ah['side']} {ah['line']}"); hs,aws=map(int,saved['score'].split('-'))
            odds=ah.get('entry_odds')
            contract=SimpleNamespace(active_market='asian_handicap',active_selection=ah['prediction'],active_odds=odds or 2.)
            settled=_settle(contract,hs,aws)
            outcomes[arm]={k:ah.get(k) for k in ('prediction','side','line','gated','gate_reason','entry_odds','direction_policy_version','model_pct')}
            outcomes[arm]['outcome']=settled[0] if settled else None
            outcomes[arm]['profit_at_quote']=settled[1] if settled and odds else None
            outcomes[arm]['bb_exclusions']=list(ah.get('best_bet_hard_exclusion_reasons') or [])
            # Intermediate Python candidate only; final builder/DeepSeek is not run.
            # Placeholder odds support outcome classification only, never ROI.
            bb=full.get('best_bet') or {}
            outcomes[arm]['python_candidate']={'market':bb.get('market'),'selection':bb.get('selection'),
                                       'confidence':bb.get('confidence')}
            if bb.get('market'):
                bb_settled=_settle(SimpleNamespace(active_market=bb['market'],
                                                   active_selection=bb.get('selection'),
                                                   active_odds=2.0),hs,aws)
                outcomes[arm]['python_candidate']['outcome']=bb_settled[0] if bb_settled else None
            else:
                outcomes[arm]['python_candidate']['outcome']='NO_BET'
        rows.append({'match_id':saved['match_id'],'snapshot_id':raw[0],'fixture':saved['fixture'],'margin':saved['expected_margin'],'saved_pick':saved['selection'],
          'baseline_matches':outcomes[LEGACY]['prediction']==saved['selection'],'arms':outcomes})

    def bb_key(r,arm):
        b=r['arms'][arm]['python_candidate']
        return (b['market'],b['selection'])
    ungated_both=lambda r: not r['arms'][LEGACY]['gated'] and not r['arms'][AH_DIRECTION_POLICY]['gated']
    report={'policy':AH_DIRECTION_POLICY,'cohort':'49 prematch fixtures generated 2026-09-06 WIB; same immutable selector inputs for each arm',
       'limitation':'Retrospective descriptive replay only; no production writes, no LLM, no threshold selection, not forward validation. Python candidates are intermediate; final published best bets are not replayed.',
       'baseline_matches':sum(r['baseline_matches'] for r in rows),'fixtures':len(rows),
       'changed_side':sum(r['arms'][AH_DIRECTION_POLICY]['side']!=r['arms'][LEGACY]['side'] for r in rows),
       'strong_margin_changed':sum(r['arms'][AH_DIRECTION_POLICY]['prediction']!=r['arms'][LEGACY]['prediction'] for r in rows if abs(r['margin'])>=.5),
       'results':{arm:dict(Counter(r['arms'][arm]['outcome'] for r in rows)) for arm in arms_order},
       'ah_card_roi':{arm:{'all':_roi(rows,arm),
                           'ungated_both_arms':_roi(rows,arm,ungated_both),
                           'ungated_this_arm':_roi(rows,arm,lambda r,a=arm: not r['arms'][a]['gated'])}
                      for arm in arms_order},
       'python_candidate_changed':sum(bb_key(r,LEGACY)!=bb_key(r,AH_DIRECTION_POLICY) for r in rows),
       'python_candidate_market_mix':{arm:dict(Counter(r['arms'][arm]['python_candidate']['market'] or 'NO_BET' for r in rows)) for arm in arms_order},
       'python_candidate_results':{arm:dict(Counter(r['arms'][arm]['python_candidate']['outcome'] for r in rows)) for arm in arms_order},
       'ah_bb_exclusions':{arm:dict(Counter(x for r in rows for x in (r['arms'][arm]['bb_exclusions'] or ['<none>']))) for arm in arms_order},
       'rows':rows}
    Path('reports/ah_direction_replay_2026-09-07.json').write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k!='rows'},indent=2))

if __name__=='__main__':main()
