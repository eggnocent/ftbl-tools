"""Verify reconstructed selector snapshots without database or network access."""
import json
import csv
from pathlib import Path
import socket
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
OUT=ROOT/'reports/ou_rerun_2026-08-15_to_2026-09-04'


def main():
    def deny(*args,**kwargs):
        raise RuntimeError('NETWORK_DISABLED_FOR_OFFLINE_VERIFICATION')
    socket.socket.connect=deny
    socket.create_connection=deny
    from backend.services.ou_replay_service import identity,replay
    from backend.core.ou_probability import probability
    current=identity()
    release=json.loads((ROOT/'reports/experiments/ou_canonical_21d_v1.json').read_text())['versions']
    frozen={k:current[k]==release[k] for k in ('code_hash','config_hash','artifact_hash')}
    expected={int(r['match_id']) for r in csv.DictReader((ROOT/'reports/ou_results_2026-08-15_to_2026-09-04.csv').open())}
    seen=[]
    results=[]
    for path in sorted((OUT/'fixtures').glob('*.json')):
        row=json.loads(path.read_text())
        seen.append(row['match_id'])
        if row['status']!='RECONSTRUCTED':continue
        payload=json.loads((OUT/'inputs'/path.name).read_text())['selector_snapshot']
        baseline=replay(payload)
        item={'match_id':row['match_id'],'baseline_status':baseline['status'],'probability_consistent':False,'ev_consistent':None}
        if baseline['status']=='REPLAYABLE':
            pick=row['latest']
            p=probability(payload['selector_inputs']['poisson_data']['total_distribution'],pick['direction'],pick['line'])
            item['probability_consistent']=abs(p-pick['model_probability'])<=1e-8
            # All contracts in this cohort have half-goal lines: no push/half settlement.
            if pick['entry_odds'] is not None and pick['line']%1==.5:
                item['ev_consistent']=abs((p*pick['entry_odds']-1)-pick['canonical_ev'])<=1e-8
        results.append(item)
    complete=set(seen)==expected and len(seen)==len(expected) and len(results)==len(expected)
    output={'release_identity_unchanged':frozen,'complete_cohort':complete,
            'expected_fixtures':len(expected),'missing_match_ids':sorted(expected-set(seen)),
            'checked':len(results),
            'baseline_reproduced':sum(r['baseline_status']=='REPLAYABLE' for r in results),
            'probability_consistent':sum(r['probability_consistent'] for r in results),
            'ev_checked':sum(r['ev_consistent'] is not None for r in results),
            'ev_consistent':sum(r['ev_consistent'] is True for r in results),
            'failures':[r for r in results if r['baseline_status']!='REPLAYABLE' or not r['probability_consistent'] or r['ev_consistent'] is False]}
    (OUT/'verification.json').write_text(json.dumps(output,indent=2))
    print(json.dumps(output,indent=2))
    if not complete or not all(frozen.values()) or output['failures']:raise SystemExit(1)


if __name__=='__main__':main()
