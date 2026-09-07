"""Read-only audit of frozen decisions; hypothetical changes never affect production.

Run: PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B -m reports.diagnostics.audit_best_bet_frequency
"""
import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from backend.core.betting_economics import BettingContract, evaluate_contract


def main():
    db = sqlite3.connect('file:football.db?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("""
        SELECT s.*, m.home_team, m.away_team, m.league, m.best_bet, m.best_bet_suppressed
        FROM best_bet_decision_snapshots s JOIN matches m ON m.id=s.match_id
        WHERE s.selector_arm!='legacy' AND s.computed_at >= '2026-08-15 17:00:00'
        AND s.computed_at < '2026-09-05 17:00:00' ORDER BY s.id
    """)]
    latest = {r['match_id']:r for r in rows}
    counts, unsupported, candidate_reasons, sources, days = Counter(), Counter(), Counter(), Counter(), {}
    details=[]
    for r in latest.values():
        payload=json.loads(r['candidate_payload'] or '{}')
        candidates=payload.get('candidates',[])
        active=bool(r['active_market'])
        eligible=any(c['eligible'] for c in candidates)
        positive=any(c['expected_value']>0 for c in candidates)
        counts['fixtures']+=1
        counts['active']+=active
        counts['with_candidate']+=bool(candidates)
        counts['with_positive_raw_ev']+=positive
        counts['with_eligible']+=eligible
        counts['legacy_candidate']+=bool(payload.get('legacy_best_bet'))
        counts['no_candidate']+=not candidates
        counts['none_positive_raw_ev']+=bool(candidates) and not positive
        counts['positive_ev_but_no_eligible']+=positive and not eligible
        counts['eligible_but_no_active']+=eligible and not active
        row_scores=[]
        for candidate in candidates:
            settlement=candidate['settlement_contract']
            contract=BettingContract(market=candidate['market'], selection=candidate['selection'],
                contract_key=candidate['contract_key'], odds=candidate['odds'],
                probabilities=tuple(settlement['probabilities']),profit_by_outcome=tuple(settlement['profit_by_outcome']),
                quote_source=candidate['quote_source'],line=candidate.get('line'))
            score=evaluate_contract(contract,uncertainty_radius=candidate['uncertainty_radius'])
            assert abs(score.expected_value-candidate['expected_value'])<1e-6
            assert abs(score.robust_expected_value-candidate['robust_expected_value'])<1e-6
            assert score.eligible==candidate['eligible'], (r['id'],candidate['contract_key'])
            without_radius=evaluate_contract(contract,uncertainty_radius=0)
            without_floor=evaluate_contract(contract,uncertainty_radius=candidate['uncertainty_radius'],minimum_robust_ev=0)
            row_scores.append({**candidate,'diagnostic_no_radius_eligible':without_radius.eligible,
                               'diagnostic_zero_floor_eligible':without_floor.eligible})
            candidate_reasons.update(candidate['reasons'])
            sources.update([f"{candidate['uncertainty_source']}/{candidate['uncertainty_radius']}"])
        counts['diagnostic_no_radius_fixtures']+=any(c['diagnostic_no_radius_eligible'] for c in row_scores)
        counts['diagnostic_zero_floor_fixtures']+=any(c['diagnostic_zero_floor_eligible'] for c in row_scores)
        for market,reasons in payload.get('unsupported_markets',{}).items():
            unsupported.update(f'{market}/{reason}' for reason in reasons)
        day=db.execute("select date(?, '+7 hours')",(r['computed_at'],)).fetchone()[0]
        days.setdefault(day,Counter()).update({'fixtures':1,'active':int(active)})
        details.append({'snapshot_id':r['id'],'match_id':r['match_id'],'fixture':r['home_team']+' vs '+r['away_team'],
            'league':r['league'],'computed_at_utc':r['computed_at'],'active_market':r['active_market'],
            'selection_status':r['selection_status'],'eligible_but_no_active':eligible and not active,
            'unsupported':payload.get('unsupported_markets',{}),'candidates':row_scores,
            'legacy_candidate':payload.get('legacy_best_bet'),
            'current_ui_suppression':json.loads(r['best_bet_suppressed'] or 'null')})
    counts['candidate_contracts_reproduced']=sum(len(d['candidates']) for d in details)
    prediction_rows=db.execute("""SELECT p.match_id,p.feature_snapshot,m.best_bet FROM predictions p
        JOIN matches m ON m.id=p.match_id WHERE p.id IN
        (SELECT max(id) FROM predictions WHERE created_at >= '2026-08-15 17:00:00'
        AND created_at < '2026-09-05 17:00:00' GROUP BY match_id)""").fetchall()
    outside_reasons=Counter()
    for row in prediction_rows:
        if row['match_id'] not in latest:
            feature=json.loads(row['feature_snapshot'] or '{}')
            outside_reasons.update((feature.get('prediction_readiness') or {}).get('blocking_reason_codes') or ['UNKNOWN'])
    prediction_cohort={'fixtures':len(prediction_rows),'current_ui_active':sum(bool(row['best_bet']) for row in prediction_rows),
                       'outside_economic_ledger':sum(row['match_id'] not in latest for row in prediction_rows),
                       'outside_reasons':dict(outside_reasons)}
    log_events=[]
    for log in Path('logs').glob('backend.log*'):
        for number,line in enumerate(log.open(errors='replace'),1):
            if '[BestBet-DeepSeek]' in line and ('failed closed:' in line or 'abstain=' in line):
                try:
                    stamp=datetime.strptime(line[:19],'%Y-%m-%d %H:%M:%S')
                except ValueError:
                    continue
                reason=line.split('failed closed:')[-1].split('abstain=')[-1].strip()
                log_events.append((stamp,str(log),number,reason))
    downstream=Counter()
    for detail in details:
        if not detail['eligible_but_no_active']:
            continue
        stamp=datetime.fromisoformat(detail['computed_at_utc'])+timedelta(hours=7)
        near=[event for event in log_events if abs((stamp-event[0]).total_seconds())<3]
        event=min(near,key=lambda event:abs((stamp-event[0]).total_seconds())) if near else None
        detail['downstream_log']={'file':event[1],'line':event[2],'reason':event[3]} if event else None
        downstream.update([event[3] if event else 'NO_MATCHING_LOG'])
    settlement=[dict(r) for r in db.execute("""select s.selector_arm, count(*) n,
        sum(s.settlement_status='SETTLED') settled,
        sum(s.settlement_status='PENDING' AND s.active_market IS NOT NULL AND m.status='finished'
        AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL) pending_with_final_scores
        from best_bet_decision_snapshots s join matches m on m.id=s.match_id group by s.selector_arm""")]
    report={'window_wib':['2026-08-16','2026-09-05'],'deduplication':'latest non-legacy economic observation per fixture in window',
            'observations':len(rows),'counts':dict(counts),'candidate_reasons':dict(candidate_reasons),
            'uncertainty_sources':dict(sources),'unsupported':dict(unsupported),'daily':days,
            'prediction_cohort':prediction_cohort,'downstream_rejections':dict(downstream),
            'settlement_all_time':settlement,'fixtures':details,
            'limitation':'Economic-ledger cohort only. Hypothetical single-rule removals measure candidate availability, not profitability or final LLM decisions. No threshold tuning.'}
    path=Path('reports/best_bet_frequency_audit_2026-09-05.json')
    path.write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k not in ('fixtures','unsupported')},indent=2))


if __name__=='__main__':
    main()
