"""Frozen-cohort, single-rule O/U audit. Never rebuild historical inputs from today's data."""
import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path

from backend.models.database import SessionLocal, OuReplaySnapshot
from backend.services.ou_replay_service import RULES, digest, replay
from backend.core.bet_candidate import settlement_economics
from backend.core.timeframes import wib_naive_to_utc_naive
from datetime import datetime
from backend.services.ou_forward_evaluation_service import _asian_total_result


def write_report(path, report, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_suffix('.json').write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    keys = sorted(set().union(*(r.keys() for r in rows))) if rows else ['status']
    with path.with_suffix('.csv').open('w') as handle:
        writer = csv.DictWriter(handle, fieldnames=keys)
        writer.writeheader()
        writer.writerows({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in row.items()} for row in rows)
    path.with_suffix('.md').write_text('# O/U audit\n\n' + '\n'.join(f'- {k}: `{json.dumps(v, ensure_ascii=False, default=str)}`' for k, v in report.items() if k not in ('rows', 'audit')) + '\n')


def selected_metrics(result, distribution, total):
    item = result.get('over_under') or {}
    odds, line, direction = item.get('entry_odds'), item.get('line'), item.get('prediction')
    abstain = bool(item.get('gated')) or not item.get('best_bet_eligible')
    ev, pnl = None, None
    if odds and direction and line:
        try:
            ev = settlement_economics(market='over_under', selection=direction, line=float(line), odds=float(odds), distribution=distribution)['python_expected_return']
            if total is not None:
                _, multiplier = _asian_total_result(total, float(line), direction)
                pnl = multiplier * (float(odds)-1) if multiplier > 0 else multiplier
        except (ValueError, TypeError):
            pass
    return {'selection': f'{direction} {line}', 'gated': bool(item.get('gated')), 'abstain': abstain, 'ev': ev,
            'contract_pnl': pnl, 'policy_pnl': 0.0 if abstain else pnl}


def run(cohort_path, output):
    raw = cohort_path.read_bytes()
    cohort = list(csv.DictReader(raw.decode().splitlines()))
    # Each frozen fixture appears once; preserve the already-analysed prediction ID.
    frozen = {int(r['match_id']): r for r in cohort if r.get('prematch', 'True') == 'True'}
    results = []
    with SessionLocal() as db:
        for match_id, record in frozen.items():
            snapshot = db.query(OuReplaySnapshot).filter_by(match_id=match_id).order_by(OuReplaySnapshot.captured_at, OuReplaySnapshot.id).first()
            payload = snapshot.payload if snapshot else None
            kickoff = datetime.fromisoformat(record['match_date'])
            if snapshot and snapshot.captured_at >= wib_naive_to_utc_naive(kickoff):
                payload = None
            for rule in RULES:
                outcome = replay(payload, rule)
                row = {'match_id': match_id, 'prediction_id': record.get('prediction_id'), 'rule': rule, **outcome}
                if outcome['status'] == 'REPLAYABLE':
                    total = int(record['home_score']) + int(record['away_score']) if record.get('home_score') and record.get('away_score') else None
                    dist = payload['selector_inputs']['poisson_data']['total_distribution']
                    row['control_metrics'] = selected_metrics(outcome['control'], dist, total)
                    row['candidate_metrics'] = selected_metrics(outcome['candidate'], outcome.get('candidate_distribution', dist), total)
                    row['changed_pick'] = row['control_metrics']['selection'] != row['candidate_metrics']['selection']
                    row['control_u35'] = row['control_metrics']['selection'] == 'Under 3.5'
                    row['cup'] = bool(payload['selector_inputs'].get('cup_context'))
                results.append(row)
    summaries = {}
    for rule in RULES:
        paired = [r for r in results if r['rule'] == rule and r['status'] == 'REPLAYABLE']
        for name, group in (('all_paired', paired), ('control_u35', [r for r in paired if r['control_u35']]), ('cup', [r for r in paired if r['cup']])):
            summaries[f'{rule}/{name}'] = {'n': len(group), 'changed_picks': sum(r['changed_pick'] for r in group),
                'changed_gates': sum(r['control_metrics']['gated'] != r['candidate_metrics']['gated'] for r in group),
                'changed_abstentions': sum(r['control_metrics']['abstain'] != r['candidate_metrics']['abstain'] for r in group),
                'paired_policy_pnl_delta': sum(r['candidate_metrics']['policy_pnl'] - r['control_metrics']['policy_pnl'] for r in group if r['candidate_metrics']['policy_pnl'] is not None and r['control_metrics']['policy_pnl'] is not None) if group else None}
    report = {'cohort_source': str(cohort_path), 'cohort_hash': digest(raw.decode()), 'frozen_match_ids': sorted(frozen), 'fixtures': len(frozen),
              'status_counts': dict(Counter(r['status'] for r in results)), 'paired': summaries,
              'causal_claim': 'NONE; only baseline-matched paired replays support rule attribution', 'rows': results}
    write_report(output, report, results)
    return {k: v for k, v in report.items() if k not in ('rows', 'frozen_match_ids', 'paired')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, default=Path('reports/ou_results_2026-08-15_to_2026-09-04.csv'))
    parser.add_argument('--output', type=Path, default=Path('reports/ou_historical_replay_2026-09-05'))
    args = parser.parse_args()
    print(json.dumps(run(args.cohort, args.output), indent=2))


if __name__ == '__main__':
    main()
